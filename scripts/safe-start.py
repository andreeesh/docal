#!/usr/bin/env python3
"""Fail-closed local preview of a Docal site, with isolated WordPress networking.

Preview serves https://<site>.localhost:<port> via a separate local-only TLS
reverse proxy. WordPress joins ONLY a fresh internal network and uses a disposable MySQL
clone over a dedicated private Unix socket volume. Plugins, MU plugins and
common drop-ins are excluded from a disposable file copy.

The clone is populated via a read-only LOCAL SQL export streamed into a
new temporary MySQL volume. No SQL dump is written to disk. The original
local database is not connected to preview PHP; this does not guarantee
that custom themes have no side effects. A Docker networking / egress probe must pass before PHP
is started. It intentionally leaves the normal Docal proxy untouched.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import socket
import subprocess
import sys

from operation_coordinator import OperationError, child_options, operation

SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
SAFE_DIR_NAME = ".docal-safe-runtime"
MAX_PORT = 65535
# Existing local site may use some of these paths. They must not be copied
# into the isolated preview; no production plugin PHP should be loaded.
RSYNC_EXCLUDES = (
    "/.git/", "/wp-content/plugins/", "/wp-content/mu-plugins/",
    "/wp-content/cache/", "/wp-content/ai1wm-backups/",
    "/wp-content/updraft/", "/wp-content/backups/",
    "/wp-content/db.php", "/wp-content/object-cache.php",
    "/wp-content/advanced-cache.php", "/wp-content/sunrise.php",
    "/wp-content/maintenance.php", "/wp-content/fatal-error-handler.php",
    "/wp-content/php-error.php", "*.sql", "*.sql.gz", ".env",
)

# Check actual reachability, not only network metadata. Refuse if even one
# external target is reachable OR if an external name gets resolved.
# The WordPress network has no other containers during the probe.
EGRESS_PROBE = r"""
$targets = array(
  'tcp://1.1.1.1:443',
  'tcp://[2606:4700:4700::1111]:443'
);
foreach ($targets as $target) {
  $connection = @stream_socket_client($target, $errno, $errstr, 2);
  if ($connection !== false) {
    fclose($connection);
    fwrite(STDERR, 'Unexpected external connection: ' . $target . PHP_EOL);
    exit(31);
  }
}
if (@gethostbyname('example.com') !== 'example.com') {
  fwrite(STDERR, 'External DNS name resolved' . PHP_EOL);
  exit(32);
}
echo 'External IPv4, IPv6 and DNS checks blocked' . PHP_EOL;
"""


def invoke(args, *, cwd=None, capture=False, check=True):
    result = subprocess.run(
        args, **child_options(), cwd=cwd, text=True, check=False,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    if check and result.returncode != 0:
        # Never print full arguments; they may include private paths/secrets.
        raise RuntimeError("Command failed (exit " + str(result.returncode) + ")")
    return result


def read_site(site_dir):
    if site_dir.is_symlink() or not site_dir.is_dir():
        raise ValueError("Site path missing or symlinked")
    if not (site_dir / "docker-compose.yml").is_file():
        raise ValueError("Docal Compose configuration missing")
    settings = {}
    for line in (site_dir / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            settings[key] = val
    slug = settings.get("SITE_SLUG", "")
    domain = settings.get("SITE_DOMAIN", "")
    if not SLUG.fullmatch(slug) or not HOST.fullmatch(domain) or ".." in domain:
        raise ValueError("Invalid Docal site identity in .env")
    if site_dir.name != slug:
        raise ValueError("Site directory and Docal site slug disagree")
    if (site_dir / ".docal-import-pending").exists():
        raise ValueError("Cannot preview a pending or incomplete import")
    return settings


def names(slug):
    return {
        "network": "docal-" + slug + "-safe",
        "edge_network": "docal-" + slug + "-safe-edge",
        "web": "docal-" + slug + "-safe-web",
        "tls": "docal-" + slug + "-safe-tls",
        "db": "docal-" + slug + "-safe-db",
        "source_db": "docal-" + slug + "-db",
        "db_data": "docal-" + slug + "-safe-db-data",
        "db_socket": "docal-" + slug + "-safe-db-socket",
        "image": "docal/wordpress-" + slug + ":latest",
    }


def resource_exists(kind, name):
    return invoke(
        ["docker", kind, "inspect", name], capture=True, check=False,
    ).returncode == 0


def assert_available(slug):
    obj = names(slug)
    for key in ("network", "edge_network", "web", "tls", "db", "db_data", "db_socket"):
        kind = ("network" if key in ("network", "edge_network") else
                "volume" if key in ("db_data", "db_socket") else "container")
        if resource_exists(kind, obj[key]):
            raise ValueError(
                "Safe preview resource already exists: " + obj[key]
                + "; refusing to replace any Docker resource"
            )


def assert_port_available(port):
    """Reject an occupied loopback port before creating or starting preview resources."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            listener.bind(("127.0.0.1", port))
        except OSError as exc:
            raise ValueError("Safe preview loopback port is already occupied") from exc


