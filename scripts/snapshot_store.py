#!/usr/bin/env python3
"""Private, Docker-independent primitives for Docal snapshot storage.

This module deliberately does not create snapshots from WordPress or MySQL,
and is not wired into the Docal CLI yet. It provides site identity, private
storage, per-site locking, staged publication, versioned manifests and payload
integrity checks for later snapshot operations.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ctypes
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time
from typing import BinaryIO, Iterator, Mapping
import uuid


FORMAT_VERSION = 1
IDENTITY_FILENAME = ".docal-snapshot-identity.json"
MANIFEST_FILENAME = "manifest.json"
MANIFEST_CHECKSUM_FILENAME = "manifest.sha256"
LOCK_FILENAME = ".lock"
MAX_MANIFEST_BYTES = 64 * 1024
CHUNK_SIZE = 1024 * 1024

SNAPSHOT_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{12}Z-[0-9a-f]{12}$")
SITE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}$")
PAYLOADS_BY_KIND = {
    "database": {"database.sql.gz"},
    "full": {"database.sql.gz", "wordpress.tar.gz"},
}
CONSISTENCY_VALUES = {"transactional", "best_effort", "offline", "unknown"}
DATABASE_ENGINES = {"mysql", "mariadb", "unknown"}


class SnapshotError(Exception):
    """Stable, serializable error returned by the snapshot foundation."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, object]:
        return {"ok": False, "error": {"code": self.code, "message": self.message}}


@dataclass(frozen=True)
class SiteIdentity:
    """Public identity fields plus a private, in-memory canonical site path."""

    site_id: str
    path_binding: str
    _canonical_path: Path = field(repr=False, compare=False)

    def to_dict(self) -> dict[str, str]:
        """Return safe identity data; never serialize the local path."""
        return {"site_id": self.site_id, "path_binding": self.path_binding}


def resolve_store_root(
    explicit: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve an absolute, configurable root without creating it."""
    env = os.environ if environ is None else environ
    configured = explicit if explicit is not None else env.get("DOCAL_SNAPSHOTS_DIR")
    if configured is not None:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            raise SnapshotError("INVALID_STORE_PATH", "Snapshot store path must be absolute")
        return path

    xdg = env.get("XDG_DATA_HOME")
    if xdg:
        xdg_path = Path(xdg).expanduser()
        if not xdg_path.is_absolute():
            raise SnapshotError("INVALID_STORE_PATH", "XDG_DATA_HOME must be absolute")
        return xdg_path / "docal" / "snapshots"

    home_path = Path(home).expanduser() if home is not None else Path.home()
    if not home_path.is_absolute():
        raise SnapshotError("INVALID_STORE_PATH", "Home directory must be absolute")
    return home_path / ".local" / "share" / "docal" / "snapshots"


def generate_snapshot_id(now: datetime | None = None) -> str:
    """Create a lexically time-sortable ID with a random collision suffix."""
    instant = datetime.now(timezone.utc) if now is None else now
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise SnapshotError("INVALID_ARGUMENT", "Snapshot timestamp must include a timezone")
    instant = instant.astimezone(timezone.utc)
    return instant.strftime("%Y%m%dT%H%M%S%fZ") + "-" + secrets.token_hex(6)


def _canonical_site_path(site_dir: str | os.PathLike[str]) -> Path:
    path = Path(site_dir).expanduser()
    if ".." in path.parts:
        raise SnapshotError("UNSAFE_SITE_PATH", "Site path contains a parent reference")
    absolute = path.absolute()
    return Path("/") / absolute.relative_to(absolute.anchor)


def _path_binding(site_id: str, canonical_path: Path) -> str:
    material = b"docal-site-path-v1\0" + site_id.encode("ascii") + b"\0"
    material += os.fsencode(canonical_path)
    return hashlib.sha256(material).hexdigest()


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME


def _sync_directory(fd: int, *, published: bool = False) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if published:
            raise SnapshotError("DURABILITY_UNCERTAIN", "Publication is visible but durability is uncertain") from exc
        raise SnapshotError("IO_ERROR", "Cannot sync snapshot storage directory") from exc


@contextmanager
def _directory_at(parent: int, name: str, *, private: bool = False,
                  create: bool = False, missing: str = "SNAPSHOT_NOT_FOUND",
                  unsafe: str = "UNSAFE_STORE_PATH") -> Iterator[int]:
    try:
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        flags = _DIR_FLAGS | (os.O_NOATIME if private else 0)
        fd = os.open(name, flags, dir_fd=parent)
    except FileNotFoundError as exc:
        raise SnapshotError(missing, "Directory is unavailable") from exc
    except OSError as exc:
        code = unsafe if exc.errno in (errno.ENOTDIR, errno.ELOOP) else "STORE_UNAVAILABLE"
        raise SnapshotError(code, "Cannot safely open directory") from exc
    try:
        info = os.fstat(fd)
        if private:
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                code = "UNSAFE_PATH" if unsafe == "UNSAFE_PATH" else "UNSAFE_PERMISSIONS"
                raise SnapshotError(code, "Storage must be private and user-owned")
        elif (info.st_uid not in (0, os.geteuid()) or
              (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
            raise SnapshotError(unsafe, "Directory ancestry must be under trusted ownership")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _directory(path: Path, *, create: bool = False, private: bool = False,
               site: bool = False) -> Iterator[int]:
    """Open each component relative to its pinned parent on the Linux filesystem."""
    with ExitStack() as stack:
        fd = os.open("/", _DIR_FLAGS)
        stack.callback(os.close, fd)
        for index, name in enumerate(path.parts[1:], start=1):
            parent = fd
            fd = stack.enter_context(_directory_at(
                parent, name, private=private and index == len(path.parts) - 1, create=create,
                missing="SITE_UNAVAILABLE" if site else "SNAPSHOT_NOT_FOUND",
                unsafe="UNSAFE_SITE_PATH" if site else "UNSAFE_STORE_PATH",
            ))
            if create:
                # Include existing entries: another process may have created one
                # and exited before it synced the parent.
                _sync_directory(parent)
        yield fd


def _rename_new(parent: int, old: str, new: str) -> None:
    """Linux renameat2(RENAME_NOREPLACE), including for an empty destination directory."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise SnapshotError("UNSUPPORTED_FILESYSTEM", "Atomic no-replace rename is required")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(parent, os.fsencode(old), parent, os.fsencode(new), 1) != 0:
        err = ctypes.get_errno()
        if err in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL):
            raise SnapshotError("UNSUPPORTED_FILESYSTEM", "Atomic no-replace rename is required")
        raise OSError(err, os.strerror(err))


