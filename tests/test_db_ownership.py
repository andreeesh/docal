import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from db_ownership_fixture import fixture, P, SECRET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import db_ownership as ownership
from docker_readonly import DockerReader, QueryError
from operation_coordinator import operation
from snapshot_store import load_or_create_site_identity


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="docal-db-ownership-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.site = self.root / "sites/example"
        self.site.mkdir(parents=True)
        (self.site / "wordpress").mkdir()
        (self.site / ".env").write_text("SITE_SLUG=example\nSITE_DOMAIN=localhost\n")
        self.identity = load_or_create_site_identity(self.site)
        self.state = fixture(self.site)
        (self.site / "docker-compose.yml").write_text(json.dumps(self.state["config"]))
        self.state_file, self.log = self.root / "state.json", self.root / "queries.jsonl"
        self.ready, self.release = self.root / "ready", self.root / "release"
        self.bin, self.home = self.root / "bin", self.root / "home"
        self.bin.mkdir()
        self.home.mkdir()
        script = self.bin / "docker"
        script.write_text('#!/bin/sh\nexec python3 "' + str(ROOT / "tests/db_ownership_fixture.py") + '" "$@"\n')
        script.chmod(0o700)
        self.env = dict(os.environ, HOME=str(self.home), DOCAL_HOME=str(self.home / ".docal"),
            DOCAL_SITES_DIR=str(self.site.parent), SITES_DIR=str(self.site.parent),
            OWNERSHIP_STATE=str(self.state_file), OWNERSHIP_LOG=str(self.log), OWNERSHIP_SITE=str(self.site),
            OWNERSHIP_READY=str(self.ready), OWNERSHIP_RELEASE=str(self.release),
            PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ROOT / "scripts"),
            PATH=str(self.bin) + ":" + os.environ["PATH"], DOCAL_OPERATION_TIMEOUT="0.1")
        self.env.pop("DOCAL_OPERATION_FD", None)
        self.expected = dict(expected_site_id=self.identity.site_id, expected_engine_id="synthetic-engine",
                             docker_host="unix:///synthetic-docal.sock")

    def validate(self, **kwargs):
        self.state_file.write_text(json.dumps(self.state))
        with patch.dict(os.environ, self.env, clear=True):
            return ownership.validate_database_source(self.site.parent, "example", **(self.expected | kwargs))

    def assert_result(self, status, code=None, **kwargs):
        result = self.validate(**kwargs)
        self.assertEqual(result.status, status, result.to_dict())
        if code:
            self.assertEqual(result.code, code, result.to_dict())
        data = json.dumps(result.to_dict())
        self.assertNotIn(SECRET, data)
        self.assertNotIn(str(self.site), data)
        self.assertNotIn("MYSQL_ROOT_PASSWORD", data)
        return result

    def holder(self, logical="db-data", bind=False):
        volume = self.state["volumes"]["example_" + logical]
        mount = {"Type": "volume", "Name": volume["Name"], "Driver": "local",
                 "Source": volume["Mountpoint"], "Destination": "/held", "RW": False}
        if bind:
            mount = dict(Type="bind", Source=str(Path(volume["Mountpoint"]).parent), Destination="/held", RW=False)
        return {"Id": "f" * 64, "Name": "/foreign", "Labels": None, "Mounts": [mount]}

    def test_valid_current_source_and_private_output(self):
        result = self.assert_result("VALID", "DB_OWNERSHIP_VALID")
        self.assertEqual(result.readiness, "READY")
        self.assertEqual(result.source["container_id"], "1" * 64)
        second = self.validate(previous_binding=result.source["binding"])
        self.assertEqual(second.status, "VALID")

    def test_expectations_are_required_without_docker(self):
        self.assert_result("AMBIGUOUS", "DB_EXPECTATION_REQUIRED", expected_site_id=None)
        self.assertFalse(self.log.exists())

    def test_missing_marker_is_not_created(self):
        marker = self.site / ".docal-snapshot-identity.json"
        marker.unlink()
        self.assert_result("AMBIGUOUS", "DB_IDENTITY_MISSING")
        self.assertFalse(marker.exists())
        self.assertFalse(self.log.exists())

    def test_corrupt_marker_is_invalid(self):
        (self.site / ".docal-snapshot-identity.json").write_text("not json")
        self.assert_result("INVALID", "DB_IDENTITY_INVALID")
        self.assertFalse(self.log.exists())

    def test_expected_identity_mismatch(self):
        self.assert_result("INVALID", "DB_IDENTITY_MISMATCH", expected_site_id="a" * 32)

    def test_copied_marker_does_not_establish_membership(self):
        other = self.root / "other/example"
        other.mkdir(parents=True)
        identity = load_or_create_site_identity(other)
        (self.site / ".docal-snapshot-identity.json").write_bytes((other / ".docal-snapshot-identity.json").read_bytes())
        self.assert_result("INVALID", "DB_SITE_IDENTITY_MISMATCH", expected_site_id=identity.site_id)

    def test_no_resources(self):
        self.state["containers"], self.state["volumes"] = {}, {}
        self.assert_result("AMBIGUOUS", "DB_RESOURCES_MISSING")

    def test_stopped_is_owned_but_not_ready(self):
        self.state["containers"]["1" * 64]["State"].update(Status="exited", Running=False, Pid=0)
        result = self.assert_result("VALID")
        self.assertEqual((result.readiness, result.readiness_code), ("NOT_READY", "DB_NOT_RUNNING"))

    def test_unhealthy_is_owned_but_not_ready(self):
        self.state["containers"]["1" * 64]["Health"] = "unhealthy"
        result = self.assert_result("VALID")
        self.assertEqual((result.readiness, result.readiness_code), ("NOT_READY", "DB_NOT_HEALTHY"))

    def test_missing_volume(self):
        del self.state["volumes"]["example_db-data"]
        self.assert_result("AMBIGUOUS", "DB_RESOURCES_MISSING")

    def test_replaced_volume_against_previous_binding(self):
        first = self.assert_result("VALID")
        self.state["volumes"]["example_db-data"]["CreatedAt"] = "2026-02-01T00:00:00Z"
        self.assert_result("INVALID", "DB_SOURCE_REPLACED", previous_binding=first.source["binding"])

    def test_wrong_mysql_mount(self):
        self.state["containers"]["1" * 64]["Mounts"][0]["Destination"] = "/not-mysql"
        self.assert_result("INVALID", "DB_MOUNT_MISMATCH")

    def test_wrong_volume_mountpoint(self):
        self.state["volumes"]["example_db-data"]["Mountpoint"] = "/elsewhere"
        self.assert_result("INVALID", "DB_VOLUME_MISMATCH")

    def test_volume_driver_or_labels_inconsistent(self):
        for field, value in (("Driver", "nfs"), ("Labels", {P + "project": "foreign"})):
            with self.subTest(field=field):
                saved = copy.deepcopy(self.state)
                self.state["volumes"]["example_db-data"][field] = value
                self.assert_result("INVALID", "DB_VOLUME_MISMATCH")
                self.state = saved

    def test_container_labels_inconsistent(self):
        self.state["containers"]["1" * 64]["Labels"][P + "service"] = "wp-init"
        self.assert_result("AMBIGUOUS", "DB_CONFIG_HASH_MISMATCH")

    def test_slug_collision_across_roots(self):
        self.state["containers"]["1" * 64]["Labels"][P + "project.working_dir"] = "/other-user/sites/example"
        self.assert_result("AMBIGUOUS", "DB_RESOURCE_COLLISION")

    def test_foreign_container_using_either_volume_including_stopped(self):
        for logical in ("db-data", "db-socket"):
            with self.subTest(logical=logical):
                self.state["containers"]["f" * 64] = self.holder(logical)
                self.assert_result("AMBIGUOUS", "DB_VOLUME_SHARED")

    def test_foreign_bind_access_to_volume_parent(self):
        self.state["containers"]["f" * 64] = self.holder(bind=True)
        self.assert_result("AMBIGUOUS", "DB_VOLUME_SHARED")

    def test_foreign_container_with_no_overlap_is_allowed(self):
        self.state["containers"]["f" * 64] = {"Id": "f" * 64, "Name": "/other", "Labels": {}, "Mounts": []}
        self.assert_result("VALID")

    def test_wrong_engine(self):
        self.assert_result("INVALID", "DB_ENGINE_MISMATCH", expected_engine_id="other-engine")

    def test_container_image_mismatch(self):
        self.state["containers"]["1" * 64]["ConfigImage"] = "mysql:5.7"
        self.assert_result("INVALID", "DB_IMAGE_MISMATCH")

    def test_missing_health_state_field(self):
        del self.state["containers"]["1" * 64]["State"]["Running"]
        self.assert_result("AMBIGUOUS", "DB_METADATA_INCOMPLETE")

    def test_unsupported_compose_dependencies_block_before_docker(self):
        for value in ('include: https://example.invalid/compose.yml\n',
                      '"include": https://example.invalid/compose.yml\n',
                      'services: &anchor\n  db: *anchor\n',
                      '{"include":"https://example.invalid/compose.yml"}',
                      'services:\n  db:\n    env_file: /private/secrets\n'):
            with self.subTest(value=value):
                (self.site / "docker-compose.yml").write_text(value)
                self.assert_result("AMBIGUOUS", "DB_COMPOSE_UNSUPPORTED")
                self.assertFalse(self.log.exists())

    def test_generated_yaml_template_passes_dependency_gate(self):
        ownership._compose_input((ROOT / "templates/docker-compose.yml.tpl").read_bytes())

    def test_compose_null_image_defaults_are_supported(self):
        self.state["config"]["services"]["db"].update(command=None, entrypoint=None)
        self.assert_result("VALID")

    def test_overridden_or_cleared_mysql_defaults_are_rejected(self):
        for field in ("command", "entrypoint"):
            for value in ([], "", ["unexpected"]):
                with self.subTest(field=field, value=value):
                    self.state["config"]["services"]["db"][field] = value
                    self.assert_result("INVALID", "DB_MYSQL_CONFIGURATION")
            del self.state["config"]["services"]["db"][field]

    def test_changed_effective_compose(self):
        self.state["change_config"] = True
        self.assert_result("AMBIGUOUS", "DB_STATE_CHANGED")

    def test_changed_volume_during_inspection(self):
        self.state["change_volume"] = True
        self.assert_result("AMBIGUOUS", "DB_STATE_CHANGED")

    def test_changed_container_during_inspection(self):
        self.state["change_container"] = True
        self.assert_result("AMBIGUOUS", "DB_STATE_CHANGED")

    def test_incomplete_foreign_mount_is_not_ignored(self):
        holder = self.holder(bind=True)
        holder["Mounts"][0]["Source"] = "relative/path"
        self.state["containers"]["f" * 64] = holder
        self.assert_result("AMBIGUOUS", "DB_METADATA_INCOMPLETE")

    def test_absent_health_is_not_ready(self):
        self.state["containers"]["1" * 64]["Health"] = None
        result = self.assert_result("VALID")
        self.assertEqual((result.readiness, result.readiness_code), ("NOT_READY", "DB_NOT_HEALTHY"))

    def test_socket_volume_configuration_and_mount_are_checked(self):
        for field, value in (("Options", {"device": "/foreign"}), ("Mountpoint", "/foreign")):
            with self.subTest(field=field):
                saved = copy.deepcopy(self.state)
                self.state["volumes"]["example_db-socket"][field] = value
                self.assert_result("INVALID", "DB_VOLUME_MISMATCH")
                self.state = saved
        self.state["containers"]["2" * 64]["Mounts"][1]["RW"] = False
        self.assert_result("INVALID", "DB_MOUNT_MISMATCH")

    def test_duplicate_service_is_ambiguous(self):
        duplicate = copy.deepcopy(self.state["containers"]["1" * 64])
        duplicate["Id"] = "f" * 64
        self.state["containers"]["f" * 64] = duplicate
        self.assert_result("AMBIGUOUS", "DB_RESOURCE_COLLISION")

    def test_extra_project_volume_is_ambiguous(self):
        self.state["volumes"]["unexpected"] = {"Labels": {P + "project": "example"}}
        self.assert_result("AMBIGUOUS", "DB_RESOURCE_COLLISION")

    def test_traversal_and_symlink_site_do_not_query_docker(self):
        with patch.dict(os.environ, self.env, clear=True):
            result = ownership.validate_database_source(self.site.parent, "../example", **self.expected)
            self.assertEqual((result.status, result.code), ("INVALID", "DB_ARGUMENT_INVALID"))
            alias = self.site.parent / "alias"
            alias.symlink_to(self.site, target_is_directory=True)
            result = ownership.validate_database_source(self.site.parent, "alias", **self.expected)
            self.assertNotEqual(result.status, "VALID")
        self.assertFalse(self.log.exists())

    def test_identity_changed_during_inspection(self):
        self.state["change_identity"] = True
        self.assert_result("INVALID", "DB_IDENTITY_INVALID")

    def test_late_foreign_holder(self):
        self.state["late_holder"] = self.holder()
        self.assert_result("AMBIGUOUS", "DB_VOLUME_SHARED")

    def test_mount_order_is_not_a_resource_change(self):
        self.state["mount_order"] = True
        self.assert_result("VALID")

    def test_failed_or_malformed_queries_do_not_leak_errors(self):
        for key, code in (("fail", "DB_QUERY_FAILED"), ("malformed", "DB_METADATA_INCOMPLETE")):
            with self.subTest(key=key):
                self.state[key] = "container inspect"
                self.assert_result("AMBIGUOUS", code)
                del self.state[key]

    def test_bounded_output(self):
        self.state["oversized"] = "container inspect"
        self.assert_result("AMBIGUOUS", "DB_QUERY_LIMIT")

    def test_bounded_query_timeout(self):
        self.state["block"] = "info"
        self.assert_result("AMBIGUOUS", "DB_QUERY_TIMEOUT", query_timeout=0.2)

    def test_read_only_queries_and_unchanged_site(self):
        def capture():
            return {str(p): (p.read_bytes(), p.stat().st_mode, p.stat().st_ino, p.stat().st_mtime_ns)
                    for p in self.site.rglob("*") if p.is_file()}
        before = capture()
        self.assert_result("VALID")
        self.assertEqual(before, capture())
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertTrue(all(row[0] == "info" or row[:2] in (["container", "ls"], ["container", "inspect"],
            ["volume", "ls"], ["volume", "inspect"]) or row[0] == "compose" and "config" in row for row in rows))
        self.assertFalse((self.home / ".docal").exists())

    def test_ambient_docker_and_compose_selectors_cannot_redirect(self):
        self.env.update(DOCKER_HOST="tcp://foreign.invalid:2375", DOCKER_CONTEXT="foreign",
                        COMPOSE_FILE="/other.yml", COMPOSE_PROJECT_NAME="other")
        self.assert_result("VALID")
        self.assertNotIn("/other.yml", self.log.read_text())

    def test_unsafe_files_symlinks_fifo_and_permissions(self):
        path = self.site / ".env"
        original = path.read_bytes()
        for mode in ("symlink", "fifo", "writable"):
            with self.subTest(mode=mode):
                path.unlink()
                if mode == "symlink":
                    target = self.root / "outside"
                    target.write_bytes(original)
                    path.symlink_to(target)
                elif mode == "fifo":
                    os.mkfifo(path)
                else:
                    path.write_bytes(original)
                    path.chmod(0o666)
                self.assertNotEqual(self.validate().status, "VALID")
                self.assertFalse(self.log.exists())

    def test_safe_start_runtime_is_not_cleaned(self):
        runtime = self.site / ".docal-safe-runtime"
        runtime.mkdir()
        self.assert_result("AMBIGUOUS", "DB_SAFE_RUNTIME_ACTIVE")
        self.assertTrue(runtime.exists())
        self.assertFalse(self.log.exists())

    def test_private_transport_refuses_mutations(self):
        reader = DockerReader(self.site, self.expected["docker_host"])
        for args in (["compose", "up", "-d"], ["exec", "db", "mysql"],
                     reader.compose + ["config", "--output", "/tmp/forbidden"]):
            with self.assertRaises(QueryError) as caught:
                reader._run(args)
            self.assertEqual(caught.exception.code, "DB_QUERY_FORBIDDEN")
        self.assertFalse(self.log.exists())

    def validator_process(self):
        self.state_file.write_text(json.dumps(self.state))
        code = ('import json; from db_ownership import validate_database_source; '
                'r=validate_database_source(' + repr(str(self.site.parent)) + ',"example",**' + repr(self.expected) + '); '
                'print(json.dumps(r.to_dict()))')
        p = subprocess.Popen([sys.executable, "-B", "-c", code], env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def cleanup():
            self.release.touch()
            if p.poll() is None:
                p.kill()
            p.communicate(timeout=10)
        self.addCleanup(cleanup)
        return p

    def test_validator_blocks_delete_start_and_safe_start_before_preflight(self):
        self.state["block"] = "container ls"
        process = self.validator_process()
        deadline = time.monotonic() + 8
        while not self.ready.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail(str(process.communicate()))
            time.sleep(0.02)
        self.assertTrue(self.ready.exists())
        before = self.log.read_bytes()
        for args in (("delete", "example"), ("start", "example"), ("start", "example", "--safe")):
            p = subprocess.run(["bash", str(ROOT / "scripts/docal"), *args], env=self.env,
                               input="example\n", text=True, capture_output=True, timeout=5)
            self.assertEqual(p.returncode, 75, p.stdout + p.stderr)
        self.assertEqual(self.log.read_bytes(), before)
        self.release.touch()
        out, err = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(json.loads(out)["status"], "VALID")

    def test_independent_validator_waits_for_coordinator(self):
        with patch.dict(os.environ, self.env, clear=True), operation(self.site.parent):
            process = self.validator_process()
            out, err = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(json.loads(out)["code"], "OPERATION_BUSY")
        self.assertFalse(self.log.exists())

    def test_nested_validation_does_not_deadlock(self):
        with patch.dict(os.environ, self.env, clear=True), operation(self.site.parent):
            self.assert_result("VALID")


if __name__ == "__main__":
    unittest.main()
