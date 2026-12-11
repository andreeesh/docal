"""Read-only validation of an existing Docal MySQL source, without a public CLI.

VALID proves current association under the local trusted-UID/daemon model. It
does not prove historical data provenance, SQL consistency or restore authority.
"""
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from docker_readonly import DockerReader, QueryError, decode
from operation_coordinator import OperationError, canonical_scope, operation
from snapshot_store import SnapshotError, load_or_create_site_identity


P = "com.docker.compose."
HEX = re.compile(r"[a-f0-9]{64}\Z")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME | os.O_CLOEXEC
DEPENDENCIES = {"include", "extends", "env_file", "label_file", "configs", "secrets",
                "provider", "models", "volumes_from"}


@dataclass(frozen=True)
class OwnershipResult:
    status: str
    code: str
    source: dict | None = None
    readiness: str = "UNKNOWN"
    readiness_code: str = "DB_NOT_VERIFIED"

    def to_dict(self):
        # A detached JSON value; no exceptions, paths, labels, commands or Env.
        return json.loads(json.dumps({"format_version": 1, "status": self.status,
            "code": self.code, "readiness": self.readiness,
            "readiness_code": self.readiness_code, "source": self.source}))


class _Reject(Exception):
    def __init__(self, code, status="AMBIGUOUS"):
        self.code, self.status = code, status


def _need(condition, code="DB_METADATA_INCOMPLETE", status="AMBIGUOUS"):
    if not condition:
        raise _Reject(code, status)


def _hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _shape(value, keys):
    _need(isinstance(value, dict) and set(keys) <= set(value))


def _no_dependencies(value):
    if isinstance(value, dict):
        _need(not (set(value) & DEPENDENCIES), "DB_COMPOSE_UNSUPPORTED")
        for child in value.values():
            _no_dependencies(child)
    elif isinstance(value, list):
        for child in value:
            _no_dependencies(child)


def _compose_input(data):
    """Accept the generated block-YAML subset or JSON, before Compose parses it.

    This is a conservative syntax gate, not a YAML parser. Compose performs the
    actual parsing/normalization. Reject dependencies and YAML indirection which
    could hide include/extends or cause filesystem/network work during config.
    """
    text = data.decode("utf-8")
    if text.lstrip().startswith("{"):
        _no_dependencies(decode(text))
        return
    block = None
    for line in text.splitlines():
        _need("\t" not in line, "DB_COMPOSE_UNSUPPORTED")
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if not stripped or stripped.startswith("#"):
            continue
        if block is not None and indent > block:
            continue
        block = None
        _need(not stripped.startswith(("%", "---", "...", "?")), "DB_COMPOSE_UNSUPPORTED")
        item = stripped[2:] if stripped.startswith("- ") else stripped
        match = re.match(r"([A-Za-z0-9_.-]+):(?:\s+(.*)|$)", item)
        if match:
            key, value = match.group(1), match.group(2) or ""
            _need(key not in DEPENDENCIES, "DB_COMPOSE_UNSUPPORTED")
            if re.fullmatch(r"[|>][-+]?(?:\s+#.*)?", value):
                block = indent
                continue
        else:
            _need(stripped.startswith("- "), "DB_COMPOSE_UNSUPPORTED")
            value = item
        # Ignore quoted scalar contents; quotes must close on the same line.
        quote, visible, index = None, "", 0
        while index < len(value):
            char = value[index]
            if quote:
                if quote == '"' and char == "\\":
                    index += 2
                    continue
                if char == quote:
                    if quote == "'" and value[index:index + 2] == "''":
                        index += 2
                        continue
                    quote = None
            elif char == "#":
                break
            elif char in "\"'":
                quote = char
            else:
                visible += char
            index += 1
        _need(quote is None and not any(char in visible for char in "{}&*!"), "DB_COMPOSE_UNSUPPORTED")