def _check_file(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SnapshotError("UNSAFE_PATH", "Expected a regular file with a single link")
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise SnapshotError("UNSAFE_PERMISSIONS", "Snapshot files must be private and user-owned")
    return info


@contextmanager
def _private_output(parent: int, name: str) -> Iterator[BinaryIO]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, 0o600, dir_fd=parent)
    except FileExistsError as exc:
        raise SnapshotError("PATH_COLLISION", "A staging file already exists") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, 0o600)
            _check_file(fd)
            yield stream
            stream.flush()
            os.fsync(fd)
    except BaseException:
        with suppress(OSError):
            os.unlink(name, dir_fd=parent)
        raise


def _write_private_file(parent: int, name: str, data: bytes) -> None:
    try:
        with _private_output(parent, name) as stream:
            stream.write(data)
    except OSError as exc:
        raise SnapshotError("IO_ERROR", "Cannot write private snapshot data") from exc


def _read_regular_file(parent: int, name: str, *, max_bytes: int) -> bytes:
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = _check_file(fd)
            if info.st_size <= max_bytes:
                data = stream.read(max_bytes + 1)
                if len(data) <= max_bytes:
                    return data
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise SnapshotError("UNSAFE_PATH", "Cannot safely read snapshot metadata") from exc
    raise SnapshotError("MANIFEST_INVALID", "Snapshot metadata exceeds its size limit")


def load_or_create_site_identity(
    site_dir: str | os.PathLike[str],
    *,
    create: bool = True,
) -> SiteIdentity:
    """Publish a complete, durable marker before returning a path-bound identity."""
    return _site_identity(_canonical_site_path(site_dir), create=create, sync=create)


def _site_identity(canonical: Path, *, create: bool, sync: bool) -> SiteIdentity:
    with _directory(canonical, site=True) as fd:
        if canonical == Path("/") or os.fstat(fd).st_uid != os.geteuid():
            raise SnapshotError("UNSAFE_SITE_PATH", "Site must be a user-owned directory")
        try:
            data = _read_regular_file(fd, IDENTITY_FILENAME, max_bytes=4096)
        except FileNotFoundError:
            if not create:
                raise SnapshotError("IDENTITY_MISSING", "Site identity file is missing") from None
            identity_id = uuid.uuid4().hex
            record = {"format_version": 1, "site_id": identity_id,
                      "path_binding": _path_binding(identity_id, canonical)}
            temporary = f".docal-identity-{identity_id}.tmp"
            _write_private_file(fd, temporary, _canonical_json(record))
            try:
                try:
                    _rename_new(fd, temporary, IDENTITY_FILENAME)
                except FileExistsError:
                    pass  # Another creator installed its fully written marker.
                data = _read_regular_file(fd, IDENTITY_FILENAME, max_bytes=4096)
            except OSError as exc:
                raise SnapshotError("IO_ERROR", "Cannot persist site identity") from exc
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=fd)
        except SnapshotError as exc:
            if exc.code == "UNSAFE_PATH":
                raise SnapshotError("IDENTITY_INVALID", "Cannot safely read site identity") from exc
            raise
        if sync:
            # A previous creator could have died between rename and directory fsync.
            _sync_directory(fd, published=True)
    record = _parse_identity(data)
    expected_binding = _path_binding(record["site_id"], canonical)
    if not secrets.compare_digest(record["path_binding"], expected_binding):
        raise SnapshotError("SITE_IDENTITY_MISMATCH", "Site identity is bound to a different path")
    return SiteIdentity(record["site_id"], expected_binding, canonical)


