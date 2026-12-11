"""Bounded local Docker metadata queries; no lifecycle or execution operations."""
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import time

from operation_coordinator import child_options


MAX_OUTPUT = 4 * 1024 * 1024
MAX_CONTAINERS = 512
ENGINE_FORMAT = '{"ID":{{json .ID}},"Root":{{json .DockerRootDir}},"OS":{{json .OSType}}}'
CONTAINER_FORMAT = (
    '{"Id":{{json .Id}},"Name":{{json .Name}},"Image":{{json .Image}},'
    '"ConfigImage":{{json .Config.Image}},"Labels":{{json .Config.Labels}},'
    '"Mounts":{{json .Mounts}},"RestartCount":{{json .RestartCount}},'
    '"State":{"Status":{{json .State.Status}},"Running":{{json .State.Running}},'
    '"Paused":{{json .State.Paused}},"Restarting":{{json .State.Restarting}},'
    '"Dead":{{json .State.Dead}},"Pid":{{json .State.Pid}},'
    '"StartedAt":{{json .State.StartedAt}},"FinishedAt":{{json .State.FinishedAt}}},'
    # Unrelated/created containers may have no Health key at all. Docker's
    # templates error on a missing dotted map key; index permits an absent key.
    '"Health":{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}}}'
)
VOLUME_FORMAT = (
    '{"Name":{{json .Name}},"Driver":{{json .Driver}},"Scope":{{json .Scope}},'
    '"CreatedAt":{{json .CreatedAt}},"Mountpoint":{{json .Mountpoint}},'
    '"Options":{{json .Options}},"Labels":{{json .Labels}}}'
)


