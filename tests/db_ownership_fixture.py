"""Synthetic Docker protocol fixtures. No fallback to a Docker binary."""
import json
import os
from pathlib import Path
import sys
import time

P = "com.docker.compose."
SECRET = "sensitive-synthetic-value-do-not-serialize"


def fixture(site):
    slug = site.name
    hashes = {key: str(index) * 64 for index, key in enumerate(("db", "wordpress", "wp-init"), 1)}
    mount = lambda source, target: {"type": "volume", "source": source, "target": target}
    services = {
        "db": {"image": "mysql:8.4", "container_name": "docal-" + slug + "-db",
               "environment": {"MYSQL_ROOT_PASSWORD": SECRET},
               "volumes": [mount("db-data", "/var/lib/mysql"), mount("db-socket", "/var/run/mysqld")]},
        "wordpress": {"image": "docal/wordpress-" + slug + ":latest", "container_name": "docal-" + slug + "-wp",
                      "volumes": [{"type": "bind", "source": str(site / "wordpress"), "target": "/var/www/html"},
                                  mount("db-socket", "/var/run/mysqld")]},
        "wp-init": {"image": "wordpress:cli", "profiles": ["init"],
                    "volumes": [{"type": "bind", "source": str(site / "wordpress"), "target": "/var/www/html"},
                                mount("db-socket", "/var/run/mysqld")]}}
    config = {"name": slug, "services": services,
              "volumes": {name: {"name": slug + "_" + name} for name in ("db-data", "db-socket")},
              "networks": {"docal-proxy": {"external": True, "name": "docal-proxy"}}}
    volumes = {slug + "_" + name: {"Name": slug + "_" + name, "Driver": "local", "Scope": "local",
               "CreatedAt": "2026-01-01T00:00:00Z", "Mountpoint": "/synthetic/docker/volumes/" + slug + "_" + name + "/_data",
               "Options": None, "Labels": {P + "project": slug, P + "volume": name}}
               for name in ("db-data", "db-socket")}
    containers = {}
    for index, service in enumerate(("db", "wordpress"), 1):
        spec, key = services[service], str(index) * 64
        mounts = []
        for m in spec["volumes"]:
            actual = {"Type": m["type"], "Source": m["source"], "Destination": m["target"], "RW": True}
            if m["type"] == "volume":
                name = config["volumes"][m["source"]]["name"]
                actual.update(Name=name, Driver="local", Source=volumes[name]["Mountpoint"])
            mounts.append(actual)
        containers[key] = {"Id": key, "Name": "/" + spec["container_name"], "Image": "sha256:" + "a" * 64,
            "ConfigImage": spec["image"], "Labels": {P + "project": slug, P + "service": service,
                P + "project.working_dir": str(site), P + "project.config_files": str(site / "docker-compose.yml"),
                P + "config-hash": hashes[service]}, "Mounts": mounts,
            "RestartCount": 0, "State": {"Status": "running", "Running": True, "Paused": False,
                "Restarting": False, "Dead": False, "Pid": 100 + index,
                "StartedAt": "2026-01-01T00:00:00Z", "FinishedAt": "0001-01-01T00:00:00Z"}, "Health": "healthy"}
    return {"engine": {"ID": "synthetic-engine", "Root": "/synthetic/docker", "OS": "linux"},
            "config": config, "hashes": hashes, "containers": containers, "volumes": volumes}


def main():
    args = sys.argv[1:]
    assert args[:2] == ["--host", "unix:///synthetic-docal.sock"]
    args = args[2:]
    state_file = Path(os.environ["OWNERSHIP_STATE"])
    state = json.loads(state_file.read_text())
    fd = int(os.environ["DOCAL_OPERATION_FD"])
    os.fstat(fd)
    with open(os.environ["OWNERSHIP_LOG"], "a") as log:
        log.write(json.dumps(args) + "\n")
    command = " ".join(args)
    if state.get("block") and state["block"] in command:
        Path(os.environ["OWNERSHIP_READY"]).touch()
        while not Path(os.environ["OWNERSHIP_RELEASE"]).exists():
            time.sleep(0.01)
    if state.get("fail") and state["fail"] in command:
        print(SECRET, file=sys.stderr)
        return 29
    if state.get("malformed") and state["malformed"] in command:
        print(SECRET)
        return 0
    if state.get("oversized") and state["oversized"] in command:
        print("x" * (5 * 1024 * 1024))
        return 0
    if args[0] == "info":
        print(json.dumps(state["engine"]))
        return 0
    if args[0] == "compose" and "config" in args:
        if args[-2:] == ["--hash", "*"]:
            for service, value in state["hashes"].items():
                print(service, value)
        elif args[-2:] == ["--format", "json"]:
            state["config_calls"] = state.get("config_calls", 0) + 1
            if state.get("change_config") and state["config_calls"] == 2:
                state["config"]["services"]["db"]["environment"]["MYSQL_ROOT_PASSWORD"] = "changed-private-value"
            state_file.write_text(json.dumps(state))
            print(json.dumps(state["config"]))
        else:
            return 91
        return 0
    if args[:2] == ["container", "ls"]:
        state["scans"] = state.get("scans", 0) + 1
        if state["scans"] == 2 and state.get("change_volume"):
            next(iter(state["volumes"].values()))["CreatedAt"] = "2026-02-01T00:00:00Z"
        if state["scans"] == 2 and state.get("change_identity"):
            identity = Path(os.environ["OWNERSHIP_SITE"]) / ".docal-snapshot-identity.json"
            identity.write_text("corrupted by external fixture writer")
        if state["scans"] == 2 and state.get("change_container"):
            container = state["containers"].pop("1" * 64)
            container["Id"] = "9" * 64
            state["containers"][container["Id"]] = container
        if state["scans"] == 2 and state.get("late_holder"):
            state["containers"]["f" * 64] = state["late_holder"]
        state_file.write_text(json.dumps(state))
        for key in state["containers"]:
            print(json.dumps(key))
        return 0
    if args[:2] == ["container", "inspect"]:
        for key in args[4:]:
            obj = state["containers"][key]
            if state.get("mount_order") and state.get("scans") == 2:
                obj = dict(obj, Mounts=list(reversed(obj["Mounts"])))
            print(json.dumps(obj))
        return 0
    if args[:2] == ["volume", "ls"]:
        project = state["config"]["name"]
        for name, obj in state["volumes"].items():
            if "--filter" not in args or (obj.get("Labels") or {}).get(P + "project") == project:
                print(json.dumps(name))
        return 0
    if args[:2] == ["volume", "inspect"]:
        print(json.dumps(state["volumes"][args[4]]))
        return 0
    return 91


if __name__ == "__main__":
    sys.exit(main())