def _parse_identity(data: bytes) -> dict[str, object]:
    try:
        record = json.loads(data, object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise SnapshotError("IDENTITY_INVALID", "Site identity file is malformed") from exc
    if (not isinstance(record, dict)
            or set(record) != {"format_version", "site_id", "path_binding"}
            or type(record.get("format_version")) is not int
            or record.get("format_version") != 1
            or not isinstance(record.get("site_id"), str)
            or not SITE_ID_RE.fullmatch(record["site_id"])
            or not isinstance(record.get("path_binding"), str)
            or not SHA256_RE.fullmatch(record["path_binding"])):
        raise SnapshotError("IDENTITY_INVALID", "Site identity file has an unsupported format")
    return record


def _validate_snapshot_id(snapshot_id: str) -> None:
    if not isinstance(snapshot_id, str) or not SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise SnapshotError("INVALID_ARGUMENT", "Snapshot ID has an invalid format")


def _validate_payload_name(name: str) -> None:
    if not isinstance(name, str) or name not in {"database.sql.gz", "wordpress.tar.gz"}:
        raise SnapshotError("INVALID_MANIFEST", "Snapshot payload name is not permitted")


def _valid_version(value: object) -> bool:
    return value is None or (isinstance(value, str) and bool(VERSION_RE.fullmatch(value)))


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8") + b"\n"


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _validate_source_id(source_site_id: str) -> None:
    if not isinstance(source_site_id, str) or not SITE_ID_RE.fullmatch(source_site_id):
        raise SnapshotError("INVALID_ARGUMENT", "Source site ID has an invalid format")


@dataclass
class _InventoryScan:
    remaining: int

    def names(self, fd: int) -> list[str]:
        """Bound enumeration, preserve atime and detect directory membership changes."""
        before = os.fstat(fd)
        scan_fd = os.open(".", _DIR_FLAGS | os.O_NOATIME, dir_fd=fd)
        try:
            with os.scandir(scan_fd) as entries:
                names = []
                for entry in entries:
                    if self.remaining == 0:
                        raise SnapshotError("SCAN_LIMIT_EXCEEDED", "Inventory entry limit exceeded")
                    self.remaining -= 1
                    names.append(entry.name)
            after = os.fstat(fd)
            if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
                raise SnapshotError("SCAN_CHANGED", "Directory changed during inventory")
            return sorted(names)
        finally:
            os.close(scan_fd)


def _inventory_error(exc: Exception) -> dict[str, str]:
    if isinstance(exc, SnapshotError):
        return exc.to_dict()["error"]
    return {"code": "IO_ERROR", "message": "Cannot complete inventory filesystem read"}


def _scan_known_sites(roots: list[Path], scan: _InventoryScan) -> tuple[dict, dict]:
    candidates = {}
    scope = {"roots": [], "scan_complete": bool(roots)}
    for index, root in enumerate(roots):
        report = {"root_index": index, "scan_complete": True, "errors": []}
        try:
            with _directory(root, site=True) as root_fd:
                for ordinal, name in enumerate(scan.names(root_fd)):
                    # Site slugs are public CLI identifiers; don't echo unknown directory names.
                    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
                        continue
                    try:
                        with _directory_at(root_fd, name, unsafe="UNSAFE_SITE_PATH") as site_fd:
                            if os.fstat(site_fd).st_uid != os.geteuid():
                                raise SnapshotError("UNSAFE_SITE_PATH", "Site directory is not user-owned")
                            # Inspect configuration types without reading credentials or executing Compose.
                            for required in (".env", "docker-compose.yml"):
                                info = os.stat(required, dir_fd=site_fd, follow_symlinks=False)
                                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                                        or info.st_mode & 0o022):
                                    raise SnapshotError("UNSAFE_SITE_PATH", "Managed site configuration is unsafe")
                            data = _read_regular_file(site_fd, IDENTITY_FILENAME, max_bytes=4096)
                            record = _parse_identity(data)
                            expected = _path_binding(record["site_id"], root / name)
                            candidates.setdefault(record["site_id"], []).append({
                                "path_binding": record["path_binding"],
                                "matches_path": secrets.compare_digest(record["path_binding"], expected),
                            })
                    except (SnapshotError, OSError) as exc:
                        report["scan_complete"] = False
                        error = _inventory_error(exc)
                        if isinstance(exc, FileNotFoundError):
                            error = {"code": "IDENTITY_UNAVAILABLE",
                                     "message": "Site metadata is missing; association is uncertain"}
                        report["errors"].append({"entry_index": ordinal, **error})
        except (SnapshotError, OSError) as exc:
            report["scan_complete"] = False
            report["errors"].append(_inventory_error(exc))
        scope["roots"].append(report)
        scope["scan_complete"] = scope["scan_complete"] and report["scan_complete"]
    return candidates, scope


def _archive_association(manifest: dict, candidates: dict, scope_complete: bool) -> str:
    matches = candidates.get(manifest["site"]["site_id"], [])
    if len(matches) > 1 or any(
        not match["matches_path"] or match["path_binding"] != manifest["site"]["path_binding"]
        for match in matches
    ):
        return "conflict"
    if not scope_complete:
        return "undetermined"
    return "active" if matches else "orphan_in_scope"