def _file(fd, name):
    child = os.open(name, FILE_FLAGS, dir_fd=fd)
    try:
        obj = os.fstat(child)
        _need(stat.S_ISREG(obj.st_mode) and obj.st_uid == os.geteuid() and obj.st_nlink == 1
              and not obj.st_mode & 0o022 and obj.st_size <= 1024 * 1024,
              "DB_UNSAFE_SITE", "INVALID")
        with os.fdopen(os.dup(child), "rb") as stream:
            data = stream.read(1024 * 1024 + 1)
        _need(len(data) <= 1024 * 1024, "DB_INPUT_LIMIT")
        after = os.fstat(child)
        _need((obj.st_ino, obj.st_size, obj.st_mtime_ns, obj.st_ctime_ns) ==
              (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns), "DB_STATE_CHANGED")
        return data, [obj.st_dev, obj.st_ino, obj.st_mode, obj.st_uid,
                      obj.st_mtime_ns, obj.st_ctime_ns, hashlib.sha256(data).hexdigest()]
    finally:
        os.close(child)


def _site(root, slug, expected_id):
    root = Path(canonical_scope(root))
    site = root / slug
    canonical_scope(site)
    with ExitStack() as stack:
        fd = os.open(root, DIR_FLAGS)
        stack.callback(os.close, fd)
        fd = os.open(slug, DIR_FLAGS, dir_fd=fd)
        stack.callback(os.close, fd)
        obj = os.fstat(fd)
        _need(obj.st_uid == os.geteuid(), "DB_UNSAFE_SITE", "INVALID")
        _need(not os.path.lexists(site / ".docal-safe-runtime"), "DB_SAFE_RUNTIME_ACTIVE")
        contents, files = {}, {}
        for name in ("docker-compose.yml", ".env", ".docal-snapshot-identity.json"):
            try:
                contents[name], files[name] = _file(fd, name)
            except FileNotFoundError:
                if name == ".docal-snapshot-identity.json":
                    raise _Reject("DB_IDENTITY_MISSING") from None
                raise
        identity = load_or_create_site_identity(site, create=False)
        _need(identity.site_id == expected_id, "DB_IDENTITY_MISMATCH", "INVALID")
        _compose_input(contents["docker-compose.yml"])
        # Marker parsing remains SnapshotStore's responsibility; pin the same
        # marker bytes/inode around that independent no-create read.
        _need(_file(fd, ".docal-snapshot-identity.json")[1] == files[".docal-snapshot-identity.json"],
              "DB_STATE_CHANGED")
        return site, identity, {"path": str(site), "directory": [obj.st_dev, obj.st_ino, obj.st_uid],
                                "files": files}


