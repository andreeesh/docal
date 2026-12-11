"""Stateful Docker executable for deletion tests; never invokes a real client."""
import json
import os
from pathlib import Path
import sys
import time

P = "com.docker.compose."


def fixture(site, populated=True):
    slug = site.name
    volumes = {key: {"name": slug + "_" + key} for key in ("db-data", "db-socket")}
    mounts = {
        "db": [{"type": "volume", "source": "db-data", "target": "/var/lib/mysql"},
               {"type": "volume", "source": "db-socket", "target": "/var/run/mysqld"}],
        "wordpress": [{"type": "bind", "source": str(site / "wordpress"), "target": "/var/www/html"},
                      {"type": "volume", "source": "db-socket", "target": "/var/run/mysqld"}],
        "wp-init": [{"type": "bind", "source": str(site / "wordpress"), "target": "/var/www/html"},
                    {"type": "volume", "source": "db-socket", "target": "/var/run/mysqld"}],
    }
    config = {"name": slug, "services": {key: {"volumes": value} for key, value in mounts.items()},
              "volumes": volumes, "networks": {"docal-proxy": {"name": "docal-proxy", "external": True}}}
    containers = {}
    for index, (service, suffix) in enumerate((("db", "db"), ("wordpress", "wp")), 1):
        name = "docal-" + slug + "-" + suffix
        config["services"][service]["container_name"] = name
        key = str(index) * 64
        containers[key] = {"Id": key, "Name": "/" + name, "Config": {"Labels": {
            P + "project": slug, P + "service": service, P + "config-hash": "a" * 64,
            P + "project.working_dir": str(site), P + "project.config_files": str(site / "docker-compose.yml")}},
            "Mounts": [{"Type": m["type"], "Destination": m["target"],
                        ("Name" if m["type"] == "volume" else "Source"):
                            volumes[m["source"]]["name"] if m["type"] == "volume" else m["source"]}
                       for m in mounts[service]]}
    state = {"engine": "synthetic-engine", "config": config,
             "containers": containers if populated else {}, "volumes": {}, "survivors": [], "down_status": 0}
    if populated:
        state["volumes"] = {spec["name"]: {"Name": spec["name"], "Driver": "local", "Scope": "local",
            "Options": None, "CreatedAt": "2026-01-01T00:00:00Z", "Mountpoint": "/synthetic/" + key,
            "Labels": {P + "project": slug, P + "volume": key}} for key, spec in volumes.items()}
    return state


def main():
    path = Path(os.environ["MOCK_DELETE_STATE"])
    state = json.loads(path.read_text())
    args = sys.argv[1:]
    command = " ".join(args)
    with open(os.environ["MOCK_LOG"], "a") as log:
        log.write(command + "\n")
    if state.get("query_fail") and state["query_fail"] in command:
        return 29
    if args == ["info"]:
        return 0
    if args[:2] == ["info", "--format"]:
        print(json.dumps(state["engine"]))
        return 0
    if args and args[0] == "compose":
        if args[-3:] == ["config", "--format", "json"]:
            print(json.dumps(state["config"]))
            return 0
        if args[-2:] == ["down", "-v"]:
            if os.environ.get("MOCK_BLOCK") == "compose down -v":
                Path(os.environ["MOCK_READY"]).touch()
                while not Path(os.environ["MOCK_RELEASE"]).exists():
                    time.sleep(0.02)
            if state.get("post_query_fail"):
                state["query_fail"] = state["post_query_fail"]
            for key in ("containers", "volumes"):
                state[key] = {k: v for k, v in state[key].items()
                              if k in state["survivors"] or
                              (v.get("Config", {}).get("Labels", {}) if key == "containers"
                               else v.get("Labels", {})).get(P + "project") != state["config"]["name"]}
            state["down_calls"] = state.get("down_calls", 0) + 1
            path.write_text(json.dumps(state))
            if state["survivors"]:
                print("Resource is still in use", file=sys.stderr)
            return int(os.environ.get("MOCK_DOWN_STATUS", state["down_status"]))
        if args[1:] in (["stop"], ["ps", "--status", "running", "--services"]):
            return 0
    if args[:2] in (["container", "ls"], ["volume", "ls"]):
        resources = state[args[0] + "s"]
        project = args[args.index("--filter") + 1].split("=", 2)[2] if "--filter" in args else None
        for key, value in resources.items():
            labels = value["Config"]["Labels"] if args[0] == "container" else value.get("Labels")
            if project and (labels or {}).get(P + "project") != project:
                continue
            print(json.dumps({"ID": key, "Names": value["Name"].lstrip("/")} if args[0] == "container"
                             else {"Name": key}))
        return 0
    if args[:2] in (["container", "inspect"], ["volume", "inspect"]):
        resource = state[args[0] + "s"].get(args[2])
        if resource is None:
            return 1
        if args[0] == "container" and state.get("shuffle_mounts"):
            counts = state.setdefault("inspect_counts", {})
            counts[args[2]] = counts.get(args[2], 0) + 1
            path.write_text(json.dumps(state))
            if counts[args[2]] % 2:
                resource = dict(resource, Mounts=list(reversed(resource["Mounts"])))
        print(json.dumps([resource]))
        return 0
    return 91  # Unknown operations fail; no fallthrough to real Docker.


if __name__ == "__main__":
    sys.exit(main())