def _archive_summary(manifest: dict, *, verified: bool) -> dict[str, object]:
    """Return only validated identifiers and enums, never payloads or free-text metadata."""
    return {
        "source_site_id": manifest["site"]["site_id"],
        "snapshot_id": manifest["snapshot_id"],
        "manifest_sha256": hashlib.sha256(_canonical_json(manifest)).hexdigest(),
        "format_version": manifest["format_version"],
        "kind": manifest["kind"],
        "integrity": "verified" if verified else "unchecked",
        "binding_evidence": "archive_only",
    }


class SnapshotStore:
    """Filesystem-only snapshot repository; no Docker or database dependency."""

    def __init__(self, root: str | os.PathLike[str] | None = None):
        raw_root = resolve_store_root(root)
        if ".." in raw_root.parts:
            raise SnapshotError("UNSAFE_STORE_PATH", "Store path contains a parent reference")
        try:
            root_info = raw_root.lstat()
        except FileNotFoundError:
            root_info = None
        except OSError as exc:
            raise SnapshotError("UNSAFE_STORE_PATH", "Snapshot storage root cannot be inspected") from exc
        if root_info is not None and stat.S_ISLNK(root_info.st_mode):
            raise SnapshotError("UNSAFE_STORE_PATH", "Snapshot storage root must not be a symlink")
        self.root = Path("/") / raw_root.relative_to(raw_root.anchor)

    def _check_store_location(self, sites_dir: Path | None) -> None:
        # Docal sites are direct children of resolve_sites_dir(). Its resolved
        # value also travels in SITES_DIR when invoked from the shell CLI.
        protected = [
            Path(os.environ.get("DOCAL_HOME") or Path.home() / ".docal"),
            Path(__file__).resolve().parents[1],
        ]
        if sites_dir is not None:
            protected.append(sites_dir)
        for key in ("SITES_DIR", "DOCAL_SITES_DIR", "PROXY_DIR"):
            if os.environ.get(key):
                protected.append(Path(os.environ[key]))
        for path in protected:
            try:
                boundary = path.expanduser().resolve()
            except (OSError, RuntimeError) as exc:
                raise SnapshotError("UNSAFE_STORE_PATH", "Cannot resolve a protected Docal path") from exc
            if self.root == boundary or boundary in self.root.parents or self.root in boundary.parents:
                raise SnapshotError("UNSAFE_STORE_PATH", "Snapshot storage overlaps a Docal resource")

    @contextmanager
    def _site_directory(self, identity: SiteIdentity, *, create: bool = False) -> Iterator[int]:
        canonical = _canonical_site_path(identity._canonical_path)
        marker = _site_identity(canonical, create=False, sync=create)
        if marker != identity or canonical != identity._canonical_path:
            raise SnapshotError("SITE_IDENTITY_MISMATCH", "Site identity does not match this site")
        self._check_store_location(canonical.parent)
        with _directory(self.root, create=create, private=True) as root_fd:
            with _directory_at(root_fd, identity.site_id, private=True, create=create) as site_fd:
                if create:
                    _sync_directory(root_fd)
                yield site_fd

    @contextmanager
    def _locked_directory(self, identity: SiteIdentity, timeout: float) -> Iterator[int]:
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
            raise SnapshotError("INVALID_ARGUMENT", "Lock timeout must be finite and non-negative")
        with self._site_directory(identity, create=True) as site_fd:
            try:
                fd = os.open(LOCK_FILENAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                             0o600, dir_fd=site_fd)
            except OSError as exc:
                raise SnapshotError("UNSAFE_PATH", "Cannot safely open the snapshot lock") from exc
            try:
                _check_file(fd)
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise SnapshotError("LOCK_TIMEOUT", "Another snapshot operation is in progress")
                        time.sleep(min(0.05, remaining))
                    except OSError as exc:
                        raise SnapshotError("LOCK_FAILED", "Cannot lock snapshot storage") from exc
                yield site_fd
            finally:
                os.close(fd)  # Releases flock, including on error.

    @contextmanager
    def lock(self, identity: SiteIdentity, *, timeout: float = 10.0) -> Iterator[None]:
        with self._locked_directory(identity, timeout):
            yield

    def list_snapshot_ids(self, identity: SiteIdentity) -> list[str]:
        result = []
        try:
            with self._site_directory(identity) as site_fd, os.scandir(site_fd) as entries:
                for entry in entries:
                    if not SNAPSHOT_ID_RE.fullmatch(entry.name):
                        continue
                    if entry.is_symlink():
                        raise SnapshotError("UNSAFE_PATH", "Snapshot store contains a symlink")
                    if entry.is_dir(follow_symlinks=False):
                        with _directory_at(site_fd, entry.name, private=True) as fd:
                            try:
                                os.stat(MANIFEST_FILENAME, dir_fd=fd, follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            result.append(entry.name)
        except SnapshotError as exc:
            if exc.code != "SNAPSHOT_NOT_FOUND":
                raise
        except OSError as exc:
            raise SnapshotError("STORE_UNAVAILABLE", "Cannot list the snapshot store") from exc
        return sorted(result, reverse=True)

    def verify_archive(self, source_site_id: str, snapshot_id: str) -> dict[str, object]:
        """Verify an archive by IDs, independently of a live site; never create a lock."""
        _validate_source_id(source_site_id)
        _validate_snapshot_id(snapshot_id)
        self._check_store_location(None)
        try:
            with _directory(self.root, private=True) as root_fd:
                with _directory_at(root_fd, source_site_id, private=True) as source_fd:
                    with _directory_at(source_fd, snapshot_id, private=True, unsafe="UNSAFE_PATH") as fd:
                        manifest = self._read_archive(fd, source_site_id, snapshot_id, verify_payloads=True)
        except OSError as exc:
            raise SnapshotError("IO_ERROR", "Cannot verify snapshot archive") from exc
        return {"ok": True, "api_version": 1, "archive": _archive_summary(manifest, verified=True)}

    def inventory(self, *, site_roots: tuple[str | os.PathLike[str], ...] = (),
                  verify_payloads: bool = False, max_entries: int = 10000) -> dict[str, object]:
        """Observe a bounded store and explicit site roots, with independent scope and integrity."""
        if type(max_entries) is not int or max_entries < 1 or type(verify_payloads) is not bool:
            raise SnapshotError("INVALID_ARGUMENT", "Inventory limits or verification mode are invalid")
        roots = []
        for value in site_roots:
            path = Path(value).expanduser()
            if not path.is_absolute():
                raise SnapshotError("INVALID_ARGUMENT", "Inventory site roots must be absolute")
            path = _canonical_site_path(path)
            if path not in roots:
                roots.append(path)
            if len(roots) > max_entries:
                raise SnapshotError("SCAN_LIMIT_EXCEEDED", "Too many inventory site roots")
        self._check_store_location(None)
        for root in roots:
            self._check_store_location(root)
        scan = _InventoryScan(max_entries)
        candidates, site_scope = _scan_known_sites(roots, scan)
        result = {
            "ok": True, "api_version": 1,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "scope": {"store": {"scan_complete": True, "errors": []}, "sites": site_scope,
                      "scan_complete": False, "atomic": False},
            "archives": [],
        }
        store_scope = result["scope"]["store"]
        try:
            with _directory(self.root, private=True) as root_fd:
                for source_id in scan.names(root_fd):
                    if source_id.startswith("."):
                        continue
                    if not SITE_ID_RE.fullmatch(source_id):
                        store_scope["scan_complete"] = False
                        store_scope["errors"].append({"code": "INVALID_SOURCE_ID",
                                                      "message": "Store contains an invalid source ID"})
                        continue
                    try:
                        result["archives"].extend(self._inventory_source(
                            root_fd, source_id, scan, store_scope, candidates, site_scope, verify_payloads,
                        ))
                    except (SnapshotError, OSError) as exc:
                        store_scope["scan_complete"] = False
                        store_scope["errors"].append({"source_site_id": source_id, **_inventory_error(exc)})
        except (SnapshotError, OSError) as exc:
            store_scope["scan_complete"] = False
            store_scope["errors"].append(_inventory_error(exc))
        result["scope"]["scan_complete"] = store_scope["scan_complete"] and site_scope["scan_complete"]
        return result

    def _inventory_source(self, root_fd: int, source_id: str, scan: _InventoryScan,
                          store_scope: dict, candidates: dict, site_scope: dict,
                          verify_payloads: bool) -> list[dict]:
        entries = []
        with _directory_at(root_fd, source_id, private=True) as source_fd:
            for snapshot_id in scan.names(source_fd):
                if snapshot_id.startswith("."):
                    continue
                if not SNAPSHOT_ID_RE.fullmatch(snapshot_id):
                    store_scope["scan_complete"] = False
                    store_scope["errors"].append({
                        "source_site_id": source_id, "code": "INVALID_SNAPSHOT_ID",
                        "message": "Source directory contains an invalid snapshot ID",
                    })
                    continue
                entries.append(self._inventory_entry(
                    source_fd, source_id, snapshot_id, candidates,
                    site_scope["scan_complete"], verify_payloads,
                ))
        return entries

    def _inventory_entry(self, source_fd: int, source_id: str, snapshot_id: str,
                         candidates: dict, site_scope_complete: bool,
                         verify_payloads: bool) -> dict[str, object]:
        entry = {"source_site_id": source_id, "snapshot_id": snapshot_id,
                 "association": "undetermined", "integrity": "invalid"}
        try:
            with _directory_at(source_fd, snapshot_id, private=True, unsafe="UNSAFE_PATH") as fd:
                manifest = self._read_manifest(fd, source_id, snapshot_id)
                entry.update(_archive_summary(manifest, verified=False))
                entry["association"] = _archive_association(manifest, candidates, site_scope_complete)
                self._check_payloads(fd, manifest, verify_payloads=verify_payloads)
                entry["integrity"] = "verified" if verify_payloads else "unchecked"
        except (SnapshotError, OSError) as exc:
            entry["integrity"] = "invalid"
            entry["error"] = _inventory_error(exc)
            if entry["error"]["code"] == "UNSUPPORTED_VERSION":
                entry["integrity"] = "unsupported_version"
        return entry

    def writer(
        self,
        identity: SiteIdentity,
        *,
        kind: str = "database",
        snapshot_id: str | None = None,
        lock_timeout: float = 10.0,
    ) -> "SnapshotWriter":
        return SnapshotWriter(self, identity, kind, snapshot_id, lock_timeout)

    def verify_snapshot(self, identity: SiteIdentity, snapshot_id: str) -> dict[str, object]:
        _validate_snapshot_id(snapshot_id)
        with self._site_directory(identity) as site_fd:
            with _directory_at(site_fd, snapshot_id, private=True, unsafe="UNSAFE_PATH") as fd:
                return self._verify_directory(fd, identity, snapshot_id)

    def _verify_directory(self, fd: int, identity: SiteIdentity, snapshot_id: str) -> dict[str, object]:
        try:
            manifest = self._read_manifest(fd, identity.site_id, snapshot_id)
        except SnapshotError as exc:
            if exc.code == "UNSUPPORTED_VERSION":
                raise SnapshotError("MANIFEST_INVALID", "Snapshot manifest has an unsupported schema") from exc
            raise
        if manifest["site"]["path_binding"] != identity.path_binding:
            raise SnapshotError("SITE_IDENTITY_MISMATCH", "Snapshot belongs to a different site")
        self._check_payloads(fd, manifest, verify_payloads=True)
        return manifest

    def _read_archive(self, fd: int, source_site_id: str, snapshot_id: str, *,
                      verify_payloads: bool) -> dict[str, object]:
        manifest = self._read_manifest(fd, source_site_id, snapshot_id)
        self._check_payloads(fd, manifest, verify_payloads=verify_payloads)
        return manifest

    def _read_manifest(self, fd: int, source_site_id: str, snapshot_id: str) -> dict[str, object]:
        try:
            manifest_bytes = _read_regular_file(fd, MANIFEST_FILENAME, max_bytes=MAX_MANIFEST_BYTES)
            checksum_bytes = _read_regular_file(fd, MANIFEST_CHECKSUM_FILENAME, max_bytes=256)
        except FileNotFoundError as exc:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot metadata is missing") from exc
        try:
            expected_manifest_hash = checksum_bytes.decode("ascii", errors="strict").strip()
        except UnicodeDecodeError as exc:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot manifest checksum is malformed") from exc
        actual_manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        if not SHA256_RE.fullmatch(expected_manifest_hash) or not secrets.compare_digest(
            expected_manifest_hash, actual_manifest_hash
        ):
            raise SnapshotError("MANIFEST_CHECKSUM_MISMATCH", "Snapshot manifest checksum does not match")
        try:
            manifest = json.loads(manifest_bytes, object_pairs_hook=_reject_duplicate_json_keys)
            canonical = _canonical_json(manifest)
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot manifest is malformed") from exc
        if canonical != manifest_bytes:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot manifest is not in canonical form")
        self._validate_manifest(manifest, source_site_id, snapshot_id)
        return manifest

    @staticmethod
    def _check_payloads(fd: int, manifest: dict, *, verify_payloads: bool) -> None:
        expected_names = {MANIFEST_FILENAME, MANIFEST_CHECKSUM_FILENAME, *manifest["payloads"]}
        try:
            with os.scandir(fd) as entries:
                actual_names = set()
                for entry in entries:
                    actual_names.add(entry.name)
                    if len(actual_names) > len(expected_names):
                        break
        except OSError as exc:
            raise SnapshotError("UNSAFE_PATH", "Cannot safely inspect snapshot contents") from exc
        if actual_names != expected_names:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot contains missing or unexpected files")

        for name, spec in manifest["payloads"].items():
            digest = hashlib.sha256()
            try:
                payload_fd = os.open(name, _READ_FLAGS, dir_fd=fd)
                with os.fdopen(payload_fd, "rb") as stream:
                    if _check_file(payload_fd).st_size != spec["size_bytes"]:
                        raise SnapshotError("CHECKSUM_MISMATCH", "Snapshot payload size does not match")
                    if not verify_payloads:
                        continue
                    remaining = spec["size_bytes"]
                    while remaining:
                        chunk = stream.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            raise SnapshotError("CHECKSUM_MISMATCH", "Snapshot payload is truncated")
                        digest.update(chunk)
                        remaining -= len(chunk)
                    if stream.read(1):
                        raise SnapshotError("CHECKSUM_MISMATCH", "Snapshot payload grew during verification")
            except OSError as exc:
                raise SnapshotError("UNSAFE_PATH", "Cannot safely read snapshot payload") from exc
            if not secrets.compare_digest(digest.hexdigest(), spec["sha256"]):
                raise SnapshotError("CHECKSUM_MISMATCH", "Snapshot payload checksum does not match")

    @staticmethod
    def _validate_manifest(
        manifest: object,
        source_site_id: str,
        snapshot_id: str,
    ) -> None:
        if isinstance(manifest, dict) and type(manifest.get("format_version")) is int:
            if manifest["format_version"] != FORMAT_VERSION:
                raise SnapshotError("UNSUPPORTED_VERSION", "Snapshot format version is unsupported")
        expected_keys = {
            "format_version", "snapshot_id", "created_at", "kind", "site",
            "consistency", "docal_version", "database", "payloads",
        }
        if not isinstance(manifest, dict) or set(manifest) != expected_keys:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot manifest has an unsupported schema")
        if (type(manifest["format_version"]) is not int
                or manifest["format_version"] != FORMAT_VERSION
                or not isinstance(manifest["snapshot_id"], str)
                or manifest["snapshot_id"] != snapshot_id):
            raise SnapshotError("MANIFEST_INVALID", "Snapshot manifest identity is invalid")
        if not isinstance(manifest["kind"], str) or manifest["kind"] not in PAYLOADS_BY_KIND:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot kind is invalid")
        try:
            created = datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError) as exc:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot creation time is invalid") from exc
        if created.tzinfo is None:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot creation time must be timezone-aware")
        if (not isinstance(manifest["consistency"], str)
                or manifest["consistency"] not in CONSISTENCY_VALUES):
            raise SnapshotError("MANIFEST_INVALID", "Snapshot consistency value is invalid")
        if not _valid_version(manifest["docal_version"]):
            raise SnapshotError("MANIFEST_INVALID", "Docal version metadata is invalid")
        site = manifest["site"]
        if (not isinstance(site, dict) or set(site) != {"site_id", "path_binding"}
                or site["site_id"] != source_site_id
                or not isinstance(site["path_binding"], str)
                or not SHA256_RE.fullmatch(site["path_binding"])):
            raise SnapshotError("SITE_IDENTITY_MISMATCH", "Snapshot belongs to a different site")
        database = manifest["database"]
        if (not isinstance(database, dict) or set(database) != {"engine", "version"}
                or not isinstance(database["engine"], str)
                or database["engine"] not in DATABASE_ENGINES
                or not _valid_version(database["version"])):
            raise SnapshotError("MANIFEST_INVALID", "Database metadata is invalid")
        payloads = manifest["payloads"]
        if not isinstance(payloads, dict) or set(payloads) != PAYLOADS_BY_KIND[manifest["kind"]]:
            raise SnapshotError("MANIFEST_INVALID", "Snapshot payload set does not match its type")
        for name, spec in payloads.items():
            _validate_payload_name(name)
            if (not isinstance(spec, dict) or set(spec) != {"sha256", "size_bytes"}
                    or not isinstance(spec["sha256"], str) or not SHA256_RE.fullmatch(spec["sha256"])
                    or type(spec["size_bytes"]) is not int or spec["size_bytes"] < 0):
                raise SnapshotError("MANIFEST_INVALID", "Snapshot payload metadata is invalid")