def _configuration(config, hashes, site):
    _shape(config, ("name", "services", "volumes", "networks"))
    _no_dependencies(config)
    _need(config["name"] == site.name, "DB_CONFIG_MISMATCH", "INVALID")
    services, volumes, networks = (config[key] for key in ("services", "volumes", "networks"))
    _need(isinstance(services, dict) and set(services) == {"db", "wordpress", "wp-init"}
          and isinstance(volumes, dict) and set(volumes) == {"db-data", "db-socket"}
          and isinstance(networks, dict) and set(networks) == {"docal-proxy"}
          and set(hashes) == set(services), "DB_COMPOSE_UNSUPPORTED")
    _shape(networks["docal-proxy"], ("name", "external"))
    _need(networks["docal-proxy"]["external"] is True
          and networks["docal-proxy"]["name"] == "docal-proxy", "DB_COMPOSE_UNSUPPORTED")
    for key, spec in volumes.items():
        _shape(spec, ("name",))
        _need(spec["name"] == site.name + "_" + key and not spec.get("external")
              and spec.get("driver", "local") == "local" and not spec.get("driver_opts"),
              "DB_VOLUME_CONFIGURATION", "INVALID")
    mounts = {}
    for service, spec in services.items():
        _shape(spec, ("image", "volumes"))
        expected_name = {"db": "docal-" + site.name + "-db",
                         "wordpress": "docal-" + site.name + "-wp"}.get(service)
        _need(spec.get("container_name") == expected_name, "DB_CONFIG_MISMATCH", "INVALID")
        _need(not any(key in spec for key in ("network_mode", "volumes_from", "tmpfs")), "DB_COMPOSE_UNSUPPORTED")
        current = {}
        _need(isinstance(spec["volumes"], list))
        for mount in spec["volumes"]:
            _shape(mount, ("type", "source", "target"))
            kind, source, target = (mount[key] for key in ("type", "source", "target"))
            _need(all(isinstance(value, str) for value in (kind, source, target)))
            _need(target.startswith("/") and target not in current, "DB_CONFIG_MISMATCH", "INVALID")
            if kind == "volume":
                _need(source in volumes and not mount.get("volume", {}).get("subpath"), "DB_COMPOSE_UNSUPPORTED")
                source = volumes[source]["name"]
            else:
                _need(kind == "bind" and Path(source).is_relative_to(site) and ".." not in Path(source).parts,
                      "DB_CONFIG_MISMATCH", "INVALID")
                canonical_scope(Path(source).parent)
                _need(not Path(source).is_symlink(), "DB_UNSAFE_SITE", "INVALID")
            current[target] = (kind, source, not mount.get("read_only", False))
        mounts[service] = current
    data, socket = site.name + "_db-data", site.name + "_db-socket"
    _need(mounts["db"] == {"/var/lib/mysql": ("volume", data, True),
                           "/var/run/mysqld": ("volume", socket, True)}, "DB_MOUNT_MISMATCH", "INVALID")
    for service in ("wordpress", "wp-init"):
        _need(mounts[service].get("/var/run/mysqld") == ("volume", socket, True)
              and mounts[service].get("/var/www/html") == ("bind", str(site / "wordpress"), True)
              and all(source != data for kind, source, rw in mounts[service].values()),
              "DB_MOUNT_MISMATCH", "INVALID")
    db = services["db"]
    _need(isinstance(db["image"], str) and re.fullmatch(
        r"(?:docker\.io/(?:library/)?)?mysql:[A-Za-z0-9][A-Za-z0-9_.-]*(?:@sha256:[a-f0-9]{64})?", db["image"])
        # Compose may explicitly normalize image defaults to null. Empty lists
        # or strings have different semantics (clear defaults) and stay rejected.
        and db.get("command") is None and db.get("entrypoint") is None
        and not any(key in db for key in ("build", "devices", "privileged")),
        "DB_MYSQL_CONFIGURATION", "INVALID")
    return mounts


