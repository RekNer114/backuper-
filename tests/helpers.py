"""Isolated test environment: temporary HOME, BACKER_HOME and git config."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from backer import cli, config  # noqa: E402


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        (self.tmp / "home").mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "XDG_", "SSH_", "DBUS_"))}
        env.update(HOME=str(self.tmp / "home"), BACKER_HOME=str(self.tmp / "backer"),
                   XDG_CONFIG_HOME=str(self.tmp / "home/.config"),
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(self.tmp / "gitconfig"))
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.tmp / "gitconfig").write_text(
            "[user]\n name = Test\n email = test@example.com\n[init]\n defaultBranch = main\n")

    def git(self, cwd, *args, **kw):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, **kw).stdout.strip()

    def bare(self, name="remote"):
        path = self.tmp / f"{name}.git"
        self.git(self.tmp, "init", "-q", "--bare", str(path))
        return path

    def repo(self, name="work", **remotes):
        path = self.tmp / name
        path.mkdir()
        self.git(path, "init", "-q")
        (path / "a.txt").write_text("one\n")
        self.git(path, "add", "a.txt")
        self.git(path, "commit", "-qm", "first")
        for remote, url in remotes.items():
            self.git(path, "remote", "add", remote, str(url))
        return path

    def track(self, path, *names, **kw):
        """Write a config entry directly."""
        remotes = [config.Remote(n, self.git(path, "config", f"remote.{n}.url")) for n in names]
        with config.edit_config() as folders:
            folders.append(config.Folder(str(path), "main", primary=names[0] if names else "", remotes=remotes, **kw))

    def cli(self, *argv, answers=()):
        """Run backer in this process. Returns (exit code, combined output)."""
        replies = iter(answers)
        out = io.StringIO()

        def reply(prompt=""):
            print(prompt)
            answer = next(replies, None)
            if answer is None:
                raise EOFError
            return answer

        with mock.patch("builtins.input", reply), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(map(str, argv)))
        self.assertEqual(list(replies), [], f"unused answers; output:\n{out.getvalue()}")
        return code, out.getvalue()