class SnapshotWriter:
    """Write payloads privately, then atomically publish a verified directory."""

    def __init__(
        self,
        store: SnapshotStore,
        identity: SiteIdentity,
        kind: str,
        snapshot_id: str | None,
        lock_timeout: float,
    ):
        if not isinstance(kind, str) or kind not in PAYLOADS_BY_KIND:
            raise SnapshotError("INVALID_ARGUMENT", "Snapshot kind is unsupported")
        self.store = store
        self.identity = identity
        self.kind = kind
        self.requested_id = snapshot_id
        if snapshot_id is not None:
            _validate_snapshot_id(snapshot_id)
        self.lock_timeout = lock_timeout
        self.snapshot_id: str | None = None
        self.staging_dir: Path | None = None
        self.final_dir: Path | None = None
        self._stack = ExitStack()
        self._site_fd: int | None = None
        self._stage_fd: int | None = None
        self._published = False
        self._payloads: dict[str, dict[str, object]] = {}

    def __enter__(self) -> "SnapshotWriter":
        if self.snapshot_id is not None:
            raise SnapshotError("INVALID_STATE", "Snapshot writer can only be entered once")
        self.snapshot_id = self.requested_id or generate_snapshot_id()
        _validate_snapshot_id(self.snapshot_id)
        with ExitStack() as setup:
            site_fd = setup.enter_context(self.store._locked_directory(self.identity, self.lock_timeout))
            site_root = self.store.root / self.identity.site_id
            self.final_dir = site_root / self.snapshot_id
            stage = f".staging-{self.snapshot_id}-{secrets.token_hex(8)}"
            try:
                try:
                    os.stat(self.snapshot_id, dir_fd=site_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise SnapshotError("SNAPSHOT_EXISTS", "Snapshot ID already exists")
                os.mkdir(stage, 0o700, dir_fd=site_fd)
            except FileExistsError as exc:
                raise SnapshotError("PATH_COLLISION", "Staging directory already exists") from exc
            except OSError as exc:
                raise SnapshotError("WRITE_FAILED", "Cannot create staging directory") from exc
            self.staging_dir = site_root / stage
            self._stage_fd = setup.enter_context(_directory_at(site_fd, stage, private=True))
            self._site_fd = site_fd
            self._stack = setup.pop_all()
        return self

    def write_payload(self, name: str, source: BinaryIO | bytes) -> None:
        if self._stage_fd is None or self._published:
            raise SnapshotError("INVALID_STATE", "Snapshot writer is not open")
        _validate_payload_name(name)
        if name in self._payloads:
            raise SnapshotError("PATH_COLLISION", "Snapshot payload already exists")
        digest = hashlib.sha256()
        size = 0
        try:
            with _private_output(self._stage_fd, name) as output:
                if isinstance(source, bytes):
                    chunks = (source,)
                else:
                    chunks = iter(lambda: source.read(CHUNK_SIZE), b"")
                for chunk in chunks:
                    if not isinstance(chunk, bytes):
                        raise SnapshotError("INVALID_ARGUMENT", "Snapshot payload stream must return bytes")
                    output.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
        except OSError as exc:
            raise SnapshotError("WRITE_FAILED", "Snapshot payload could not be staged") from exc
        self._payloads[name] = {"sha256": digest.hexdigest(), "size_bytes": size}

    def publish(
        self,
        *,
        consistency: str = "unknown",
        docal_version: str | None = None,
        database_engine: str = "unknown",
        database_version: str | None = None,
        created_at: datetime | None = None,
    ) -> dict[str, object]:
        if self._stage_fd is None or self._site_fd is None or self.staging_dir is None:
            raise SnapshotError("INVALID_STATE", "Snapshot writer is not open")
        if self._published:
            raise SnapshotError("INVALID_STATE", "Snapshot is already published")
        if set(self._payloads) != PAYLOADS_BY_KIND[self.kind]:
            raise SnapshotError("INVALID_MANIFEST", "Snapshot is missing required payloads")
        if (not isinstance(consistency, str) or consistency not in CONSISTENCY_VALUES
                or not isinstance(database_engine, str)
                or database_engine not in DATABASE_ENGINES):
            raise SnapshotError("INVALID_ARGUMENT", "Snapshot metadata value is unsupported")
        if not _valid_version(docal_version):
            raise SnapshotError("INVALID_ARGUMENT", "Docal version metadata is invalid")
        if not _valid_version(database_version):
            raise SnapshotError("INVALID_ARGUMENT", "Database version metadata is invalid")
        instant = datetime.now(timezone.utc) if created_at is None else created_at
        if not isinstance(instant, datetime) or instant.utcoffset() is None:
            raise SnapshotError("INVALID_ARGUMENT", "Snapshot timestamp must include a timezone")
        created_text = instant.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        manifest: dict[str, object] = {
            "format_version": FORMAT_VERSION,
            "snapshot_id": self.snapshot_id,
            "created_at": created_text,
            "kind": self.kind,
            "site": self.identity.to_dict(),
            "consistency": consistency,
            "docal_version": docal_version,
            "database": {"engine": database_engine, "version": database_version},
            "payloads": dict(sorted(self._payloads.items())),
        }
        manifest_bytes = _canonical_json(manifest)
        manifest_digest = hashlib.sha256(manifest_bytes).hexdigest().encode("ascii") + b"\n"
        _write_private_file(self._stage_fd, MANIFEST_FILENAME, manifest_bytes)
        _write_private_file(self._stage_fd, MANIFEST_CHECKSUM_FILENAME, manifest_digest)
        _sync_directory(self._stage_fd)
        self.store._verify_directory(self._stage_fd, self.identity, self.snapshot_id)
        # A site may have moved or been replaced while a producer was streaming.
        with self.store._site_directory(self.identity) as current:
            if not os.path.samestat(os.fstat(current), os.fstat(self._site_fd)):
                raise SnapshotError("UNSAFE_STORE_PATH", "Site storage changed during staging")
        try:
            stage_info = os.stat(self.staging_dir.name, dir_fd=self._site_fd, follow_symlinks=False)
            if not os.path.samestat(stage_info, os.fstat(self._stage_fd)):
                raise SnapshotError("UNSAFE_PATH", "Staging directory changed during publication")
            _rename_new(self._site_fd, self.staging_dir.name, self.snapshot_id)
        except FileExistsError as exc:
            raise SnapshotError("SNAPSHOT_EXISTS", "Snapshot ID already exists") from exc
        except OSError as exc:
            raise SnapshotError("PUBLISH_FAILED", "Snapshot could not be published") from exc
        self._published = True
        _sync_directory(self._site_fd, published=True)
        return manifest

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        try:
            if not self._published and self._stage_fd is not None:
                name = self.staging_dir.name
                info = os.stat(name, dir_fd=self._site_fd, follow_symlinks=False)
                if os.path.samestat(info, os.fstat(self._stage_fd)):
                    for entry in os.listdir(self._stage_fd):
                        os.unlink(entry, dir_fd=self._stage_fd)
                    os.rmdir(name, dir_fd=self._site_fd)
        except OSError:
            # A partial stage remains hidden if cleanup fails.
            pass
        finally:
            self._stage_fd = self._site_fd = None
            self._stack.close()
        return False