def local_mysql_image(site_dir):
    """Resolve the site's existing MySQL image without launching any service."""
    result = invoke(["docker", "compose", "config", "--format", "json"],
                    cwd=site_dir, capture=True)
    services = json.loads(result.stdout).get("services") or {}
    image = (services.get("db") or {}).get("image") or ""
    if not isinstance(image, str) or not re.fullmatch(r"mysql:[A-Za-z0-9_.-]+", image):
        raise ValueError("Unsupported local MySQL image; refusing safe DB clone")
    if not resource_exists("image", image):
        raise ValueError("Local MySQL image is missing; refusing automatic pull in safe mode")
    return image


def db_credentials(conf):
    values = [conf.get(key, "") for key in ("DB_NAME", "DB_USER", "DB_PASSWORD")]
    if (not all(isinstance(val, str) for val in values)
            or not all(values)
            # Docal derives both values from the site slug, which may contain
            # hyphens. They are passed as individual argv values, never
            # interpolated into SQL, so accept that generated identifier form.
            or not re.fullmatch(r"[A-Za-z0-9_-]+", values[0])
            or not re.fullmatch(r"[A-Za-z0-9_-]+", values[1])):
        raise ValueError("Invalid local database credentials for safe preview")
    return values


def prepare_files(site_dir, runtime):
    root = runtime / "wordpress"
    root.mkdir()
    original = site_dir / "wordpress"
    if original.is_symlink() or not (original / "wp-config.php").is_file():
        raise ValueError("Local WordPress directory or config missing")
    command = [
        "rsync", "-rt", "--no-links", "--no-devices", "--no-specials",
        "--chmod=D755,F644",
    ]
    for entry in RSYNC_EXCLUDES:
        command.append("--exclude=" + entry)
    invoke(command + [str(original) + "/", str(root) + "/"])
    config = root / "wp-config.php"
    if not config.is_file() or config.is_symlink():
        raise ValueError("Copied local wp-config.php missing")
    for dir_name in ("plugins", "mu-plugins"):
        plugin_dir = root / "wp-content" / dir_name
        plugin_dir.mkdir(parents=True, exist_ok=True)
        if any(plugin_dir.iterdir()):
            raise ValueError("Unsafe preview: plugin directory was not empty")
    for forbidden in (
        "db.php", "object-cache.php", "advanced-cache.php",
        "sunrise.php", "maintenance.php", "fatal-error-handler.php",
    ):
        if (root / "wp-content" / forbidden).exists():
            raise ValueError("Unsafe preview: WordPress drop-in present")
    return config


def update_preview_config(config_path, url):
    """Modify only the disposable copy of Docal's generated wp-config.php."""
    original = config_path.read_text(encoding="utf-8")
    text = original
    for constant in ("WP_HOME", "WP_SITEURL"):
        pattern = (
            r"(?m)(defined\(\s*'"+constant+r"'\s*\)\s*\|\|\s*"
            r"define\(\s*'"+constant+r"'\s*,\s*')[^']+('\s*\);)"
        )
        text, count = re.subn(
            pattern, lambda match: match.group(1) + url + match.group(2), text,
        )
        if count != 1:
            raise ValueError("Unsupported wp-config.php: missing " + constant)
    marker = "require_once ABSPATH . 'wp-settings.php';"
    if text.count(marker) != 1:
        raise ValueError("Unsupported local WordPress bootstrap")
    policy = "\n".join([
        "defined( 'DISABLE_WP_CRON' ) || define( 'DISABLE_WP_CRON', true );",
        "defined( 'AUTOMATIC_UPDATER_DISABLED' ) || define( 'AUTOMATIC_UPDATER_DISABLED', true );",
        "defined( 'DISALLOW_FILE_MODS' ) || define( 'DISALLOW_FILE_MODS', true );",
        "defined( 'WP_HTTP_BLOCK_EXTERNAL' ) || define( 'WP_HTTP_BLOCK_EXTERNAL', true );",
        "",
    ])
    config_path.write_text(text.replace(marker, policy + marker), encoding="utf-8")
    config_path.chmod(0o640)


