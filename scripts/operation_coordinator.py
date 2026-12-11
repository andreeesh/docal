#!/usr/bin/env python3
"""Cooperative, process-scoped exclusion for one canonical Docal sites root.

Linux local filesystems only. Lock files are permanent: never unlink a lock,
including after a timeout or crash. This is not a site identity/ownership proof.
"""

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys
import time


FD_ENV = "DOCAL_OPERATION_FD"
_CURRENT = ContextVar("docal_operation", default=None)
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class OperationError(RuntimeError):
    def __init__(self, code, message, exit_code=73):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code

    def as_dict(self):
        return {"code": self.code, "message": str(self)}


def _unsafe(message):
    raise OperationError("OPERATION_UNSAFE_PATH", message)


def _parts(path):
    path = Path(path).expanduser()
    if ".." in path.parts or "\x00" in str(path):
        _unsafe("Parent traversal and NUL bytes are not allowed in coordination paths")
    # POSIX permits implementation-defined meaning for exactly two leading '/'.
    # Linux treats them as one; give //tmp/sites and /tmp/sites the same scope.
    return Path("/" + str(path.absolute()).lstrip("/"))


def _check_directory(fd, private=False):
    obj = os.fstat(fd)
    mode = stat.S_IMODE(obj.st_mode)
    if not stat.S_ISDIR(obj.st_mode):
        _unsafe("Coordination path is not a directory")
    if private:
        if obj.st_uid != os.getuid() or mode != 0o700:
            _unsafe("Lock directory must be owned by this user with mode 0700")
    elif obj.st_uid not in (0, os.getuid()) or (
        mode & 0o022 and not (obj.st_uid == 0 and mode & stat.S_ISVTX)
    ):
        _unsafe("Coordination path has an unsafe owner or permissions")


def canonical_scope(path):
    """Validate every existing component; do not create a missing sites root."""
    path = _parts(path)
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                break
            os.close(fd)
            fd = child
            _check_directory(fd)
        return str(path)
    except OSError as error:
        raise OperationError("OPERATION_UNSAFE_PATH", "Cannot safely open sites path") from error
    finally:
        os.close(fd)


def lock_directory():
    # Independent of HOME, XDG_RUNTIME_DIR, TMPDIR and the checkout. Different
    # launchers for the same UID/root must not silently get different locks.
    return Path("/tmp") / ("docal-operations-" + str(os.getuid()))


