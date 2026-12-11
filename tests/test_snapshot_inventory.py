#!/usr/bin/env python3
"""Read-only archive inventory with synthetic, temporary filesystem fixtures."""

from contextlib import ExitStack
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest.mock import patch

from test_snapshot_store import make_snapshot, snapshots


class SnapshotInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.sites = self.root / "sites"
        self.site = self.sites / "alpha"
        self.site.mkdir(parents=True)
        (self.site / ".env").write_text("DB_PASSWORD=private-test-password")
        (self.site / "docker-compose.yml").write_text("services: {}")
        self.identity = snapshots.load_or_create_site_identity(self.site)
        self.store = snapshots.SnapshotStore(self.root / "archives")
        self.manifest = make_snapshot(self.store, self.identity, body=b"private-test-SQL")
        self.snapshot_id = self.manifest["snapshot_id"]
        self.directory = self.store.root / self.identity.site_id / self.snapshot_id

    def inventory(self, **kwargs):
        return self.store.inventory(site_roots=(self.sites,), **kwargs)

    def verify(self):
        return self.store.verify_archive(self.identity.site_id, self.snapshot_id)

    def assert_error(self, code, call):
        with self.assertRaises(snapshots.SnapshotError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)

    def change_manifest(self, **changes):
        manifest = dict(self.manifest, **changes)
        data = snapshots._canonical_json(manifest)
        (self.directory / snapshots.MANIFEST_FILENAME).write_bytes(data)
        (self.directory / snapshots.MANIFEST_CHECKSUM_FILENAME).write_text(hashlib.sha256(data).hexdigest())

    def test_active_and_archive_only_verification_are_distinct(self):
        result = self.inventory()
        entry = result["archives"][0]
        self.assertEqual((entry["association"], entry["integrity"]), ("active", "unchecked"))
        self.assertTrue(result["scope"]["scan_complete"])
        self.assertEqual(self.verify()["archive"]["binding_evidence"], "archive_only")
        self.assertEqual(self.inventory(verify_payloads=True)["archives"][0]["integrity"], "verified")
        encoded = json.dumps(result) + json.dumps(self.verify())
        for secret in ("private-test", str(self.site), str(self.store.root), "DB_PASSWORD"):
            self.assertNotIn(secret, encoded)

    def test_deleted_site_is_orphan_only_in_complete_explicit_scope(self):
        shutil.rmtree(self.site)
        self.assertEqual(self.verify()["archive"]["integrity"], "verified")
        self.assertEqual(self.inventory()["archives"][0]["association"], "orphan_in_scope")
        unscoped = self.store.inventory()
        self.assertEqual(unscoped["archives"][0]["association"], "undetermined")
        self.assertFalse(unscoped["scope"]["sites"]["scan_complete"])

    def test_recreated_slug_has_a_different_identity(self):
        (self.site / snapshots.IDENTITY_FILENAME).unlink()
        replacement = snapshots.load_or_create_site_identity(self.site)
        self.assertNotEqual(replacement.site_id, self.identity.site_id)
        self.assertEqual(self.inventory()["archives"][0]["association"], "orphan_in_scope")
        self.assert_error("SITE_IDENTITY_MISMATCH", lambda: self.store.verify_snapshot(
            self.identity, self.snapshot_id))
        self.assertEqual(self.verify()["archive"]["integrity"], "verified")

    def test_move_or_copy_of_marker_is_a_conflict(self):
        moved = self.sites / "renamed"
        self.site.rename(moved)
        self.assertEqual(self.inventory()["archives"][0]["association"], "conflict")
        self.assertEqual(self.verify()["archive"]["integrity"], "verified")
        shutil.copytree(moved, self.site)
        self.assertEqual(self.inventory()["archives"][0]["association"], "conflict")

    def test_move_outside_scan_is_only_orphan_in_scope(self):
        other = self.root / "other-sites"
        other.mkdir()
        self.site.rename(other / "moved")
        self.assertEqual(self.inventory()["archives"][0]["association"], "orphan_in_scope")
        result = self.store.inventory(site_roots=(self.sites, other))
        self.assertEqual(result["archives"][0]["association"], "conflict")

    def test_absent_and_corrupt_markers_make_scope_uncertain(self):
        marker = self.site / snapshots.IDENTITY_FILENAME
        for content in (None, b'{"site_id":"invalid"}', b"private-test-credential"):
            with self.subTest(content=content):
                marker.unlink(missing_ok=True)
                if content is not None:
                    marker.write_bytes(content)
                    marker.chmod(0o600)
                result = self.inventory()
                self.assertFalse(result["scope"]["sites"]["scan_complete"])
                self.assertEqual(result["archives"][0]["association"], "undetermined")
                self.assertEqual(self.verify()["archive"]["integrity"], "verified")
                self.assertNotIn("private-test", json.dumps(result))

    def test_another_source_id_cannot_claim_this_archive(self):
        source_id = "a" * 32
        other = self.store.root / source_id
        other.mkdir(mode=0o700)
        shutil.copytree(self.directory, other / self.snapshot_id)
        self.assert_error("SITE_IDENTITY_MISMATCH",
                          lambda: self.store.verify_archive(source_id, self.snapshot_id))
        entries = self.inventory()["archives"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(next(e for e in entries if e["source_site_id"] == source_id)["integrity"], "invalid")

    def test_payload_corruption_is_independent_of_association(self):
        (self.directory / "database.sql.gz").write_bytes(b"private-test-XXX")
        entry = self.inventory(verify_payloads=True)["archives"][0]
        self.assertEqual(entry["association"], "active")
        self.assertEqual(entry["integrity"], "invalid")
        self.assertEqual(entry["error"]["code"], "CHECKSUM_MISMATCH")
        self.assertEqual(self.inventory()["archives"][0]["integrity"], "unchecked")

    def test_manifest_corruption_and_unknown_version_are_separate(self):
        (self.directory / snapshots.MANIFEST_FILENAME).write_bytes(b"private-test-secret")
        self.assert_error("MANIFEST_CHECKSUM_MISMATCH", self.verify)
        self.assertEqual(self.inventory()["archives"][0]["integrity"], "invalid")
        self.change_manifest(format_version=2)
        self.assert_error("UNSUPPORTED_VERSION", self.verify)
        self.assertEqual(self.inventory()["archives"][0]["integrity"], "unsupported_version")
        self.assert_error("MANIFEST_INVALID", lambda: self.store.verify_snapshot(self.identity, self.snapshot_id))
        self.change_manifest(format_version=True)
        self.assert_error("MANIFEST_INVALID", self.verify)

    def test_malformed_binding_and_unexpected_files_are_rejected(self):
        self.change_manifest(site={"site_id": self.identity.site_id, "path_binding": "../unsafe"})
        self.assert_error("SITE_IDENTITY_MISMATCH", self.verify)
        self.change_manifest()
        (self.directory / "unexpected-secret-name").write_text("secret")
        result = self.inventory()
        self.assertEqual(result["archives"][0]["error"]["code"], "MANIFEST_INVALID")
        self.assertNotIn("unexpected-secret-name", json.dumps(result))

    def test_partial_store_preserves_other_results(self):
        partial_id = snapshots.generate_snapshot_id()
        (self.directory.parent / partial_id).mkdir(mode=0o700)
        inaccessible_source = self.store.root / ("b" * 32)
        inaccessible_source.mkdir(mode=0o755)
        inaccessible_source.chmod(0o755)
        result = self.inventory(verify_payloads=True)
        self.assertFalse(result["scope"]["store"]["scan_complete"])
        self.assertEqual(len(result["archives"]), 2)
        self.assertEqual(next(e for e in result["archives"] if e["snapshot_id"] == partial_id)["integrity"], "invalid")
        self.assertEqual(next(e for e in result["archives"] if e["snapshot_id"] == self.snapshot_id)["integrity"], "verified")

    def test_missing_store_is_not_created(self):
        store = snapshots.SnapshotStore(self.root / "missing" / "store")
        result = store.inventory(site_roots=(self.sites,))
        self.assertFalse(result["scope"]["store"]["scan_complete"])
        self.assertEqual(result["archives"], [])
        self.assertFalse(store.root.parent.exists())

    def test_inaccessible_site_root_and_read_errors_are_reported(self):
        original = os.open

        def deny(path, *args, **kwargs):
            if path == "sites":
                raise PermissionError(errno.EACCES, "private-test-error")
            return original(path, *args, **kwargs)

        with patch.object(os, "open", deny):
            result = self.inventory()
        self.assertFalse(result["scope"]["sites"]["scan_complete"])
        self.assertEqual(result["archives"][0]["association"], "undetermined")
        self.assertNotIn("private-test-error", json.dumps(result))

    def test_store_and_file_permissions_and_owner_are_checked(self):
        payload = self.directory / "database.sql.gz"
        payload.chmod(0o644)
        self.assert_error("UNSAFE_PERMISSIONS", self.verify)
        payload.chmod(0o600)
        real_fstat = os.fstat

        def wrong_owner(fd):
            info = real_fstat(fd)
            if info.st_ino == payload.stat().st_ino:
                fields = list(info)
                fields[4] = os.geteuid() + 1
                return os.stat_result(fields)
            return info

        with patch.object(os, "fstat", wrong_owner):
            self.assert_error("UNSAFE_PERMISSIONS", self.verify)
        self.store.root.chmod(0o755)
        self.assertFalse(self.inventory()["scope"]["store"]["scan_complete"])

    def test_symlink_fifo_hardlink_and_traversal_are_rejected(self):
        for value in ("../escape", "/tmp", "a" * 32 + "/..", ""):
            self.assert_error("INVALID_ARGUMENT", lambda: self.store.verify_archive(value, self.snapshot_id))
            self.assert_error("INVALID_ARGUMENT", lambda: self.store.verify_archive(self.identity.site_id, value))
        payload = self.directory / "database.sql.gz"
        outside = self.root / "outside"
        payload.rename(outside)
        payload.symlink_to(outside)
        self.assert_error("UNSAFE_PATH", self.verify)
        payload.unlink()
        os.mkfifo(payload, 0o600)
        self.assert_error("UNSAFE_PATH", self.verify)
        payload.unlink()
        os.link(outside, payload)
        self.assert_error("UNSAFE_PATH", self.verify)

    def test_symlink_source_and_site_root_are_never_followed(self):
        source = self.directory.parent
        moved = self.root / "moved"
        source.rename(moved)
        source.symlink_to(moved, target_is_directory=True)
        self.assertFalse(self.inventory()["scope"]["store"]["scan_complete"])
        linked = self.root / "linked-sites"
        linked.symlink_to(self.sites, target_is_directory=True)
        self.assertFalse(self.store.inventory(site_roots=(linked,))["scope"]["sites"]["scan_complete"])

    def test_incomplete_staging_is_hidden(self):
        stage = self.directory.parent / ".staging-incomplete"
        stage.mkdir(mode=0o700)
        (stage / snapshots.MANIFEST_FILENAME).write_text("not a published snapshot")
        (self.store.root / ".temporary").mkdir()
        result = self.inventory()
        self.assertEqual([e["snapshot_id"] for e in result["archives"]], [self.snapshot_id])

    def test_limits_and_missing_roots_prevent_orphan_claim(self):
        result = self.store.inventory(site_roots=(self.root / "missing",))
        self.assertFalse(result["scope"]["sites"]["scan_complete"])
        self.assertEqual(result["archives"][0]["association"], "undetermined")
        limited = self.inventory(max_entries=1)
        self.assertFalse(limited["scope"]["scan_complete"])
        self.assertIn("SCAN_LIMIT_EXCEEDED", json.dumps(limited))
        for value in (0, -1, True):
            self.assert_error("INVALID_ARGUMENT", lambda: self.inventory(max_entries=value))
        self.assert_error("INVALID_ARGUMENT", lambda: self.store.inventory(site_roots=("relative",)))

    def test_duplicate_roots_do_not_duplicate_site_evidence(self):
        result = self.store.inventory(site_roots=(self.sites, self.sites))
        self.assertEqual(len(result["scope"]["sites"]["roots"]), 1)
        self.assertEqual(result["archives"][0]["association"], "active")

    def test_read_operations_issue_no_mutations_or_process_calls(self):
        real_open = os.open

        def read_open(path, flags, *args, **kwargs):
            self.assertFalse(flags & (os.O_CREAT | os.O_TRUNC | os.O_APPEND | os.O_WRONLY | os.O_RDWR))
            return real_open(path, flags, *args, **kwargs)

        with ExitStack() as guards:
            guards.enter_context(patch.object(os, "open", read_open))
            for name in ("mkdir", "unlink", "rename", "replace", "chmod", "fchmod", "fsync", "system"):
                guards.enter_context(patch.object(os, name, side_effect=AssertionError("mutation " + name)))
            guards.enter_context(patch.object(snapshots.fcntl, "flock", side_effect=AssertionError("lock")))
            guards.enter_context(patch("subprocess.Popen", side_effect=AssertionError("subprocess")))
            self.verify()
            self.inventory(verify_payloads=True)

    def test_archive_atime_contents_and_metadata_stay_unchanged(self):
        paths = [self.store.root, *self.store.root.rglob("*")]
        for path in paths:
            os.utime(path, ns=(1_000_000_000, path.stat().st_mtime_ns))
        before = {p: p.stat() for p in paths}
        self.verify()
        self.inventory(verify_payloads=True)
        for path, old in before.items():
            current = path.stat()
            self.assertEqual((old.st_ino, old.st_size, old.st_mode, old.st_mtime_ns, old.st_ctime_ns, old.st_atime_ns),
                             (current.st_ino, current.st_size, current.st_mode, current.st_mtime_ns,
                              current.st_ctime_ns, current.st_atime_ns))

    def test_directory_swap_uses_pinned_source_descriptor(self):
        read_manifest = self.store._read_manifest
        moved = self.root / "displaced"
        other = self.root / "unrelated"
        other.mkdir()

        def swap(fd, *args):
            self.directory.parent.rename(moved)
            self.directory.parent.symlink_to(other, target_is_directory=True)
            return read_manifest(fd, *args)

        with patch.object(self.store, "_read_manifest", swap):
            self.assertEqual(self.verify()["archive"]["integrity"], "verified")
        self.assertEqual(list(other.iterdir()), [])

    def test_frozen_v1_archive_without_a_live_identity(self):
        source_id = "1" * 32
        snapshot_id = "20260101T000000000000Z-0123456789ab"
        directory = self.store.root / source_id / snapshot_id
        directory.mkdir(parents=True, mode=0o700)
        directory.parent.chmod(0o700)
        raw = (
            '{"consistency":"unknown","created_at":"2026-01-01T00:00:00Z",'
            '"database":{"engine":"unknown","version":null},"docal_version":null,'
            '"format_version":1,"kind":"database","payloads":{"database.sql.gz":'
            '{"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",'
            '"size_bytes":3}},"site":{"path_binding":"' + "2" * 64 +
            '","site_id":"' + source_id + '"},"snapshot_id":"' + snapshot_id + '"}\n'
        ).encode()
        for name, data in {
            "database.sql.gz": b"abc", "manifest.json": raw,
            "manifest.sha256": (hashlib.sha256(raw).hexdigest() + "\n").encode(),
        }.items():
            (directory / name).write_bytes(data)
            (directory / name).chmod(0o600)
        result = self.store.verify_archive(source_id, snapshot_id)
        self.assertEqual(result["archive"]["integrity"], "verified")
        self.assertEqual(result["archive"]["manifest_sha256"], hashlib.sha256(raw).hexdigest())

    def test_directory_changed_during_scan_reports_uncertainty(self):
        scandir = os.scandir

        def concurrent_entry(fd):
            iterator = scandir(fd)
            (self.sites / "beta").mkdir(exist_ok=True)
            return iterator

        with patch.object(os, "scandir", concurrent_entry):
            result = self.inventory()
        self.assertFalse(result["scope"]["sites"]["scan_complete"])
        self.assertIn("SCAN_CHANGED", json.dumps(result))
        self.assertEqual(result["archives"][0]["association"], "undetermined")

    def test_source_names_do_not_leak_into_errors(self):
        (self.store.root / "private-test-name").mkdir()
        (self.directory.parent / "private-test-snapshot").mkdir()
        result = self.inventory()
        self.assertFalse(result["scope"]["store"]["scan_complete"])
        self.assertNotIn("private-test", json.dumps(result))
        self.assertEqual(len(result["archives"]), 1)

    def test_existing_v1_database_and_full_snapshots_share_validator(self):
        self.assertEqual(self.store.verify_snapshot(self.identity, self.snapshot_id), self.manifest)
        with self.store.writer(self.identity, kind="full") as writer:
            writer.write_payload("database.sql.gz", b"synthetic sql")
            writer.write_payload("wordpress.tar.gz", b"synthetic files")
            manifest = writer.publish()
        verified = self.store.verify_archive(self.identity.site_id, manifest["snapshot_id"])
        self.assertEqual(verified["archive"]["kind"], "full")
        self.assertEqual(verified["archive"]["integrity"], "verified")


if __name__ == "__main__":
    unittest.main(verbosity=2)