class QueryError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def decode(data):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate key")
            obj[key] = value
        return obj
    try:
        return json.loads(data, object_pairs_hook=unique,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")))
    except (ValueError, UnicodeError, RecursionError) as error:
        raise QueryError("DB_METADATA_INCOMPLETE") from error


class DockerReader:
    """Fixed Unix endpoint and explicit Compose selectors, with a total deadline.

    Docker CLI/plugins and the local daemon are trusted executables. Queries do
    not return Env, commands, health logs, SQL, or container filesystem contents.
    """
    def __init__(self, site, endpoint, timeout=30):
        if (not isinstance(endpoint, str) or not endpoint.startswith("unix:///")
                or "\x00" in endpoint or ".." in Path(endpoint[7:]).parts
                or type(timeout) not in (int, float) or not 0 < timeout <= 120):
            raise QueryError("DB_QUERY_ARGUMENT_INVALID")
        self.site = site
        self.prefix = ["docker", "--host", endpoint]
        self.compose = ["compose", "--project-directory", str(site),
                        "--file", str(site / "docker-compose.yml"),
                        "--env-file", str(site / ".env"),
                        "--project-name", site.name, "--profile", "*"]
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("COMPOSE_", "DOCKER_")) or k == "DOCKER_CONFIG"}
        self.deadline = time.monotonic() + timeout

    def _run(self, args):
        # Defense in depth: even callers of this private method cannot request
        # up/down, exec, build, pull, an output file, or a different Compose file.
        safe = (args == ["info", "--format", ENGINE_FORMAT]
                or args in [self.compose + ["config", "--format", "json"],
                            self.compose + ["config", "--hash", "*"]]
                or args == ["container", "ls", "--all", "--no-trunc", "--format", "{{json .ID}}"]
                or args == ["volume", "ls", "--format", "{{json .Name}}"]
                or args == ["volume", "ls", "--format", "{{json .Name}}", "--filter",
                            "label=com.docker.compose.project=" + self.site.name]
                or (args[:4] == ["container", "inspect", "--format", CONTAINER_FORMAT]
                    and 0 < len(args[4:]) <= 64
                    and all(re.fullmatch(r"[a-f0-9]{64}", ref) for ref in args[4:]))
                or (args[:4] == ["volume", "inspect", "--format", VOLUME_FORMAT]
                    and args[4:] in [[self.site.name + "_db-data"], [self.site.name + "_db-socket"]]))
        if not safe:
            raise QueryError("DB_QUERY_FORBIDDEN")
        if time.monotonic() >= self.deadline:
            raise QueryError("DB_QUERY_TIMEOUT")
        process, finished = None, False
        try:
            process = subprocess.Popen(self.prefix + args, cwd=self.site, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True, **child_options(self.env))
            output, size = bytearray(), 0
            with selectors.DefaultSelector() as poll:
                for pipe in (process.stdout, process.stderr):
                    os.set_blocking(pipe.fileno(), False)
                    poll.register(pipe, selectors.EVENT_READ)
                while poll.get_map():
                    remaining = self.deadline - time.monotonic()
                    if remaining <= 0:
                        raise QueryError("DB_QUERY_TIMEOUT")
                    for key, _ in poll.select(min(remaining, 0.1)):
                        block = os.read(key.fileobj.fileno(), 65536)
                        if not block:
                            poll.unregister(key.fileobj)
                            continue
                        size += len(block)
                        if size > MAX_OUTPUT:
                            raise QueryError("DB_QUERY_LIMIT")
                        if key.fileobj is process.stdout:
                            output.extend(block)
                code = process.wait(timeout=max(0.001, self.deadline - time.monotonic()))
                finished = True
            if code:
                raise QueryError("DB_QUERY_FAILED")
            return output.decode("utf-8")
        except subprocess.TimeoutExpired as error:
            raise QueryError("DB_QUERY_TIMEOUT") from error
        except (OSError, UnicodeError) as error:
            raise QueryError("DB_QUERY_FAILED") from error
        finally:
            if process is not None:
                # Only the private query-client process group, never a Docker
                # container/daemon. A plugin inheriting pipes cannot hold us forever.
                if not finished:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                process.wait()
                process.stdout.close()
                process.stderr.close()

    def engine(self):
        return decode(self._run(["info", "--format", ENGINE_FORMAT]))

    def configuration(self):
        config = decode(self._run(self.compose + ["config", "--format", "json"]))
        hashes = {}
        for line in self._run(self.compose + ["config", "--hash", "*"]).splitlines():
            parts = line.split()
            if len(parts) != 2 or parts[0] in hashes or not re.fullmatch(r"[a-f0-9]{64}", parts[1]):
                raise QueryError("DB_METADATA_INCOMPLETE")
            hashes[parts[0]] = parts[1]
        return config, hashes

    def inventory(self):
        ids = [decode(line) for line in self._run(
            ["container", "ls", "--all", "--no-trunc", "--format", "{{json .ID}}"] ).splitlines()]
        if (len(ids) > MAX_CONTAINERS or any(not isinstance(key, str)
                or not re.fullmatch(r"[a-f0-9]{64}", key) for key in ids) or len(set(ids)) != len(ids)):
            raise QueryError("DB_INVENTORY_INCOMPLETE")
        containers = {}
        for offset in range(0, len(ids), 64):
            batch = ids[offset:offset + 64]
            rows = [decode(line) for line in self._run(
                ["container", "inspect", "--format", CONTAINER_FORMAT, *batch]).splitlines()]
            if (len(rows) != len(batch) or any(not isinstance(row, dict) for row in rows)
                    or {row.get("Id") for row in rows} != set(batch)):
                raise QueryError("DB_METADATA_INCOMPLETE")
            containers.update({row["Id"]: row for row in rows})
        names = self.volume_names()
        project = self.volume_names(project=True)
        if not project <= names:
            raise QueryError("DB_INVENTORY_INCOMPLETE")
        volumes = {}
        for logical in ("db-data", "db-socket"):
            name = self.site.name + "_" + logical
            if name in names:
                volumes[logical] = decode(self._run(["volume", "inspect", "--format", VOLUME_FORMAT, name]))
        return containers, volumes, project

    def volume_names(self, project=False):
        args = ["volume", "ls", "--format", "{{json .Name}}"]
        if project:
            args += ["--filter", "label=com.docker.compose.project=" + self.site.name]
        rows = [decode(line) for line in self._run(args).splitlines()]
        if (len(rows) > 4096 or any(not isinstance(name, str)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name) for name in rows)
                or len(set(rows)) != len(rows)):
            raise QueryError("DB_INVENTORY_INCOMPLETE")
        return set(rows)