@contextmanager
def _lock_directory(scope):
    root = lock_directory()
    for removable in (Path(scope), _parts(os.environ.get("DOCAL_HOME", "~/.docal"))):
        if root == removable or root in removable.parents or removable in root.parents:
            _unsafe("Lock directory overlaps sites or Docal installation state")
    parent = os.open(str(root.parent), _DIRECTORY_FLAGS)
    fd = None
    try:
        _check_directory(parent)
        try:
            os.mkdir(root.name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        fd = os.open(root.name, _DIRECTORY_FLAGS, dir_fd=parent)
        _check_directory(fd, private=True)
        yield fd
        current = os.stat(root.name, dir_fd=parent, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != _inode(fd):
            _unsafe("Lock directory changed during the operation")
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def _inode(fd):
    obj = os.fstat(fd)
    return obj.st_dev, obj.st_ino


def _check_live_directory(fd):
    _check_directory(fd, private=True)
    current = os.stat(lock_directory(), follow_symlinks=False)
    if (current.st_dev, current.st_ino) != _inode(fd):
        _unsafe("Lock directory changed while acquiring the operation")


def _check_file(fd, parent, name):
    obj = os.fstat(fd)
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (not stat.S_ISREG(obj.st_mode) or obj.st_uid != os.getuid()
            or stat.S_IMODE(obj.st_mode) != 0o600 or obj.st_nlink != 1
            or obj.st_size > 65536
            or (current.st_dev, current.st_ino) != _inode(fd)):
        raise OperationError("OPERATION_LOCK_INVALID", "Unsafe or replaced operation lock")


def _timeout(value):
    try:
        value = float(value)
    except (TypeError, ValueError) as error:
        raise OperationError("OPERATION_INVALID_ARGUMENT", "Invalid lock timeout", 64) from error
    if not math.isfinite(value) or not 0 <= value <= 300:
        raise OperationError("OPERATION_INVALID_ARGUMENT", "Lock timeout must be between 0 and 300 seconds", 64)
    return value


@contextmanager
def operation(sites_dir, *, timeout=None):
    """Hold exclusion, or join a verified inherited open file description.

    One scope at a time; nested different scopes fail instead of waiting. Use
    child_options() for Python subprocesses. Context state is thread-local;
    independent Desktop requests must not inherit another request's context/FD.
    """
    fd = None
    token = None
    try:
        scope = canonical_scope(sites_dir)
        timeout = _timeout(os.environ.get("DOCAL_OPERATION_TIMEOUT", "30") if timeout is None else timeout)
        name = hashlib.sha256(scope.encode()).hexdigest() + ".lock"
        expected = (json.dumps({"version": 1, "scope": scope}, sort_keys=True) + "\n").encode()
        with _lock_directory(scope) as parent:
            current = _CURRENT.get()
            inherited = current[0] if current else os.environ.get(FD_ENV)
            if current and current[1] != scope:
                raise OperationError("OPERATION_SCOPE_MISMATCH", "Nested operation changed sites root")
            created = False
            if inherited is not None:
                try:
                    fd = os.dup(int(inherited))
                except (OSError, ValueError, OverflowError) as error:
                    raise OperationError("OPERATION_LOCK_INVALID", "Invalid inherited operation descriptor") from error
                # Check the same inode, not just an environment boolean/token.
                _check_file(fd, parent, name)
            else:
                flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
                try:
                    fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
                    created = True
                except FileExistsError:
                    fd = os.open(name, flags, dir_fd=parent)
                _check_file(fd, parent, name)
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise OperationError("OPERATION_BUSY", "Another Docal operation holds this sites root; retry after it finishes", 75)
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            _check_file(fd, parent, name)
            _check_live_directory(parent)
            if created:
                if os.write(fd, expected) != len(expected):
                    raise OSError("Short lock metadata write")
                os.fsync(fd)
                os.fsync(parent)
            if os.pread(fd, 65537, 0) != expected:
                raise OperationError("OPERATION_SCOPE_MISMATCH", "Lock metadata does not match this sites root")
            canonical_scope(scope)  # Revalidate after waiting, before the body.
            token = _CURRENT.set((fd, scope))
            yield fd
            _check_file(fd, parent, name)
            _check_live_directory(parent)
    except OperationError:
        raise
    except OSError as error:
        if token is not None:
            # Filesystem errors from the operation body belong to its caller.
            raise
        raise OperationError("OPERATION_IO", "Cannot safely acquire or validate operation lock", 74) from error
    finally:
        if token is not None:
            _CURRENT.reset(token)
        if fd is not None:
            # Never LOCK_UN: inherited/duplicated descriptors share the lock.
            os.close(fd)


def child_options(env=None):
    """Explicitly propagate the held descriptor through subprocess close_fds."""
    current = _CURRENT.get()
    inherited = current[0] if current else os.environ.get(FD_ENV)
    child_env = dict(os.environ if env is None else env)
    if inherited is None:
        child_env.pop(FD_ENV, None)
        return {"env": child_env, "pass_fds": ()}
    fd = int(inherited)
    child_env[FD_ENV] = str(fd)
    return {"env": child_env, "pass_fds": (fd,)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sites-dir", required=True)
    parser.add_argument("--check-inherited", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        if args.check_inherited and FD_ENV not in os.environ:
            raise OperationError("OPERATION_LOCK_INVALID", "Missing inherited operation descriptor")
        with operation(args.sites_dir) as fd:
            if args.check_inherited:
                return 0
            command = args.command
            if command[:1] == ["--"]:
                command = command[1:]
            if not command:
                raise OperationError("OPERATION_INVALID_ARGUMENT", "A command is required", 64)
            os.set_inheritable(fd, True)
            try:
                os.execvpe(command[0], command, child_options()["env"])
            except OSError as error:
                raise OperationError("OPERATION_IO", "Cannot execute coordinated command", 74) from error
    except OperationError as error:
        print(json.dumps({"error": error.as_dict()}), file=sys.stderr)
        return error.exit_code


if __name__ == "__main__":
    sys.exit(main())
