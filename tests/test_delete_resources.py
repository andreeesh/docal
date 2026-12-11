"""Conclusive postconditions and retry provenance through the real Bash CLI."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from delete_fixture import fixture, P

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from snapshot_store import load_or_create_site_identity
import delete_resources


class DeleteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="docal-delete-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.site = self.root / "sites/example"
        self.site.mkdir(parents=True)
        (self.site / ".env").write_text("SITE_SLUG=example\nSITE_DOMAIN=localhost\n")
        (self.site / "docker-compose.yml").write_text("# synthetic Compose input\n")
        (self.site / "wordpress").mkdir()
        (self.site / "wordpress/index.php").write_text("synthetic content")
        load_or_create_site_identity(self.site)
        self.home = self.root / "home"
        self.certs = self.home / ".docal/proxy/certs"
        self.certs.mkdir(parents=True)
        for suffix in ("crt", "key", "yml"):
            (self.certs / ("example.localhost." + suffix)).write_text("synthetic " + suffix)
        self.state = fixture(self.site)
        self.state_path = self.root / "state.json"
        self.log = self.root / "docker.log"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, body in {
            "docker": '#!/bin/sh\nexec python3 "' + str(ROOT / "tests/delete_fixture.py") + '" "$@"\n',
            "pgrep": "#!/bin/sh\nexit 0\n", "sudo": "#!/bin/sh\nexit 92\n"}.items():
            script = bin_dir / name
            script.write_text(body)
            script.chmod(0o700)
        self.env = dict(os.environ, HOME=str(self.home), DOCAL_HOME=str(self.home / ".docal"),
                        DOCAL_SITES_DIR=str(self.site.parent), SITES_DIR=str(self.site.parent),
                        DOCKER_HOST="unix:///nonexistent-delete-test.sock", PYTHONDONTWRITEBYTECODE="1",
                        MOCK_DELETE_STATE=str(self.state_path), MOCK_LOG=str(self.log),
                        PATH=str(bin_dir) + ":" + os.environ["PATH"], DOCAL_OPERATION_TIMEOUT="0.3")
        self.env.pop("DOCAL_OPERATION_FD", None)
        self.env.pop("DOCKER_CONTEXT", None)

    def files(self):
        return {str(path.relative_to(self.root)): (hashlib.sha256(path.read_bytes()).hexdigest(),
                    path.stat().st_mode, path.stat().st_ino, path.stat().st_mtime_ns)
                for folder in (self.site, self.certs) for path in folder.rglob("*") if path.is_file()}

    def run_delete(self):
        self.state_path.write_text(json.dumps(self.state))
        result = subprocess.run(["bash", str(ROOT / "scripts/docal"), "delete", "example"],
                                input="example\n", env=self.env, text=True, capture_output=True, timeout=15)
        self.state = json.loads(self.state_path.read_text())
        return result

    def failed(self, code=None):
        before = self.files()
        result = self.run_delete()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.files(), before)
        self.assertTrue(self.site.exists())
        self.assertIn("were preserved", result.stderr)
        if code:
            self.assertIn(code, result.stderr)
        return result

    def success(self):
        result = self.run_delete()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.site.exists())
        self.assertEqual(list(self.certs.iterdir()), [])
        self.assertEqual(self.state["containers"], {})
        self.assertEqual(self.state["volumes"], {})
        self.assertEqual(list((self.home / ".docal/delete-receipts").iterdir()), [])

    def test_exit_zero_and_all_resources_gone(self):
        self.success()

    def test_docker_mount_order_does_not_change_ownership(self):
        self.state["shuffle_mounts"] = True
        self.success()

    def test_exit_zero_retained_data_volume(self):
        self.state["survivors"] = ["example_db-data"]
        result = self.failed("DELETE_INCOMPLETE")
        self.assertIn("Compose exit 0", result.stderr)
        self.assertIn("example_db-data", result.stderr)

    def test_exit_zero_retained_socket_volume(self):
        self.state["survivors"] = ["example_db-socket"]
        self.failed("DELETE_INCOMPLETE")

    def test_exit_zero_retained_container(self):
        self.state["survivors"] = ["1" * 64]
        self.failed("DELETE_INCOMPLETE")

    def test_retry_tracks_original_container_even_if_renamed_and_relabelled(self):
        key = "1" * 64
        self.state["survivors"] = [key]
        self.failed("DELETE_INCOMPLETE")
        self.state["containers"][key]["Name"] = "/renamed"
        self.state["containers"][key]["Config"]["Labels"] = {}
        self.failed("DELETE_UNVERIFIED")
        self.assertEqual(self.state["down_calls"], 1)

    def test_nonzero_even_when_resources_gone(self):
        self.state["down_status"] = 17
        self.failed("DELETE_INCOMPLETE")

    def test_inspect_failure(self):
        self.state["query_fail"] = "volume inspect"
        self.failed("DELETE_DOCKER_UNAVAILABLE")
        self.assertNotIn("down_calls", self.state)

    def test_incomplete_inspect(self):
        del self.state["volumes"]["example_db-data"]["CreatedAt"]
        self.failed("DELETE_UNVERIFIED")
        self.assertNotIn("down_calls", self.state)

    def test_container_from_other_root(self):
        self.state["containers"]["1" * 64]["Config"]["Labels"][P + "project.working_dir"] = "/another/sites/example"
        self.failed("DELETE_UNVERIFIED")
        self.assertNotIn("down_calls", self.state)

    def test_container_name_collision(self):
        self.state["containers"]["1" * 64]["Config"]["Labels"][P + "project"] = "foreign"
        self.failed("DELETE_UNVERIFIED")

    def test_unwitnessed_orphan_volume_is_ambiguous(self):
        self.state["containers"] = {}
        self.failed("DELETE_UNVERIFIED")
        self.assertNotIn("down_calls", self.state)

    def test_volume_collision(self):
        self.state["volumes"]["example_db-data"]["Labels"][P + "project"] = "foreign"
        self.failed("DELETE_UNVERIFIED")

    def test_empty_never_provisioned_site(self):
        self.state = fixture(self.site, populated=False)
        self.success()

    def test_partial_retry_without_containers(self):
        self.state["survivors"] = ["example_db-data"]
        self.failed("DELETE_INCOMPLETE")
        self.assertFalse(self.state["containers"])
        self.state["survivors"] = []
        self.success()

    def test_retry_rejects_replaced_volume(self):
        self.state["survivors"] = ["example_db-data"]
        self.failed()
        self.state["volumes"]["example_db-data"]["CreatedAt"] = "2026-02-01T00:00:00Z"
        self.failed("DELETE_UNVERIFIED")
        self.assertEqual(self.state["down_calls"], 1)

    def test_retry_rejects_different_engine(self):
        self.state["survivors"] = ["example_db-data"]
        self.failed()
        self.state["engine"] = "different-engine"
        self.failed("DELETE_UNVERIFIED")
        self.assertEqual(self.state["down_calls"], 1)

    def test_post_inspect_failure(self):
        self.state["survivors"] = ["example_db-data"]
        self.state["post_query_fail"] = "volume inspect"
        self.failed("DELETE_DOCKER_UNAVAILABLE")

    def test_post_inventory_failure_even_if_no_resources(self):
        self.state["post_query_fail"] = "container ls"
        self.failed("DELETE_DOCKER_UNAVAILABLE")

    def test_shared_network_must_be_external(self):
        self.state["config"]["networks"]["docal-proxy"]["external"] = False
        self.failed("DELETE_UNVERIFIED")
        self.assertNotIn("down_calls", self.state)

    def test_safe_runtime_preserved_without_cleanup(self):
        runtime = self.site / ".docal-safe-runtime"
        runtime.mkdir()
        (runtime / "identity.json").write_text('{"synthetic": true}')
        self.failed("DELETE_SAFE_RUNTIME")
        self.assertNotIn("down_calls", self.state)

    def test_receipt_symlink_rejected(self):
        directory = self.home / ".docal/delete-receipts"
        directory.symlink_to(self.root, target_is_directory=True)
        self.failed("DELETE_UNVERIFIED")
        self.assertNotIn("down_calls", self.state)

    def test_receipt_namespace_cannot_overlap_site(self):
        home = self.home / ".docal"
        directory = home / "delete-receipts"
        directory.mkdir(mode=0o700)
        marker = directory / "synthetic-site-file"
        marker.write_text("must remain intact")
        for site in (directory, directory / "sites/example", home):
            with self.subTest(site=site):
                before = list(directory.iterdir())
                with self.assertRaises(delete_resources.DeleteError):
                    with delete_resources.receipt_directory(home, site):
                        self.fail("Overlapping receipt namespace accepted")
                self.assertEqual(list(directory.iterdir()), before)
                self.assertEqual(marker.read_text(), "must remain intact")

    def test_unsafe_receipt_permissions(self):
        directory = self.home / ".docal/delete-receipts"
        directory.mkdir(mode=0o755)
        self.failed("DELETE_UNVERIFIED")

    def test_corrupt_receipt_rejected(self):
        self.state["survivors"] = ["example_db-data"]
        self.failed()
        receipt = next((self.home / ".docal/delete-receipts").iterdir())
        receipt.write_text("invalid json")
        self.failed("DELETE_UNVERIFIED")
        self.assertEqual(self.state["down_calls"], 1)

    def test_unsafe_receipt_file_types_and_modes(self):
        self.state["survivors"] = ["example_db-data"]
        self.failed()
        receipt = next((self.home / ".docal/delete-receipts").iterdir())
        data = receipt.read_bytes()
        for variant in ("mode", "fifo", "symlink", "hardlink"):
            with self.subTest(variant=variant):
                receipt.unlink()
                outside = self.root / ("receipt-" + variant)
                outside.write_bytes(data)
                outside.chmod(0o600)
                if variant == "mode":
                    receipt.write_bytes(data)
                    receipt.chmod(0o644)
                elif variant == "fifo":
                    os.mkfifo(receipt, 0o600)
                elif variant == "symlink":
                    receipt.symlink_to(outside)
                else:
                    os.link(outside, receipt)
                self.failed("DELETE_UNVERIFIED")
                self.assertEqual(self.state["down_calls"], 1)

    def test_receipt_write_failure_precedes_down(self):
        self.state_path.write_text(json.dumps(self.state))
        before = self.files()
        with patch.dict(os.environ, self.env, clear=True), \
                patch.object(delete_resources, "save_receipt", side_effect=OSError("synthetic ENOSPC")):
            with self.assertRaises(OSError):
                delete_resources.Deletion(self.site).execute(self.home / ".docal")
        self.assertEqual(self.files(), before)
        self.assertNotIn("down_calls", json.loads(self.state_path.read_text()))

    def test_unrelated_holder_is_not_a_deletion_target(self):
        holder = {"Id": "3" * 64, "Name": "/foreign-holder", "Config": {"Labels": {"qa": "holder"}},
                  "Mounts": [{"Type": "volume", "Name": "example_db-data", "Destination": "/retained"}]}
        self.state["containers"][holder["Id"]] = holder
        self.state["survivors"] = ["example_db-data"]
        self.failed("DELETE_INCOMPLETE")
        self.assertEqual(self.state["containers"], {holder["Id"]: holder})
        self.assertNotIn("container rm", self.log.read_text())

    def test_recreated_site_at_same_path_cannot_reuse_receipt(self):
        self.state["survivors"] = ["example_db-data"]
        self.failed()
        previous = self.site.with_name("previous")
        self.site.rename(previous)
        self.site.mkdir()
        import shutil
        shutil.copytree(previous, self.site, dirs_exist_ok=True)
        self.failed("DELETE_UNVERIFIED")
        self.assertEqual(self.state["down_calls"], 1)

    def test_config_symlink_rejected(self):
        config = self.site / "docker-compose.yml"
        outside = self.root / "outside.yml"
        config.rename(outside)
        config.symlink_to(outside)
        self.failed("DELETE_UNVERIFIED")

    def test_mount_from_another_site_rejected(self):
        self.state["containers"]["2" * 64]["Mounts"][0]["Source"] = "/another/site/wordpress"
        self.failed("DELETE_UNVERIFIED")

    def test_compose_selectors_are_pinned_and_no_force_cleanup(self):
        self.env.update(COMPOSE_FILE="/foreign.yml", COMPOSE_PROJECT_NAME="foreign", COMPOSE_REMOVE_ORPHANS="1")
        self.success()
        commands = self.log.read_text().splitlines()
        down = next(line for line in commands if line.endswith("down -v"))
        self.assertIn("--file " + str(self.site / "docker-compose.yml"), down)
        self.assertIn("--project-name example", down)
        self.assertNotIn("foreign", down)
        self.assertFalse(any(" rm " in line or "network " in line for line in commands))


if __name__ == "__main__":
    unittest.main()
