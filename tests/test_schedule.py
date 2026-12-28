import os
import subprocess
from unittest import mock

from test_run import RunCase

from backer import config, log, scheduler


class ScheduleTest(RunCase):
    """Fake systemctl, systemd-run and loginctl replace the real ones."""

    def setUp(self):
        super().setUp()
        self.calls = self.tmp / "calls"
        fake = self.tmp / "bin"
        fake.mkdir()
        for name in ("systemctl", "loginctl", "notify-send", "systemd-run"):
            body = f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\n'
            if name == "systemd-run":  # run what follows "--", like the real one
                body += ('while [ "$1" != -- ]; do case "$1" in --setenv=*) export "${1#--setenv=}";; esac; '
                         'shift; done; shift; exec "$@"\n')
            (fake / name).write_text(body)
            (fake / name).chmod(0o755)
        patcher = mock.patch.dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}")
        patcher.start()
        self.addCleanup(patcher.stop)

    def called(self, name):
        lines = self.calls.read_text().splitlines() if self.calls.exists() else []
        return [line for line in lines if line.startswith(name)]

    def test_install_and_remove(self):
        self.track(self.work, "origin")
        code, out = self.cli("schedule", "install")
        self.assertEqual(code, 0, out)
        self.assertIn("origin: ok", out)
        self.assertIn("enable-linger", out)
        units = scheduler.unit_dir()
        self.assertTrue(units.is_relative_to(self.tmp))
        timer = (units / "backer.timer").read_text()
        self.assertIn("OnCalendar=*:0/5", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn('"run" "--due"', (units / "backer.service").read_text())
        self.assertEqual(self.cli("schedule", "remove")[0], 0)
        self.assertEqual(list(units.iterdir()), [])
        self.assertIn("not installed", self.cli("schedule", "remove")[1])

    def test_install_reports_broken_remote_with_a_fix(self):
        self.track(self.work, "origin")
        self.remote.rename(self.tmp / "away")
        code, out = self.cli("schedule", "install")
        self.assertEqual(code, 1)
        self.assertIn("import-environment SSH_AUTH_SOCK", out)

    def test_units_quote_special_characters(self):
        with mock.patch.dict(os.environ, BACKER_HOME='/tmp/100% "x" $y'):
            self.assertIn(r'"BACKER_HOME=/tmp/100%% \"x\" $y"', scheduler.unit_texts()["backer.service"])

    def test_notifies_once_per_problem(self):
        self.track(self.work, "origin")
        self.remote.rename(self.tmp / "away")

        def due_run():
            state = config.load_state().get(str(self.work))
            if state:
                config.set_state(str(self.work), state | {"last_run": "2020-01-01T00:00:00+00:00"})
            self.cli("run", "--due")
            return len(self.called("notify-send"))

        self.assertEqual([due_run(), due_run()], [1, 1])
        (self.tmp / "away").rename(self.remote)
        self.assertEqual(due_run(), 1)
        self.remote.rename(self.tmp / "away")
        self.assertEqual(due_run(), 2)

    def test_missing_notify_send_is_harmless(self):
        self.track(self.work, "origin")
        self.remote.rename(self.tmp / "away")
        with mock.patch("backer.notify.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(self.cli("run", "--due")[0], 1)

    def test_status_log_pause_resume(self):
        self.assertIn("No folders", self.cli("status")[1])
        self.track(self.work, "origin")
        self.assertIn("never", self.cli("status")[1])
        self.remote.rename(self.tmp / "away")
        self.cli("run")
        out = self.cli("status")[1]
        self.assertIn("error: origin: fetch failed", out)
        self.assertIn("last good backup: never", out)
        self.assertRegex(out, r"next run: \d{4}-")
        self.assertIn("ERROR", self.cli("log", self.work)[1])
        self.assertIn("no history", self.cli("log", self.tmp)[1])
        self.assertEqual(self.cli("pause", self.work)[0], 0)
        self.assertIn("next run: paused", self.cli("status")[1])
        self.assertEqual(self.cli("run", "--due"), (0, ""))
        self.assertEqual(self.cli("resume", self.work)[0], 0)
        self.assertFalse(config.load_config()[0].paused)

    def test_log_rotates(self):
        with mock.patch.object(log, "MAX_BYTES", 300):
            for number in range(20):
                log.write("INFO", "/x", f"entry {number}\nhttps://me:pw@host/")
        entries = log.read("/x")
        self.assertGreater(len(list(config.home().glob("backer.log*"))), 2)
        self.assertEqual(entries[-1][3], "entry 19 | https://***@host/")


class RealUnitTest(RunCase):
    def test_systemd_accepts_the_units(self):
        """Only checks the syntax. Nothing is installed."""
        paths = []
        for name, text in scheduler.unit_texts().items():
            paths.append(self.tmp / name)
            paths[-1].write_text(text)
        try:
            result = subprocess.run(["systemd-analyze", "--user", "verify", *map(str, paths)],
                                    capture_output=True, text=True)
        except FileNotFoundError:
            self.skipTest("systemd-analyze is not available")
        self.assertNotIn("backer", result.stderr)


del RunCase
