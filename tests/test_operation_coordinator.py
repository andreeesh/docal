"""Independent processes, temporary synthetic sites and fail-closed Docker mocks."""
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

from delete_fixture import fixture

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import operation_coordinator as coordinator
from snapshot_store import load_or_create_site_identity


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="docal-coordination-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sites = self.root / "sites"
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), DOCAL_SITES_DIR=str(self.sites),
                        SITES_DIR=str(self.sites), DOCAL_HOME=str(self.home / ".docal"),
                        DOCAL_OPERATION_TIMEOUT="0.15", PYTHONDONTWRITEBYTECODE="1",
                        PYTHONPATH=str(SCRIPTS), DOCKER_HOST="unix:///nonexistent-docal-test.sock")
        self.env.pop(coordinator.FD_ENV, None)
        self.env.pop("DOCKER_CONTEXT", None)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env["PATH"] = str(self.bin) + ":" + self.env["PATH"]
        self.log = self.root / "docker.log"
        self.ready = self.root / "ready"
        self.release = self.root / "release"
        self.env.update(MOCK_LOG=str(self.log), MOCK_READY=str(self.ready), MOCK_RELEASE=str(self.release))
        self.script("docker", '''#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
args = " ".join(sys.argv[1:])
with open(os.environ["MOCK_LOG"], "a") as log:
    log.write(args + "\\n")
if args == "info":
    sys.exit(0)
if os.environ.get("MOCK_BLOCK") and os.environ["MOCK_BLOCK"] in args:
    Path(os.environ["MOCK_READY"]).touch()
    while not Path(os.environ["MOCK_RELEASE"]).exists():
        time.sleep(0.02)
if args == "compose down -v":
    sys.exit(int(os.environ.get("MOCK_DOWN_STATUS", "0")))
if args == "compose stop":
    sys.exit(0)
if args == "compose ps --status running --services":
    sys.exit(0)
sys.exit(91)  # No fallback to a real Docker client, ever.
''')
        self.script("pgrep", "#!/bin/sh\nexit 0\n")
        self.script("sudo", "#!/bin/sh\nexit 93\n")

    def script(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o700)

    def site(self, slug="example"):
        self.sites.mkdir(exist_ok=True)
        site = self.sites / slug
        site.mkdir()
        (site / ".env").write_text(f"SITE_SLUG={slug}\nSITE_DOMAIN=localhost\nDB_NAME=synthetic\nDB_PASSWORD=fixture\n")
        (site / "docker-compose.yml").write_text("services: {}\n")
        load_or_create_site_identity(site)
        return site

    def deletion_mock(self, site):
        state = self.root / "delete-state.json"
        state.write_text(json.dumps(fixture(site)))
        self.env["MOCK_DELETE_STATE"] = str(state)
        self.script("docker", '#!/bin/sh\nexec python3 "' +
                    str(Path(__file__).with_name("delete_fixture.py")) + '" "$@"\n')

    def run_command(self, argv, **kwargs):
        return subprocess.run(argv, env=kwargs.pop("env", self.env), text=True,
                              capture_output=True, timeout=8, **kwargs)

    def cli(self, *args, **kwargs):
        return self.run_command(["bash", str(SCRIPTS / "docal"), *args], **kwargs)

    def wrapper(self, scope=None, command=None):
        return [sys.executable, str(SCRIPTS / "operation_coordinator.py"),
                "--sites-dir", str(scope or self.sites), "--", *(command or ["true"])]

    def process(self, argv, **kwargs):
        process = subprocess.Popen(argv, env=kwargs.pop("env", self.env), text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.PIPE, **kwargs)
        def cleanup():
            self.release.touch()
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=8)
        self.addCleanup(cleanup)
        return process

    def wait_file(self, path, process):
        deadline = time.monotonic() + 6
        while not path.exists():
            if process.poll() is not None:
                self.fail(str(process.communicate()))
            if time.monotonic() > deadline:
                self.fail("Fixture did not reach the synchronization barrier")
            time.sleep(0.01)

    def hold(self):
        process = self.process(self.wrapper(command=[sys.executable, "-u", "-c",
            "import time; print('locked', flush=True); time.sleep(60)"]))
        self.assertTrue(select.select([process.stdout], [], [], 6)[0])
        self.assertEqual(process.stdout.readline().strip(), "locked")
        return process

    def test_independent_process_timeout_before_missing_destination(self):
        holder = self.hold()
        self.assertFalse(self.sites.exists())
        contender = self.cli("create", "example")
        self.assertEqual(contender.returncode, 75, contender.stderr)
        self.assertIn("OPERATION_BUSY", contender.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.home / ".docal").exists())
        holder.terminate()
        holder.wait(timeout=6)
        self.assertEqual(self.run_command(self.wrapper()).returncode, 0)

    def test_signals_release_kernel_lock(self):
        for sig in (signal.SIGTERM, signal.SIGKILL, signal.SIGHUP):
            with self.subTest(signal=sig):
                holder = self.hold()
                holder.send_signal(sig)
                holder.wait(timeout=6)
                self.assertEqual(self.run_command(self.wrapper()).returncode, 0)

    def test_distinct_roots_are_independent_and_aliases_converge(self):
        self.hold()
        same = self.root / "sites" / "."
        self.assertEqual(self.run_command(self.wrapper(same)).returncode, 75)
        self.assertEqual(self.run_command(self.wrapper("/" + str(self.sites))).returncode, 75)
        self.assertEqual(self.run_command(self.wrapper(self.root / "other")).returncode, 0)

    def test_nested_python_bash_python_keeps_one_lock(self):
        nested = '''import subprocess, sys
from operation_coordinator import operation, child_options
with operation(sys.argv[1]):
    subprocess.run(["bash", sys.argv[2], "stop", "example"], check=True, **child_options())
'''
        self.site()
        result = self.run_command(self.wrapper(command=[sys.executable, "-c", nested,
                                                        str(self.sites), str(SCRIPTS / "docal")]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("compose stop", self.log.read_text())
        self.assertEqual(self.run_command(self.wrapper()).returncode, 0)

    def test_surviving_child_retains_lock_after_parent_signal(self):
        child = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch();\nwhile not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.02)"
        parent = "import subprocess,sys,time; from operation_coordinator import child_options; subprocess.Popen(sys.argv[1:], **child_options()); time.sleep(60)"
        process = self.process(self.wrapper(command=[sys.executable, "-c", parent,
            sys.executable, "-c", child, str(self.ready), str(self.release)]))
        self.wait_file(self.ready, process)
        process.terminate()
        process.wait(timeout=6)
        self.assertEqual(self.run_command(self.wrapper()).returncode, 75)
        self.release.touch()
        result = self.run_command(self.wrapper(), env=dict(self.env, DOCAL_OPERATION_TIMEOUT="3"))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_forged_or_closed_inheritance_fails(self):
        result = self.cli("stop", "example", env=dict(self.env, DOCAL_OPERATION_FD="99999"))
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertIn("OPERATION_LOCK_INVALID", result.stderr)
        self.assertFalse(self.log.exists())

    def test_timeout_validation(self):
        for value in ("nan", "inf", "-1", "301", "invalid"):
            with self.subTest(value=value):
                result = self.run_command(self.wrapper(), env=dict(self.env, DOCAL_OPERATION_TIMEOUT=value))
                self.assertEqual(result.returncode, 64)

    def test_lock_permissions_and_permanent_inode(self):
        with patch.object(coordinator, "lock_directory", return_value=self.root / "locks"):
            with coordinator.operation(self.sites) as fd:
                before = os.fstat(fd)
                self.assertEqual(before.st_mode & 0o777, 0o600)
                self.assertEqual(before.st_uid, os.getuid())
            with coordinator.operation(self.sites) as fd:
                self.assertEqual(os.fstat(fd).st_ino, before.st_ino)
            self.assertEqual((self.root / "locks").stat().st_mode & 0o777, 0o700)

    def test_unsafe_lock_types_content_permissions_and_hardlinks(self):
        locks = self.root / "locks"
        locks.mkdir(mode=0o700)
        name = hashlib.sha256(str(self.sites).encode()).hexdigest() + ".lock"
        lock = locks / name
        outside = self.root / "outside"
        outside.write_text("untouched")
        outside.chmod(0o600)
        attacks = {
            "symlink": lambda: lock.symlink_to(outside),
            "fifo": lambda: os.mkfifo(lock, 0o600),
            "directory": lambda: lock.mkdir(mode=0o700),
            "hardlink": lambda: os.link(outside, lock),
            "permissions": lambda: (lock.write_text("invalid"), lock.chmod(0o644)),
            "collision": lambda: (lock.write_text('{"version":1,"scope":"another-root"}'), lock.chmod(0o600)),
            "interrupted-init": lambda: (lock.touch(mode=0o600)),
        }
        with patch.object(coordinator, "lock_directory", return_value=locks):
            for name, attack in attacks.items():
                with self.subTest(attack=name):
                    attack()
                    with self.assertRaises(coordinator.OperationError):
                        with coordinator.operation(self.sites, timeout=0):
                            self.fail("Unsafe lock accepted")
                    self.assertEqual(outside.read_text(), "untouched")
                    if lock.is_dir() and not lock.is_symlink():
                        lock.rmdir()
                    else:
                        lock.unlink()  # Synthetic attack fixture, no live holders.

    def test_unsafe_directory_owner_and_lock_owner(self):
        locks = self.root / "locks"
        with patch.object(coordinator, "lock_directory", return_value=locks):
            with coordinator.operation(self.sites):
                pass
            lock = next(locks.iterdir())
            original = os.fstat
            for target in (locks, lock):
                with self.subTest(target=target.name):
                    def wrong_owner(fd):
                        result = original(fd)
                        if result.st_ino == target.stat().st_ino:
                            data = list(result)
                            data[4] = os.getuid() + 1
                            return os.stat_result(data)
                        return result
                    with patch.object(coordinator.os, "fstat", side_effect=wrong_owner):
                        with self.assertRaises(coordinator.OperationError):
                            with coordinator.operation(self.sites):
                                self.fail("Wrong owner accepted")

    def test_scope_traversal_symlink_and_permissions(self):
        self.sites.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(self.sites, target_is_directory=True)
        for path in (str(self.sites) + "/../escape", alias, alias / "new"):
            with self.subTest(path=path), self.assertRaises(coordinator.OperationError):
                with coordinator.operation(path):
                    self.fail("Unsafe scope accepted")
        self.sites.chmod(0o777)
        with self.assertRaises(coordinator.OperationError):
            coordinator.canonical_scope(self.sites)

    def test_lock_root_symlink_permissions_and_overlap(self):
        locks = self.root / "locks"
        locks.mkdir(mode=0o755)
        with patch.object(coordinator, "lock_directory", return_value=locks):
            with self.assertRaises(coordinator.OperationError):
                with coordinator.operation(self.sites):
                    self.fail("Public lock directory accepted")
            locks.rmdir()
            locks.symlink_to(self.home)
            with self.assertRaises(coordinator.OperationError):
                with coordinator.operation(self.sites):
                    self.fail("Symlink lock directory accepted")
        with patch.object(coordinator, "lock_directory", return_value=self.sites / "locks"):
            with self.assertRaises(coordinator.OperationError):
                with coordinator.operation(self.sites):
                    self.fail("Deletable lock directory accepted")

    def test_cross_scope_nesting_fails_without_deadlock(self):
        with coordinator.operation(self.sites):
            with self.assertRaises(coordinator.OperationError) as raised:
                with coordinator.operation(self.root / "other"):
                    self.fail("Cross-scope nesting accepted")
            self.assertEqual(raised.exception.code, "OPERATION_SCOPE_MISMATCH")
        self.assertEqual(self.run_command(self.wrapper()).returncode, 0)

    def test_replaced_lock_detected(self):
        locks = self.root / "locks"
        with patch.object(coordinator, "lock_directory", return_value=locks):
            with self.assertRaises(coordinator.OperationError):
                with coordinator.operation(self.sites):
                    lock = next(locks.iterdir())
                    lock.rename(locks / "old-inode")
                    lock.write_text("replacement")
                    lock.chmod(0o600)

    def test_waiter_rejects_replacement_before_executing_body(self):
        for replacement in ("directory", "file"):
            with self.subTest(replacement=replacement):
                locks = self.root / ("locks-" + replacement)
                marker = self.root / ("executed-" + replacement)
                code = '''import sys
from pathlib import Path
import operation_coordinator as c
c.lock_directory = lambda: Path(sys.argv[1])
try:
    with c.operation(sys.argv[2], timeout=5):
        Path(sys.argv[3]).touch()
except c.OperationError as error:
    print(error.code, flush=True)
    sys.exit(error.exit_code)
'''
                with patch.object(coordinator, "lock_directory", return_value=locks):
                    with self.assertRaises(coordinator.OperationError):
                        with coordinator.operation(self.sites):
                            lock = next(locks.iterdir())
                            waiter = self.process([sys.executable, "-c", code, str(locks), str(self.sites), str(marker)])
                            # Observe the actual open descriptor in a different process.
                            # It cannot acquire the flock while this context holds it.
                            deadline = time.monotonic() + 6
                            while True:
                                try:
                                    opened = [os.readlink(p) for p in Path(f"/proc/{waiter.pid}/fd").iterdir()]
                                except OSError:
                                    opened = []
                                if str(lock) in opened:
                                    break
                                self.assertIsNone(waiter.poll())
                                self.assertLess(time.monotonic(), deadline)
                                time.sleep(0.01)
                            if replacement == "directory":
                                locks.rename(self.root / "old-lock-directory")
                                locks.mkdir(mode=0o700)
                            else:
                                lock.rename(locks / "old-file")
                                lock.write_text("replacement")
                                lock.chmod(0o600)
                output = waiter.communicate(timeout=8)
                self.assertEqual(waiter.returncode, 73, output)
                self.assertFalse(marker.exists())

    def test_delete_failure_preserves_site_identity_and_certificates(self):
        site = self.site()
        self.deletion_mock(site)
        identity = load_or_create_site_identity(site, create=False)
        certs = self.home / ".docal/proxy/certs"
        certs.mkdir(parents=True)
        cert = certs / "example.localhost.crt"
        cert.write_text("synthetic certificate")
        before = {p.name: p.read_bytes() for p in site.iterdir()}
        result = self.cli("delete", "example", input="example\n", env=dict(self.env, MOCK_DOWN_STATUS="17"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("were preserved", result.stderr)
        self.assertEqual(before, {p.name: p.read_bytes() for p in site.iterdir()})
        self.assertEqual(identity, load_or_create_site_identity(site, create=False))
        self.assertEqual(cert.read_text(), "synthetic certificate")
        self.assertTrue(any(line.endswith("down -v") for line in self.log.read_text().splitlines()))
        self.assertIn("volume ls", self.log.read_text())
        self.assertEqual(self.run_command(self.wrapper()).returncode, 0)

    def test_delete_keeps_explicit_confirmation(self):
        site = self.site()
        result = self.cli("delete", "example", input="wrong\n")
        self.assertEqual(result.returncode, 0)
        self.assertTrue(site.exists())
        self.assertNotIn("compose down", self.log.read_text())

    def test_delete_blocks_create_until_removal_finishes(self):
        site = self.site()
        self.deletion_mock(site)
        process = self.process(["bash", str(SCRIPTS / "docal"), "delete", "example"],
                               env=dict(self.env, MOCK_BLOCK="compose down -v"))
        process.stdin.write("example\n")
        process.stdin.flush()
        self.wait_file(self.ready, process)
        create = self.cli("create", "example")
        self.assertEqual(create.returncode, 75)
        self.assertTrue(site.exists())
        self.release.touch()
        output = process.communicate(timeout=8)
        self.assertEqual(process.returncode, 0, output)
        self.assertFalse(site.exists())

    def test_safe_start_excludes_stop_and_delete(self):
        site = self.site()
        process = self.process(["bash", str(SCRIPTS / "docal"), "start", "example", "--safe"],
                               env=dict(self.env, MOCK_BLOCK="compose ps"))
        self.wait_file(self.ready, process)
        for command in ("stop", "delete"):
            with self.subTest(command=command):
                result = self.cli(command, "example", input="example\n")
                self.assertEqual(result.returncode, 75, result.stderr)
        self.assertTrue(site.exists())
        self.release.touch()
        process.communicate(timeout=8)
        self.assertFalse((site / ".docal-safe-runtime").exists())

    def test_creation_reserves_destination_before_delete_can_check_it(self):
        self.script("git", '''#!/usr/bin/env python3
import os, time
from pathlib import Path
Path(os.environ["MOCK_READY"]).touch()
while not Path(os.environ["MOCK_RELEASE"]).exists():
    time.sleep(0.02)
raise SystemExit(92)  # Offline synthetic clone interruption.
''')
        process = self.process(["bash", str(SCRIPTS / "docal"), "create", "example"])
        self.wait_file(self.ready, process)
        self.assertTrue((self.sites / "example/wordpress").is_dir())
        result = self.cli("delete", "example", input="example\n")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertNotIn("not found", result.stderr)
        self.release.touch()
        process.communicate(timeout=8)
        self.assertNotEqual(process.returncode, 0)
        self.assertNotIn("compose down", self.log.read_text())

    def test_import_to_setup_handoff_blocks_delete_before_reservation(self):
        self.sites.mkdir()
        archive = self.root / "synthetic.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("wp-content/plugins/synthetic/plugin.php", "<?php // synthetic\n")
        dump = self.root / "synthetic.sql"
        dump.write_text("CREATE TABLE wp_options (option_id INT);\n")
        self.script("git", "#!/bin/sh\nexit 92\n")
        process = self.process(["bash", str(SCRIPTS / "docal"), "import", "example",
            "--zip", str(archive), "--db", str(dump)],
            env=dict(self.env, MOCK_BLOCK="container inspect docal-example-db"))
        self.wait_file(self.ready, process)
        self.assertFalse((self.sites / "example").exists())
        result = self.cli("delete", "example", input="example\n")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertNotIn("compose down", self.log.read_text())
        self.release.touch()
        output = process.communicate(timeout=8)
        self.assertNotEqual(process.returncode, 0)
        self.assertNotIn("OPERATION_", "".join(output))  # No self-timeout in Bash/Python/Bash.
        self.assertFalse(list(self.sites.glob(".docal-stage-*")))
        self.assertEqual(self.run_command(self.wrapper()).returncode, 0)

    def test_direct_script_entries_cannot_bypass_lock(self):
        self.hold()
        commands = [
            [sys.executable, str(SCRIPTS / "safe-start.py"), "start", "--site-dir", str(self.sites / "example"), "--proxy-dir", str(self.root / "proxy")],
            [sys.executable, str(SCRIPTS / "safe-start.py"), "stop", "--site-dir", str(self.sites / "example")],
            [sys.executable, str(SCRIPTS / "import-wordpress-zip-sql.py"), "example", "--zip", "missing.zip", "--db", "missing.sql"],
            [sys.executable, str(SCRIPTS / "pull-wordpress-ssh.py"), "example", "--ssh", "test", "--path", "/site"],
            ["bash", str(SCRIPTS / "setup-wordpress.sh"), "--non-interactive", "--skip-docker"],
        ]
        for command in commands:
            with self.subTest(command=command[1]):
                result = self.run_command(command)
                self.assertEqual(result.returncode, 75, result.stderr)
        self.assertFalse(self.sites.exists())
        self.assertFalse(self.log.exists())

    def test_lock_io_errors_are_stable_and_body_errors_are_not_reclassified(self):
        with patch.object(coordinator.os, "fsync", side_effect=OSError("synthetic ENOSPC")):
            with self.assertRaises(coordinator.OperationError) as raised:
                with coordinator.operation(self.sites):
                    self.fail("Failed metadata write accepted")
            self.assertEqual(raised.exception.code, "OPERATION_IO")
            self.assertEqual(raised.exception.exit_code, 74)
        with self.assertRaises(FileNotFoundError):
            with coordinator.operation(self.root / "another"):
                raise FileNotFoundError("operation body")

    def test_all_integrated_mutators_reject_before_preflight(self):
        self.hold()
        commands = [
            (name, "example") for name in ("create", "new", "delete", "remove", "rm", "start", "stop",
                "restart", "rebuild", "fix-rewrites", "rewrites", "exec", "shell", "wp", "cli",
                "replace-url", "ru", "export-db", "edb", "import-db", "idb", "import",
                "import-wpress", "iw", "pull")
        ] + [("start", "example", "--safe"), ("mail", "start"), ("mail", "stop"),
             ("mail", "enable", "example"), ("mail", "disable", "example"), ("proxy", "start"),
             ("proxy", "stop"), ("proxy", "restart"), ("clean-certs",), ("cc",),
             ("config", "set", "default_php", "8.3"), ("install",), ("update",), ("uninstall",)]
        for command in commands:
            with self.subTest(command=command):
                result = self.cli(*command)
                self.assertEqual(result.returncode, 75, result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.home / ".docal").exists())

    def test_reads_do_not_create_config_lock_or_start_docker(self):
        # An invalid descriptor catches any accidental attempt to join a lock.
        env = dict(self.env, DOCAL_OPERATION_FD="99999")
        commands = [("help",), ("version",), ("list", "--json"), ("config", "list"),
                    ("config", "get", "sites_dir"), ("mail", "url"), ("info", "missing"),
                    ("logs", "missing"), ("lint", "missing"), ("tunnel", "help"),
                    ("pull", "example", "--ssh", "synthetic", "--path", "/site", "--dry-run")]
        for command in commands:
            with self.subTest(command=command):
                result = self.cli(*command, env=env)
                self.assertNotIn("OPERATION_", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse((self.home / ".docal").exists())
        self.assertFalse(self.sites.exists())


if __name__ == "__main__":
    unittest.main()