def _mounts(container):
    _shape(container, ("Mounts", "Labels", "Name"))
    _need(isinstance(container["Mounts"], list) and
          (container["Labels"] is None or isinstance(container["Labels"], dict)))
    actual = {}
    for mount in container["Mounts"]:
        _shape(mount, ("Type", "Source", "Destination", "RW"))
        kind, source, target = mount["Type"], mount["Source"], mount["Destination"]
        _need(all(isinstance(v, str) for v in (kind, source, target)) and type(mount["RW"]) is bool
              and target not in actual and target.startswith("/") and ".." not in Path(target).parts
              and kind in ("bind", "volume", "tmpfs"))
        _need(kind == "tmpfs" or source.startswith("/") and ".." not in Path(source).parts)
        if kind == "volume":
            _shape(mount, ("Name", "Driver"))
            _need(isinstance(mount["Name"], str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", mount["Name"])
                  and isinstance(mount["Driver"], str) and bool(mount["Driver"]))
        actual[target] = (kind, mount["Name"] if kind == "volume" else source, mount["RW"])
    return actual


def _assess(inventory, config, hashes, expected_mounts, site, engine):
    containers, volumes, project_volumes = inventory
    names = {site.name + "_db-data", site.name + "_db-socket"}
    _need(project_volumes <= names, "DB_RESOURCE_COLLISION")
    _need(set(volumes) == {"db-data", "db-socket"}, "DB_RESOURCES_MISSING")
    fingerprints, paths = {}, {}
    for logical, volume in volumes.items():
        _shape(volume, ("Name", "Driver", "Scope", "CreatedAt", "Mountpoint", "Options", "Labels"))
        _need(isinstance(volume["Labels"], dict) and isinstance(volume["CreatedAt"], str)
              and bool(volume["CreatedAt"]) and isinstance(volume["Mountpoint"], str)
              and Path(volume["Mountpoint"]).is_absolute() and ".." not in Path(volume["Mountpoint"]).parts)
        _need(volume["Name"] == site.name + "_" + logical and volume["Driver"] == "local"
              and volume["Scope"] == "local" and volume["Options"] in (None, {})
              and volume["Labels"].get(P + "project") == site.name
              and volume["Labels"].get(P + "volume") == logical, "DB_VOLUME_MISMATCH", "INVALID")
        fingerprints[logical] = _hash(volume)
        paths[logical] = Path(volume["Mountpoint"])
        _need(paths[logical] == Path(engine["Root"]) / "volumes" / volume["Name"] / "_data",
              "DB_VOLUME_MISMATCH", "INVALID")
    _need(paths["db-data"] != paths["db-socket"] and not any(
        paths[a] in paths[b].parents for a, b in (("db-data", "db-socket"), ("db-socket", "db-data"))),
        "DB_VOLUME_MISMATCH", "INVALID")
    participants, by_service = {}, {}
    for key, container in containers.items():
        actual = _mounts(container)  # Every container, including stopped foreign holders.
        labels = container["Labels"] or {}
        project = labels.get(P + "project")
        expected_name = container["Name"] in ("/docal-" + site.name + "-db", "/docal-" + site.name + "-wp")
        touches = any(mount["Type"] == "volume" and mount.get("Name") in names
                      or any(Path(mount["Source"]) == path or path in Path(mount["Source"]).parents
                             or Path(mount["Source"]) in path.parents
                             for path in paths.values()) for mount in container["Mounts"])
        if project != site.name:
            _need(not expected_name, "DB_RESOURCE_COLLISION")
            _need(not touches, "DB_VOLUME_SHARED")
            continue
        _need(labels.get(P + "project.working_dir") == str(site)
              and labels.get(P + "project.config_files") == str(site / "docker-compose.yml"),
              "DB_RESOURCE_COLLISION")
        service = labels.get(P + "service")
        _need(service in config["services"] and service not in by_service, "DB_RESOURCE_COLLISION")
        _need(labels.get(P + "config-hash") == hashes[service], "DB_CONFIG_HASH_MISMATCH")
        _need(actual == expected_mounts[service], "DB_MOUNT_MISMATCH", "INVALID")
        spec = config["services"][service]
        _need(not spec.get("container_name") or container["Name"] == "/" + spec["container_name"],
              "DB_CONTAINER_MISMATCH", "INVALID")
        _shape(container, ("ConfigImage", "Image", "State", "Health", "RestartCount"))
        _need(container["ConfigImage"] == spec["image"] and isinstance(container["Image"], str)
              and re.fullmatch(r"sha256:[a-f0-9]{64}", container["Image"]), "DB_IMAGE_MISMATCH", "INVALID")
        for mount in container["Mounts"]:
            if mount["Type"] == "volume":
                logical = next((name for name, vol in volumes.items() if vol["Name"] == mount["Name"]), None)
                _need(logical is not None and mount["Driver"] == "local"
                      and mount["Source"] == str(paths[logical]), "DB_MOUNT_MISMATCH", "INVALID")
        participants[key] = {"service": service, "image": container["Image"],
                             "labels": _hash(labels), "mounts": actual}
        by_service[service] = key
    _need("db" in by_service, "DB_RESOURCES_MISSING")
    db = containers[by_service["db"]]
    state = db["State"]
    _shape(state, ("Status", "Running", "Paused", "Restarting", "Dead", "Pid", "StartedAt", "FinishedAt"))
    _need(state["Status"] in ("created", "running", "paused", "restarting", "removing", "exited", "dead")
          and all(type(state[k]) is bool for k in ("Running", "Paused", "Restarting", "Dead"))
          and type(state["Pid"]) is int and type(db["RestartCount"]) is int
          and all(isinstance(state[k], str) for k in ("StartedAt", "FinishedAt")))
    _need(db["Health"] in (None, "healthy", "unhealthy", "starting"))
    healthy = state["Status"] == "running" and state["Running"] and not any(
        state[k] for k in ("Paused", "Restarting", "Dead")) and db["Health"] == "healthy"
    readiness_code = "DB_READY" if healthy else "DB_NOT_RUNNING" if not state["Running"] else "DB_NOT_HEALTHY"
    return {"containers": participants, "volumes": fingerprints}, db, readiness_code


def validate_database_source(sites_dir, slug, *, expected_site_id=None, expected_engine_id=None,
                             docker_host=None, previous_binding=None, lock_timeout=None, query_timeout=30):
    """Return a detached observation; callers must revalidate before later use.

    Required expectations come from the caller's trusted site/engine selection,
    never implicitly adopted from the marker/daemon being inspected. The only
    persistent writes are the coordinator's permanent lock metadata. No store
    lock, marker creation, lifecycle command, SQL or dump is performed.
    """
    try:
        with operation(sites_dir, timeout=lock_timeout):
            _need(isinstance(slug, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug),
                  "DB_ARGUMENT_INVALID", "INVALID")
            _need(expected_site_id is not None and expected_engine_id is not None and docker_host is not None,
                  "DB_EXPECTATION_REQUIRED")
            _need(isinstance(expected_site_id, str) and re.fullmatch(r"[a-f0-9]{32}", expected_site_id)
                  and isinstance(expected_engine_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,127}", expected_engine_id)
                  and (previous_binding is None or isinstance(previous_binding, str) and HEX.fullmatch(previous_binding)),
                  "DB_ARGUMENT_INVALID", "INVALID")
            site, identity, files = _site(sites_dir, slug, expected_site_id)
            reader = DockerReader(site, docker_host, query_timeout)
            engine = reader.engine()
            _shape(engine, ("ID", "Root", "OS"))
            _need(engine["ID"] == expected_engine_id, "DB_ENGINE_MISMATCH", "INVALID")
            _need(engine["OS"] == "linux" and isinstance(engine["Root"], str)
                  and Path(engine["Root"]).is_absolute() and ".." not in Path(engine["Root"]).parts,
                  "DB_ENGINE_UNSUPPORTED")
            config, hashes = reader.configuration()
            mounts = _configuration(config, hashes, site)
            _need(_site(sites_dir, slug, expected_site_id)[2] == files, "DB_STATE_CHANGED")
            ownership, db, readiness = _assess(reader.inventory(), config, hashes, mounts, site, engine)
            # A second complete holder scan and config/identity/engine check.
            ownership2, db2, readiness2 = _assess(reader.inventory(), config, hashes, mounts, site, engine)
            _need(ownership == ownership2 and db["State"] == db2["State"]
                  and db["Health"] == db2["Health"] and db["RestartCount"] == db2["RestartCount"]
                  and readiness == readiness2, "DB_STATE_CHANGED")
            _need(reader.configuration() == (config, hashes) and reader.engine() == engine
                  and _site(sites_dir, slug, expected_site_id)[2] == files, "DB_STATE_CHANGED")
            binding = _hash({"identity": identity.to_dict(), "files": files,
                             "engine": expected_engine_id, "config": _hash(config), "ownership": ownership})
            _need(previous_binding is None or previous_binding == binding, "DB_SOURCE_REPLACED", "INVALID")
            source = {"identity": identity.to_dict(), "engine_id": expected_engine_id,
                      "container_id": db["Id"], "image_id": db["Image"],
                      "container_state": db["State"]["Status"], "health": db["Health"],
                      "volume_fingerprints": ownership["volumes"], "binding": binding}
            result = OwnershipResult("VALID", "DB_OWNERSHIP_VALID", source,
                                     "READY" if readiness == "DB_READY" else "NOT_READY", readiness)
        return result  # Lock exit/replacement checks must succeed first.
    except _Reject as error:
        return OwnershipResult(error.status, error.code)
    except OperationError as error:
        return OwnershipResult("AMBIGUOUS", error.code)
    except SnapshotError as error:
        status = "AMBIGUOUS" if error.code in ("IDENTITY_MISSING", "SITE_UNAVAILABLE", "STORE_UNAVAILABLE") else "INVALID"
        return OwnershipResult(status, "DB_" + error.code)
    except QueryError as error:
        return OwnershipResult("AMBIGUOUS", error.code)
    except FileNotFoundError:
        return OwnershipResult("AMBIGUOUS", "DB_SITE_INPUT_MISSING")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return OwnershipResult("AMBIGUOUS", "DB_INSPECTION_INCOMPLETE")
