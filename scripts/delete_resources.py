#!/usr/bin/env python3
"""Verified Compose deletion. No site-file cleanup, forced removal or discovery by slug alone."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

from operation_coordinator import OperationError, canonical_scope, child_options, operation


PREFIX = "com.docker.compose."
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class DeleteError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require(condition, message, code="DELETE_UNVERIFIED"):
    if not condition:
        raise DeleteError(code, message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_file(parent, name, private=False):
    fd = os.open(name, FILE_FLAGS, dir_fd=parent)
    try:
        obj = os.fstat(fd)
        require(stat.S_ISREG(obj.st_mode) and obj.st_uid == os.getuid()
                and obj.st_nlink == 1 and obj.st_size <= 1024 * 1024
                and not stat.S_IMODE(obj.st_mode) & 0o022
                and (not private or stat.S_IMODE(obj.st_mode) == 0o600),
                "Unsafe deletion input or receipt")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(1024 * 1024 + 1)
        require(len(data) <= 1024 * 1024, "Deletion input is too large")
        return data
    finally:
        os.close(fd)


@contextmanager
def receipt_directory(home, site):
    # Custom homes need not exist yet. Create components through directory
    # descriptors; the receipt is deliberately outside the preserved site.
    home = Path(canonical_scope(home))
    state = home / "delete-receipts"
    require(state != site and site not in state.parents and state not in site.parents,
            "Receipt state overlaps the site")
    parent = os.open("/", DIRECTORY_FLAGS)
    try:
        for part in home.parts[1:]:
            try:
                os.mkdir(part, 0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=parent)
            os.close(parent)
            parent = child
            obj = os.fstat(parent)
            mode = stat.S_IMODE(obj.st_mode)
            require(obj.st_uid in (0, os.getuid()) and (not mode & 0o022
                    or (obj.st_uid == 0 and mode & stat.S_ISVTX)), "Unsafe Docal state directory")
    except BaseException:
        os.close(parent)
        raise
    fd = None
    try:
        try:
            os.mkdir("delete-receipts", 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        fd = os.open("delete-receipts", DIRECTORY_FLAGS, dir_fd=parent)
        obj = os.fstat(fd)
        require(obj.st_uid == os.getuid() and stat.S_IMODE(obj.st_mode) == 0o700,
                "Deletion receipt directory must be private (0700)")
        os.fsync(parent)
        yield fd
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def save_receipt(fd, name, value):
    temporary = ".pending-" + uuid.uuid4().hex
    out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                  0o600, dir_fd=fd)
    try:
        with os.fdopen(out, "wb") as stream:
            stream.write((json.dumps(value, sort_keys=True) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        # No overwrite: a collision must not discard prior evidence.
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=fd)
    os.fsync(fd)


class Deletion:
    def __init__(self, site):
        self.site = Path(canonical_scope(site))
        self.slug = self.site.name
        require(re.fullmatch(r"[a-z0-9][a-z0-9-]*", self.slug), "Invalid site slug")
        self.compose_file = str(self.site / "docker-compose.yml")
        self.compose = ["compose", "--project-directory", str(self.site),
                        "--file", self.compose_file, "--env-file", str(self.site / ".env"),
                        "--project-name", self.slug, "--profile", "*"]
        # Pin the single Docal configuration. Never inherit remove-orphans,
        # project/file/profile selectors or implicit Compose override files.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}

    def docker(self, *args, check=True):
        try:
            result = subprocess.run(["docker", *args], cwd=self.site, text=True,
                                    capture_output=True, timeout=180, **child_options(self.env))
        except (OSError, subprocess.TimeoutExpired) as error:
            raise DeleteError("DELETE_DOCKER_UNAVAILABLE", "Docker did not provide a conclusive result") from error
        if check:
            require(result.returncode == 0, "Docker query failed; deletion cannot be verified",
                    "DELETE_DOCKER_UNAVAILABLE")
        # Do not echo Docker output: config/inspect may contain credentials.
        return result

    def json(self, *args):
        try:
            return json.loads(self.docker(*args).stdout)
        except (ValueError, TypeError) as error:
            raise DeleteError("DELETE_UNVERIFIED", "Docker returned invalid metadata") from error

    def inspect(self, kind, ref):
        records = self.json(kind, "inspect", ref)
        require(isinstance(records, list) and len(records) == 1 and isinstance(records[0], dict),
                "Docker returned incomplete resource metadata")
        return records[0]

    def engine(self):
        value = self.json("info", "--format", "{{json .ID}}")
        require(isinstance(value, str) and bool(value.strip()), "Missing Docker Engine identity")
        return value

    def files(self):
        fd = os.open(self.site, DIRECTORY_FLAGS)
        try:
            obj = os.fstat(fd)
            contents = {name: hashlib.sha256(read_file(fd, name)).hexdigest()
                        for name in ("docker-compose.yml", ".env")}
            return {"site": str(self.site), "device": obj.st_dev, "inode": obj.st_ino,
                    "files": contents}
        finally:
            os.close(fd)

    def configuration(self):
        config = self.json(*self.compose, "config", "--format", "json")
        require(isinstance(config, dict) and config.get("name") == self.slug,
                "Unexpected Compose project")
        services, volumes, networks = (config.get(key) for key in ("services", "volumes", "networks"))
        require(isinstance(services, dict) and set(services) == {"db", "wordpress", "wp-init"}
                and isinstance(volumes, dict) and set(volumes) == {"db-data", "db-socket"}
                and isinstance(networks, dict) and set(networks) == {"docal-proxy"},
                "Unsupported Compose resources; inspect the site configuration before deleting")
        require(networks["docal-proxy"].get("external") is True
                and networks["docal-proxy"].get("name") == "docal-proxy",
                "The shared docal-proxy network must remain external")
        self.volumes = {}
        for logical, spec in volumes.items():
            name = self.slug + "_" + logical
            require(isinstance(spec, dict) and spec.get("name") == name
                    and not spec.get("external") and spec.get("driver", "local") == "local"
                    and not spec.get("driver_opts"), "Unsupported or external site volume")
            self.volumes[name] = logical
        self.services = services
        self.container_names = {"docal-" + self.slug + "-db", "docal-" + self.slug + "-wp"}
        self.mounts = {}
        for service, spec in services.items():
            require(isinstance(spec, dict), "Invalid Compose service")
            expected_name = {"db": "docal-" + self.slug + "-db",
                             "wordpress": "docal-" + self.slug + "-wp"}.get(service)
            require(spec.get("container_name") == expected_name, "Unexpected container name")
            mounts = {}
            for mount in spec.get("volumes", []):
                require(isinstance(mount, dict), "Invalid Compose mount")
                kind, source, target = (mount.get(key) for key in ("type", "source", "target"))
                require(isinstance(target, str) and target not in mounts, "Invalid mount target")
                if kind == "volume":
                    require(source in volumes, "Unmanaged or anonymous Compose volume")
                    source = volumes[source]["name"]
                else:
                    require(kind == "bind" and isinstance(source, str)
                            and Path(source).is_relative_to(self.site)
                            and ".." not in Path(source).parts, "Mount escapes the site")
                mounts[target] = (kind, source)
            self.mounts[service] = mounts
        require(self.mounts["db"].get("/var/lib/mysql") == ("volume", self.slug + "_db-data")
                and self.mounts["db"].get("/var/run/mysqld") == ("volume", self.slug + "_db-socket"),
                "Unexpected MySQL mount layout")
        return digest(config)

    def listing(self, kind, *filters):
        args = [kind, "ls"]
        if kind == "container":
            args += ["--all", "--no-trunc"]
        args += ["--format", "{{json .}}", *filters]
        try:
            records = [json.loads(line) for line in self.docker(*args).stdout.splitlines() if line.strip()]
        except ValueError as error:
            raise DeleteError("DELETE_UNVERIFIED", "Invalid Docker inventory") from error
        key = "ID" if kind == "container" else "Name"
        require(all(isinstance(row, dict) and isinstance(row.get(key), str) and row[key]
                    and (kind != "container" or (re.fullmatch(r"[0-9a-f]{64}", row[key])
                         and isinstance(row.get("Names"), str) and row["Names"])) for row in records),
                "Incomplete Docker inventory")
        result = {row[key]: row for row in records}
        require(len(result) == len(records), "Duplicate Docker inventory records")
        return result

    def inventory(self, recorded_ids=()):
        all_containers = self.listing("container")
        project_containers = self.listing("container", "--filter", "label=" + PREFIX + "project=" + self.slug)
        require(set(project_containers) <= set(all_containers), "Container inventory changed")
        candidates = set(project_containers) | (set(recorded_ids) & set(all_containers)) | {
            key for key, row in all_containers.items() if row["Names"] in self.container_names}
        containers = {}
        for key in sorted(candidates):
            obj = self.inspect("container", key)
            # Runtime health/state changes do not change ownership. Never retain
            # container environments (credentials) in the deletion evidence.
            containers[key] = {"Id": obj.get("Id"), "Name": obj.get("Name"),
                               "Config": {"Labels": obj.get("Config", {}).get("Labels")},
                               "Mounts": sorted(obj["Mounts"], key=lambda item: json.dumps(item, sort_keys=True))
                               if isinstance(obj.get("Mounts"), list) else None}
        all_volumes = self.listing("volume")
        project_volumes = self.listing("volume", "--filter", "label=" + PREFIX + "project=" + self.slug)
        require(set(project_volumes) <= set(all_volumes), "Volume inventory changed")
        require(set(project_volumes) <= set(self.volumes), "Unexpected project volumes; ownership is ambiguous")
        volumes = {key: self.inspect("volume", key) for key in sorted(set(all_volumes) & set(self.volumes))}
        return containers, volumes

    def ownership(self, containers, volumes, receipt):
        witnessed = set()
        for key, obj in containers.items():
            labels = obj.get("Config", {}).get("Labels")
            require(isinstance(labels, dict), "Missing container ownership labels")
            service = labels.get(PREFIX + "service")
            require(obj.get("Id") == key and labels.get(PREFIX + "project") == self.slug
                    and labels.get(PREFIX + "project.working_dir") == str(self.site)
                    and labels.get(PREFIX + "project.config_files") == self.compose_file
                    and bool(labels.get(PREFIX + "config-hash")) and service in self.services,
                    "Container collision or ambiguous Compose ownership: " + key[:12])
            expected_name = self.services[service].get("container_name")
            require(not expected_name or obj.get("Name") == "/" + expected_name,
                    "Container name/metadata mismatch")
            mounts = obj.get("Mounts")
            require(isinstance(mounts, list), "Missing container mounts")
            actual = {}
            for mount in mounts:
                require(isinstance(mount, dict), "Invalid container mount metadata")
                target, kind = mount.get("Destination"), mount.get("Type")
                source = mount.get("Name") if kind == "volume" else mount.get("Source")
                require(isinstance(target, str) and isinstance(source, str) and target not in actual,
                        "Incomplete container mount metadata")
                actual[target] = (kind, source)
                if kind == "volume":
                    witnessed.add(source)
            require(actual == self.mounts[service], "Container mounts do not match this site's configuration")
        fingerprints = {}
        for name, obj in volumes.items():
            labels = obj.get("Labels")
            require(obj.get("Name") == name and obj.get("Driver") == "local"
                    and obj.get("Scope") == "local" and "Options" in obj and not obj["Options"]
                    and isinstance(obj.get("CreatedAt"), str) and bool(obj["CreatedAt"])
                    and isinstance(obj.get("Mountpoint"), str) and bool(obj["Mountpoint"])
                    and isinstance(labels, dict) and labels.get(PREFIX + "project") == self.slug
                    and labels.get(PREFIX + "volume") == self.volumes[name],
                    "Volume collision or incomplete ownership metadata: " + name)
            # Docker volumes have no immutable object ID. Include creation time,
            # location, labels and driver options; never infer ownership by name.
            fingerprint = {key: obj[key] for key in
                           ("Name", "CreatedAt", "Driver", "Scope", "Options", "Labels", "Mountpoint")}
            old = receipt.get("volumes", {}).get(name) if receipt else None
            require((old == fingerprint if receipt is not None else name in witnessed),
                    "Volume has no verified site provenance (or was replaced): " + name)
            fingerprints[name] = fingerprint
        return fingerprints

    def execute(self, home):
        runtime = self.site / ".docal-safe-runtime"
        require(not runtime.exists() and not runtime.is_symlink(),
                "Safe Start runtime exists; run docal stop for this site and inspect its result before delete",
                "DELETE_SAFE_RUNTIME")
        binding = self.files()
        binding.update(engine=self.engine(), configuration=self.configuration())
        name = digest(str(self.site)) + ".json"
        with receipt_directory(home, self.site) as directory:
            try:
                receipt = json.loads(read_file(directory, name, private=True))
            except FileNotFoundError:
                receipt = None
            require(receipt is None or (isinstance(receipt, dict) and receipt.get("version") == 1
                    and set(receipt) == {"version", "binding", "volumes", "containers"}
                    and receipt.get("binding") == binding and isinstance(receipt.get("volumes"), dict)
                    and set(receipt["volumes"]) <= set(self.volumes)
                    and isinstance(receipt.get("containers"), list)
                    and all(isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key)
                            for key in receipt["containers"])),
                    "Deletion receipt does not match this site, configuration or Docker Engine")
            recorded_ids = receipt["containers"] if receipt else []
            containers, volumes = self.inventory(recorded_ids)
            require(receipt is None or set(containers) <= set(recorded_ids),
                    "New containers appeared after partial deletion; inspect before continuing")
            fingerprints = self.ownership(containers, volumes, receipt)
            if receipt is None:
                receipt = {"version": 1, "binding": binding, "volumes": fingerprints,
                           "containers": sorted(containers)}
                save_receipt(directory, name, receipt)
            recorded_ids = receipt["containers"]
            require(self.engine() == binding["engine"] and self.files() == {
                key: value for key, value in binding.items() if key not in ("engine", "configuration")},
                "Site or Docker Engine changed before removal")
            # A second inventory catches observed changes during validation.
            current = self.inventory(recorded_ids)
            require(current == (containers, volumes), "Docker resources changed before removal")
            result = self.docker(*self.compose, "down", "-v", check=False)
            require(self.engine() == binding["engine"], "Docker Engine changed during removal")
            remaining_containers, remaining_volumes = self.inventory(recorded_ids)
            # Also detect a surviving original container that lost its labels/name.
            survivors = set(recorded_ids) & set(self.listing("container"))
            pending = sorted(set(remaining_volumes) | set(remaining_containers) | survivors)
            require(result.returncode == 0 and not pending,
                    "Docker removal incomplete (Compose exit " + str(result.returncode) + "). "
                    + ("Pending resources: " + ", ".join(pending) + ". " if pending else "")
                    + "Inspect resources and retry after resolving the cause; no forced cleanup was attempted.",
                    "DELETE_INCOMPLETE")
            require(self.files() == {key: value for key, value in binding.items()
                                     if key not in ("engine", "configuration")},
                    "Site changed during removal")
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-dir", required=True, type=Path)
    parser.add_argument("--docal-home", required=True, type=Path)
    args = parser.parse_args()
    try:
        with operation(args.site_dir.absolute().parent):
            Deletion(args.site_dir).execute(args.docal_home)
    except (DeleteError, OperationError, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        code = getattr(error, "code", "DELETE_UNVERIFIED")
        message = str(error) if isinstance(error, (DeleteError, OperationError)) else "Cannot safely verify deletion inputs or state"
        print(json.dumps({"error": {"code": code, "message": message}}), file=sys.stderr)
        return getattr(error, "exit_code", 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