def prepare_runtime(site_dir, proxy_dir, port, runtime, mysql_image=None):
    conf = read_site(site_dir)
    slug, domain = conf["SITE_SLUG"], conf["SITE_DOMAIN"]
    hostname = slug + "." + domain
    if not isinstance(port, int) or not 1 <= port <= MAX_PORT:
        raise ValueError("Invalid local HTTPS port")
    cert = proxy_dir / "certs" / (hostname + ".crt")
    key = proxy_dir / "certs" / (hostname + ".key")
    if not cert.is_file() or not key.is_file() or cert.is_symlink() or key.is_symlink():
        raise ValueError("Missing local TLS certificate; generate it before safe preview")
    config_path = prepare_files(site_dir, runtime)
    update_preview_config(config_path, "https://" + hostname + ":" + str(port))
    (runtime / "safe.ini").write_text(
        "sendmail_path = /bin/false\n"
        "allow_url_fopen = Off\n"
        "expose_php = Off\n",
        encoding="utf-8",
    )
    # Uploaded PHP is never needed for a browser smoke test and must not run.
    # Enforce at Apache config level, independent of imported .htaccess files.
    (runtime / "safe-apache.conf").write_text(
        '<Directory "/var/www/html/wp-content/uploads">\n'
        '  <FilesMatch "\\.(?i:php[0-9]*|phtml|phar)$">\n'
        '    Require all denied\n'
        '  </FilesMatch>\n'
        '</Directory>\n',
        encoding="utf-8",
    )
    (runtime / "resolv.conf").write_text("nameserver 127.0.0.1\n", encoding="utf-8")
    (runtime / "nginx.conf").write_text(
        "server {\n"
        "  listen 443 ssl;\n"
        "  server_name " + hostname + ";\n"
        "  ssl_certificate /etc/docal/safe.crt;\n"
        "  ssl_certificate_key /etc/docal/safe.key;\n"
        "  location / {\n"
        "    proxy_pass http://safe-web:80;\n"
        "    proxy_set_header Host $http_host;\n"
        "    proxy_set_header X-Forwarded-Proto https;\n"
        "    proxy_set_header X-Forwarded-Port " + str(port) + ";\n"
        "    proxy_set_header X-Real-IP $remote_addr;\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    obj = names(slug)
    if mysql_image is None:
        mysql_image = local_mysql_image(site_dir)
    db_name, db_user, db_password = db_credentials(conf)
    # Docker Compose interpolates $ in values, so escape it in private JSON.
    compose_password = db_password.replace("$", "$$")
    # All paths are fully qualified and serialized by json.dumps; JSON is
    # accepted YAML, so Compose can read this without a YAML dependency.
    override = {
        "services": {
            "safe-db": {
                "profiles": ["safe"],
                "image": mysql_image,
                "container_name": obj["db"],
                "restart": "no",
                "environment": {
                    "MYSQL_DATABASE": db_name,
                    "MYSQL_USER": db_user,
                    "MYSQL_PASSWORD": compose_password,
                    "MYSQL_ROOT_PASSWORD": compose_password,
                },
                "volumes": [
                    "docal-safe-db-data:/var/lib/mysql",
                    "docal-safe-db-socket:/var/run/mysqld",
                ],
                "networks": ["docal-safe-internal"],
                "healthcheck": {
                    # Only mark healthy after the application DB/user exists.
                    # Double $ prevents host-side Compose interpolation.
                    "test": [
                        "CMD-SHELL",
                        'MYSQL_PWD="$${MYSQL_PASSWORD}" mysql --protocol=socket '
                        '-u "$${MYSQL_USER}" "$${MYSQL_DATABASE}" '
                        '-e "SELECT 1" >/dev/null 2>&1',
                    ],
                    "interval": "5s",
                    "timeout": "3s",
                    "retries": 30,
                    "start_period": "20s",
                },
                "security_opt": ["no-new-privileges:true"],
                "labels": {"traefik.enable": "false", "docal.safe.site": slug},
            },
            "safe-web": {
                "profiles": ["safe"],
                "image": obj["image"],
                "container_name": obj["web"],
                "restart": "no",
                "depends_on": {"safe-db": {"condition": "service_healthy"}},
                "volumes": [
                    str(runtime / "wordpress") + ":/var/www/html:ro",
                    "docal-safe-db-socket:/var/run/mysqld",
                    str(runtime / "safe.ini") + ":/usr/local/etc/php/conf.d/zz-docal-safe.ini:ro",
                    str(runtime / "safe-apache.conf") + ":/etc/apache2/conf-enabled/zz-docal-safe.conf:ro",
                    str(runtime / "resolv.conf") + ":/etc/resolv.conf:ro",
                ],
                "networks": ["docal-safe-internal"],
                "read_only": True,
                "tmpfs": ["/tmp", "/run/apache2", "/var/lock/apache2", "/var/log/apache2"],
                "security_opt": ["no-new-privileges:true"],
                "labels": {"traefik.enable": "false"},
            },
            "safe-tls": {
                "profiles": ["safe"],
                "image": "nginx:alpine",
                "container_name": obj["tls"],
                "restart": "no",
                "depends_on": ["safe-web"],
                "ports": [{"target": 443, "published": str(port), "host_ip": "127.0.0.1", "protocol": "tcp"}],
                "volumes": [
                    str(runtime / "nginx.conf") + ":/etc/nginx/conf.d/default.conf:ro",
                    str(cert) + ":/etc/docal/safe.crt:ro",
                    str(key) + ":/etc/docal/safe.key:ro",
                ],
                # Docker Engine does not publish ports for containers whose
                # only network is internal. Put the trusted TLS proxy on a
                # dedicated no-masquerade bridge first so localhost port
                # publishing works without giving WordPress another network.
                "networks": ["safe-tls-edge", "docal-safe-internal"],
                "read_only": True,
                "tmpfs": ["/var/cache/nginx", "/var/run", "/tmp"],
                "security_opt": ["no-new-privileges:true"],
                "labels": {"traefik.enable": "false"},
            },
        },
        "networks": {
            "docal-safe-internal": {"external": True, "name": obj["network"]},
            "safe-tls-edge": {"external": True, "name": obj["edge_network"]},
        },
        "volumes": {
            "docal-safe-db-data": {
                "name": obj["db_data"],
                "labels": {"docal.safe.site": slug},
            },
            "docal-safe-db-socket": {
                "name": obj["db_socket"],
                "labels": {"docal.safe.site": slug},
            },
        },
    }
    (runtime / "compose.safe.yml").write_text(
        json.dumps(override, indent=2) + "\n", encoding="utf-8",
    )
    (runtime / "identity.json").write_text(
        json.dumps({"site": slug, "port": port, "network": obj["network"],
                    "edge_network": obj["edge_network"],
                    "db": obj["db"], "db_data": obj["db_data"],
                    "db_socket": obj["db_socket"]}),
        encoding="utf-8",
    )
    return obj


def compose_args(site_dir, runtime):
    return [
        "docker", "compose",
        "-f", str(site_dir / "docker-compose.yml"),
        "-f", str(runtime / "compose.safe.yml"),
        "--profile", "safe",
    ]


def ensure_no_normal_web(site_dir):
    running = invoke(
        ["docker", "compose", "ps", "--status", "running", "--services"],
        cwd=site_dir, capture=True,
    ).stdout.splitlines()
    if "wordpress" in running:
        raise ValueError(
            "Normal WordPress web container is running; stop it before safe preview"
        )


def network_metadata(name):
    details = invoke(
        ["docker", "network", "inspect", name, "--format", "{{json .}}"],
        capture=True,
    ).stdout
    return json.loads(details)


def inspect_container(reference, *, check=True):
    result = invoke(
        ["docker", "container", "inspect", reference, "--format", "{{json .}}"],
        capture=True, check=check,
    )
    if result.returncode != 0:
        return None
    return json.loads(result.stdout)


def source_network_snapshot(container):
    """Capture original DB endpoints and every peer connected to those networks."""
    attachments = container.get("NetworkSettings", {}).get("Networks") or {}
    if not attachments:
        raise ValueError("Original MySQL container has no Docker network attachments")
    snapshot = {}
    for network_name, endpoint in sorted(attachments.items()):
        network = network_metadata(network_name)
        members = network.get("Containers") or {}
        if container.get("Id") not in members:
            raise RuntimeError("Original MySQL network membership is inconsistent")
        snapshot[network_name] = {
            "id": network.get("Id"),
            "driver": network.get("Driver"),
            "scope": network.get("Scope"),
            "internal": network.get("Internal"),
            "enable_ipv6": network.get("EnableIPv6"),
            "options": network.get("Options") or {},
            "ipam": (network.get("IPAM") or {}).get("Config") or [],
            "connections": members,
            "source_endpoint": {
                key: endpoint.get(key)
                for key in (
                    "NetworkID", "EndpointID", "Gateway", "IPAddress",
                    "IPPrefixLen", "IPv6Gateway", "GlobalIPv6Address",
                    "GlobalIPv6PrefixLen", "MacAddress", "Aliases", "DriverOpts",
                )
            },
        }
    return snapshot


def source_container_snapshot(container):
    state = container.get("State") or {}
    config = container.get("Config") or {}
    host_config = container.get("HostConfig") or {}
    # Docker does not guarantee the order of the live Mounts array. Keep the
    # configuration fingerprint stable across inspections by sorting mounts
    # by their stable identity before hashing them.
    mounts = sorted(
        container.get("Mounts") or [],
        key=lambda mount: (
            str(mount.get("Destination", "")),
            str(mount.get("Type", "")),
            str(mount.get("Name", "")),
            str(mount.get("Source", "")),
        ),
    )
    immutable_config = json.dumps(
        {"Config": config, "HostConfig": host_config, "Mounts": mounts},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return {
        "id": container.get("Id"),
        "name": container.get("Name"),
        "config_hash": hashlib.sha256(immutable_config).hexdigest(),
        "status": state.get("Status"),
        "running": state.get("Running"),
        "started_at": state.get("StartedAt"),
        "restart_count": container.get("RestartCount"),
        "health": (state.get("Health") or {}).get("Status"),
        "networks": source_network_snapshot(container),
    }


def original_database_guard(site_dir, conf, expected_image):
    """Identify an already healthy source DB and snapshot its state/config/networks."""
    name = names(conf["SITE_SLUG"])["source_db"]
    container = inspect_container(name, check=False)
    start_hint = "(cd " + shlex.quote(str(site_dir)) + " && docker compose start db)"
    if container is None:
        raise ValueError(
            "Original MySQL container " + name + " is missing; create/start it outside "
            "Safe Start with: " + start_hint
        )
    labels = (container.get("Config") or {}).get("Labels") or {}
    if (container.get("Name", "").lstrip("/") != name
            or labels.get("com.docker.compose.service") != "db"
            or labels.get("com.docker.compose.project") != conf["SITE_SLUG"]):
        raise ValueError("Original MySQL container identity does not match this Docal site")
    if (container.get("Config") or {}).get("Image") != expected_image:
        raise ValueError("Original MySQL container image does not match the site configuration")
    state = container.get("State") or {}
    if (not state.get("Running") or state.get("Status") != "running"
            or (state.get("Health") or {}).get("Status") != "healthy"):
        raise ValueError(
            "Original MySQL container " + name + " must already be running and healthy; "
            "start it outside Safe Start with: " + start_hint
        )
    return source_container_snapshot(container)


def verify_original_database(guard):
    """Fail if the source container, its config/state, or any attached network changed."""
    container_id = guard["id"]
    container = inspect_container(container_id, check=False)
    if container is None:
        raise RuntimeError("Original MySQL container disappeared during Safe Start")
    current = source_container_snapshot(container)
    for field in ("id", "name", "config_hash", "status", "running",
                  "started_at", "restart_count", "health"):
        if current[field] != guard[field]:
            raise RuntimeError("Original MySQL container " + field + " changed during Safe Start")
    if current["networks"] != guard["networks"]:
        raise RuntimeError("Original MySQL network connections changed during Safe Start")


def source_table_count(conf, source_container):
    return local_table_count(conf, source_container=source_container)


def assert_owned_network(name, slug):
    data = network_metadata(name)
    if (data.get("Labels") or {}).get("docal.safe.site") != slug:
        raise RuntimeError("Preview network is not owned by this Docal site")
    return data


def inspect_network(name, slug):
    data = assert_owned_network(name, slug)
    if not data.get("Internal") or data.get("EnableIPv6"):
        raise RuntimeError("Dedicated preview network is not internal IPv4-only")
    if data.get("Containers"):
        raise RuntimeError("Preview network unexpectedly already has containers")


def assert_owned_volume(name, slug):
    detail = invoke(
        ["docker", "volume", "inspect", name, "--format", "{{json .}}"],
        capture=True,
    ).stdout
    data = json.loads(detail)
    if (data.get("Labels") or {}).get("docal.safe.site") != slug:
        raise RuntimeError("Disposable database volume is not owned by this Docal site")
    return data


def local_table_count(conf, *, source_container=None, safe_container=None):
    if bool(source_container) == bool(safe_container):
        raise ValueError("Specify exactly one MySQL container for table verification")
    db_name, db_user, db_password = db_credentials(conf)
    container = safe_container or source_container
    env = dict(os.environ, MYSQL_PWD=db_password)
    command = [
        "docker", "exec", "-e", "MYSQL_PWD", container,
        "mysql", "--batch", "--skip-column-names", "-u", db_user,
        db_name, "-e", "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()",
    ]
    result = subprocess.run(
        command, **child_options(env),
        text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
    )
    if result.returncode != 0 or not result.stdout.strip().isdigit():
        raise RuntimeError("Could not verify local database table count")
    return int(result.stdout.strip())


def stream_local_database(conf, source_container, safe_container, source_guard=None):
    """Stream a consistent best-effort LOCAL mysqldump into disposable MySQL.

    No SQL dump file or customer data is printed or stored in local staging.
    Both endpoints receive MYSQL_PWD via the process environment, not argv.
    """
    import tempfile
    db_name, db_user, db_password = db_credentials(conf)
    env = dict(os.environ, MYSQL_PWD=db_password)
    source_args = [
        "docker", "exec", "-e", "MYSQL_PWD", source_container,
        "mysqldump", "--single-transaction", "--quick", "--skip-lock-tables",
        "--no-tablespaces", "-u", db_user, db_name,
    ]
    sink_args = [
        "docker", "exec", "-i", "-e", "MYSQL_PWD", safe_container,
        "mysql", "-u", db_user, db_name,
    ]
    with tempfile.TemporaryFile() as source_err, tempfile.TemporaryFile() as sink_err:
        source = subprocess.Popen(
            source_args, **child_options(env), stdout=subprocess.PIPE,
            stderr=source_err,
        )
        sink = None
        try:
            assert source.stdout is not None
            sink = subprocess.Popen(
                sink_args, **child_options(env), stdin=source.stdout,
                stdout=subprocess.DEVNULL, stderr=sink_err,
            )
            source.stdout.close()
            source_rc = source.wait()
            sink_rc = sink.wait()
        except BaseException:
            if source.poll() is None:
                source.kill()
            source.wait()
            if sink is not None:
                if sink.poll() is None:
                    sink.kill()
                sink.wait()
            raise
        if source_guard is not None:
            verify_original_database(source_guard)
        if source_rc != 0 or sink_rc != 0:
            raise RuntimeError("Disposable SQL copy failed: source=" +
                               str(source_rc) + ", sink=" + str(sink_rc))


def cleanup_owned_volumes(obj, slug, *, strict):
    for key in ("db_socket", "db_data"):
        name = obj[key]
        if resource_exists("volume", name):
            try:
                assert_owned_volume(name, slug)
                invoke(["docker", "volume", "rm", name], check=strict)
            except (OSError, ValueError, RuntimeError):
                if strict:
                    raise


def probe_network(image, network, resolv):
    # A one-off PHP process runs before WordPress and before starting safe-web.
    # No site code is mounted or executed here.
    invoke([
        "docker", "run", "--rm",
        "--network", network,
        "--dns", "127.0.0.1",
        "-v", str(resolv) + ":/etc/resolv.conf:ro",
        "--entrypoint", "php", image, "-r", EGRESS_PROBE,
    ])


def safe_start(site_dir, proxy_dir, port):
    with operation(Path(site_dir).absolute().parent):
        return _safe_start_locked(site_dir, proxy_dir, port)


def _safe_start_locked(site_dir, proxy_dir, port):
    conf = read_site(site_dir)
    slug = conf["SITE_SLUG"]
    if not isinstance(port, int) or not 1 <= port <= MAX_PORT:
        raise ValueError("Invalid local HTTPS port")
    assert_port_available(port)
    runtime = site_dir / SAFE_DIR_NAME
    if runtime.exists() or runtime.is_symlink():
        raise ValueError("Safe preview already prepared; use docal stop to clean it")
    ensure_no_normal_web(site_dir)
    assert_available(slug)
    mysql_image = local_mysql_image(site_dir)
    source_guard = original_database_guard(site_dir, conf, mysql_image)
    if not shutil.which("rsync"):
        raise ValueError("rsync is required for disposable safe preview copies")
    runtime.mkdir(mode=0o700)
    obj = names(slug)
    networks_created = []
    try:
        prepare_runtime(site_dir, proxy_dir, port, runtime, mysql_image=mysql_image)
        # Refuse to build arbitrary site Dockerfiles while entering safe mode.
        # Import and standard create normally build this image already.
        if not resource_exists("image", obj["image"]):
            raise ValueError("Docal WordPress image is missing; refusing automatic build in safe mode")
        invoke([
            "docker", "network", "create", "--internal", "--driver", "bridge",
            "--label", "docal.safe.site=" + slug,
            obj["network"],
        ])
        networks_created.append(obj["network"])
        inspect_network(obj["network"], slug)
        invoke([
            "docker", "network", "create", "--driver", "bridge",
            "--opt", "com.docker.network.bridge.enable_ip_masquerade=false",
            "--label", "docal.safe.site=" + slug,
            obj["edge_network"],
        ])
        networks_created.append(obj["edge_network"])
        verify_original_database(source_guard)
        edge = assert_owned_network(obj["edge_network"], slug)
        edge_options = edge.get("Options") or {}
        if (edge.get("Driver") != "bridge" or edge.get("Internal")
                or edge.get("EnableIPv6") or edge.get("Containers")
                or edge_options.get("com.docker.network.bridge.enable_ip_masquerade") != "false"):
            raise RuntimeError("Dedicated TLS edge network is not isolated and empty")
        print("[info] Testing IPv4, IPv6 and DNS egress before starting PHP...", flush=True)
        probe_network(obj["image"], obj["network"], runtime / "resolv.conf")
        verify_original_database(source_guard)
        args = compose_args(site_dir, runtime)
        print("[info] Starting disposable MySQL volume and socket...", flush=True)
        invoke([*args, "up", "-d", "--wait", "safe-db"], cwd=site_dir)
        verify_original_database(source_guard)
        # Confirm Compose created our explicitly labelled private volumes;
        # without proof of ownership, never transfer customer data into them.
        for key in ("db_data", "db_socket"):
            if not resource_exists("volume", obj[key]):
                raise RuntimeError("Disposable MySQL volume was not created")
            assert_owned_volume(obj[key], slug)
        print("[info] Streaming the LOCAL database into disposable MySQL...", flush=True)
        source_tables = source_table_count(conf, source_guard["id"])
        verify_original_database(source_guard)
        if source_tables == 0:
            raise RuntimeError("Cannot preview an empty local WordPress database")
        stream_local_database(conf, source_guard["id"], obj["db"], source_guard)
        verify_original_database(source_guard)
        copied_tables = local_table_count(conf, safe_container=obj["db"])
        if copied_tables != source_tables:
            raise RuntimeError("Safe MySQL clone table count differs from source")
        print("[ok] Disposable MySQL contains " + str(copied_tables) + " tables", flush=True)
        invoke([*args, "up", "-d", "safe-tls"], cwd=site_dir)
        verify_original_database(source_guard)
        print("[ok] Safe preview: https://" + slug + "." + conf["SITE_DOMAIN"]
              + ":" + str(port), flush=True)
        print("[info] WordPress plugins and MU-plugins are absent from the preview.", flush=True)
        print("[ok] Preview writes go to a disposable MySQL volume; original LOCAL DB is not mounted in PHP.")
    except BaseException as start_error:
        # Roll back only preview resources; never docker compose down, which
        # would remove the original site's database and other volumes.
        cleanup_ok = True
        source_guard_error = None
        try:
            verify_original_database(source_guard)
        except Exception as error:  # Keep rolling back our own preview resources.
            source_guard_error = error
        if (runtime / "compose.safe.yml").is_file():
            args = compose_args(site_dir, runtime)
            for action in ("stop", "rm"):
                command = ([*args, "stop", "safe-tls", "safe-web", "safe-db"]
                           if action == "stop" else
                           [*args, "rm", "-sf", "safe-tls", "safe-web", "safe-db"])
                if invoke(command, cwd=site_dir, check=False).returncode:
                    cleanup_ok = False
        for network in reversed(networks_created):
            try:
                assert_owned_network(network, slug)
            except (OSError, ValueError, RuntimeError):
                cleanup_ok = False
            else:
                if invoke(["docker", "network", "rm", network],
                          check=False).returncode:
                    cleanup_ok = False
        for key in ("db_socket", "db_data"):
            if resource_exists("volume", obj[key]):
                try:
                    assert_owned_volume(obj[key], slug)
                except (OSError, ValueError, RuntimeError):
                    cleanup_ok = False
                else:
                    if invoke(["docker", "volume", "rm", obj[key]],
                              check=False).returncode:
                        cleanup_ok = False
        if cleanup_ok:
            shutil.rmtree(runtime)
        else:
            print("[warn] Incomplete safe-preview rollback: preserving runtime for recovery",
                  file=sys.stderr)
        if source_guard_error is not None:
            raise RuntimeError(
                "Original MySQL safety verification failed: " + str(source_guard_error)
            ) from start_error
        raise


def safe_stop(site_dir):
    with operation(Path(site_dir).absolute().parent):
        return _safe_stop_locked(site_dir)


def _safe_stop_locked(site_dir):
    runtime = site_dir / SAFE_DIR_NAME
    if not runtime.exists() and not runtime.is_symlink():
        return False
    if runtime.is_symlink() or not runtime.is_dir():
        raise ValueError("Unsafe safe preview directory; refusing cleanup")
    conf = read_site(site_dir)
    obj = names(conf["SITE_SLUG"])
    identity_path = runtime / "identity.json"
    if not identity_path.is_file() or identity_path.is_symlink():
        raise ValueError("Missing safe preview identity; refusing cleanup")
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    if (identity.get("site") != conf["SITE_SLUG"]
            or identity.get("network") != obj["network"]
            or identity.get("edge_network") != obj["edge_network"]
            or identity.get("db") != obj["db"]
            or identity.get("db_data") != obj["db_data"]
            or identity.get("db_socket") != obj["db_socket"]):
        raise ValueError("Safe preview identity mismatch; refusing cleanup")
    args = compose_args(site_dir, runtime)
    invoke([*args, "stop", "safe-tls", "safe-web", "safe-db"], cwd=site_dir)
    invoke([*args, "rm", "-sf", "safe-tls", "safe-web", "safe-db"], cwd=site_dir)
    for network in (obj["network"], obj["edge_network"]):
        if resource_exists("network", network):
            assert_owned_network(network, conf["SITE_SLUG"])
            invoke(["docker", "network", "rm", network])
    cleanup_owned_volumes(obj, conf["SITE_SLUG"], strict=True)
    shutil.rmtree(runtime)
    print("[ok] Safe preview web, disposable MySQL, networks and files removed")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("--site-dir", type=Path, required=True)
    parser.add_argument("--proxy-dir", type=Path)
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args()
    try:
        site_dir = args.site_dir.absolute()
        if args.action == "start":
            if not args.proxy_dir:
                raise ValueError("--proxy-dir required for safe start")
            safe_start(site_dir, args.proxy_dir.absolute(), args.port)
        else:
            safe_stop(site_dir)
        return 0
    except OperationError as error:
        print("[error] " + error.code + ": " + str(error), file=sys.stderr)
        return error.exit_code
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as e:
        print("[error] Safe preview: " + str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
