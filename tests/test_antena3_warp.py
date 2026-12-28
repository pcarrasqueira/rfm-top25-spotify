"""Lifecycle tests with fake executables; no privileged, network or WARP operations."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/antena3-warp.sh"


class WarpLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "commands"
        self.env = {**os.environ,
                    "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                    "RUNNER_OS": "Linux", "RUNNER_TEMP": str(self.root),
                    "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                    "FAKE_LOG": str(self.log), "FAKE_FAIL": ""}
        self.fake("sudo", """printf 'sudo %s\\n' "$*" >>"$FAKE_LOG"
cat >/dev/null
""")
        self.fake("curl", """printf 'curl %s\\n' "$*" >>"$FAKE_LOG"
case "$*" in
  *pkg.cloudflareclient.com*) echo key ;;
  *socks5h*) if [[ "$FAKE_FAIL" == trace ]]; then echo warp=off; else echo warp=on; fi ;;
  *) echo warp=off ;;
esac
""")
        self.fake("warp-cli", """printf 'warp-cli %s\\n' "$*" >>"$FAKE_LOG"
case "$*" in
  --version) echo fake-version ;;
  *"mode --help"*) echo proxy ;;
  *"registration new"*) [[ "$FAKE_FAIL" != registration ]] ;;
  *"registration delete"*) [[ "$FAKE_FAIL" != cleanup ]] ;;
  *status) echo Connected ;;
  *"mode proxy"*) [[ "$FAKE_FAIL" != mode ]] ;;
  *connect*) [[ "$FAKE_FAIL" != connect ]] ;;
esac
""")

    def fake(self, name, body):
        path = self.bin / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)
        path.chmod(0o700)

    def invoke(self, action, failure="", **extra):
        return subprocess.run(
            ["bash", str(SCRIPT), action], env={**self.env, "FAKE_FAIL": failure, **extra},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)

    def test_ephemeral_start_then_stop_cleans_registration(self):
        started = self.invoke("start")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertIn("warp=on", started.stdout)
        self.assertIn("warp=off", started.stdout)
        stopped = self.invoke("stop")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        commands = self.log.read_text()
        self.assertEqual(commands.count("registration new"), 1)
        self.assertEqual(commands.count("registration delete"), 1)
        self.assertIn("systemctl stop warp-svc", commands)
        self.assertFalse((self.root / "antena3-warp").exists())

    def test_error_paths_cleanup_without_retry(self):
        for failure in ("registration", "mode", "connect", "trace"):
            with self.subTest(failure=failure):
                started = self.invoke("start", failure)
                self.assertNotEqual(started.returncode, 0)
                commands = self.log.read_text()
                self.assertEqual(commands.count("registration new"), 1)
                self.assertEqual(commands.count("registration delete"), 1)
                self.assertIn("systemctl stop warp-svc", commands)
                self.assertFalse((self.root / "antena3-warp").exists())
                self.log.unlink()

    def test_stop_reports_registration_cleanup_failure(self):
        self.assertEqual(self.invoke("start").returncode, 0)
        stopped = self.invoke("stop", "cleanup")
        self.assertNotEqual(stopped.returncode, 0)
        self.assertIn("Could not confirm removal", stopped.stdout)
        self.assertTrue((self.root / "antena3-warp/registration-attempted").exists())
        self.assertEqual(self.invoke("stop").returncode, 0)

    def test_refuses_non_hosted_runner_without_operations(self):
        started = self.invoke("start", RUNNER_ENVIRONMENT="self-hosted")
        self.assertNotEqual(started.returncode, 0)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
