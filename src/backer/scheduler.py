"""The systemd user service and timer that call `backer run --due`."""

import getpass
import os
import subprocess
import sys
from pathlib import Path

from . import config, gitops
from .config import BackerError

SERVICE, TIMER = "backer.service", "backer.timer"


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "systemd" / "user"


def _call(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise BackerError(f"{args[0]} was not found. Scheduling needs systemd.") from None
    except subprocess.TimeoutExpired:
        raise BackerError(f"{args[0]} did not finish within {timeout:g} seconds.") from None


def _systemctl(*args: str) -> None:
    result = _call("systemctl", "--user", *args)
    if result.returncode:
        raise BackerError(f"systemctl --user {' '.join(args)} failed: {result.stderr.strip()}")


def _command(*args: str) -> list[str]:
    # The full interpreter path works without PATH. -P keeps files in the
    # working directory from being imported instead of backer.
    return [sys.executable, "-P", "-m", "backer", *args]


def _environment() -> dict[str, str]:
    env = {}
    if os.environ.get("BACKER_HOME"):
        env["BACKER_HOME"] = str(config.home())
    source = Path(__file__).resolve().parent.parent
    if source.name not in ("site-packages", "dist-packages"):
        env["PYTHONPATH"] = str(source)  # running from a source checkout
    return env


def _quote(text: str, command: bool = False) -> str:
    text = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (text.replace("$", "$$") if command else text) + '"'


def unit_texts() -> dict[str, str]:
    env = "".join(f"Environment={_quote(f'{k}={v}')}\n" for k, v in _environment().items())
    command = " ".join(_quote(part, command=True) for part in _command("run", "--due"))
    return {
        SERVICE: "[Unit]\nDescription=Back up folders with backer\n\n"
                 f"[Service]\nType=oneshot\nNice=10\n{env}ExecStart={command}\n",
        TIMER: "[Unit]\nDescription=Run backer every 5 minutes\n\n"
               "[Timer]\nOnCalendar=*:0/5\nPersistent=true\nAccuracySec=30s\n\n"
               "[Install]\nWantedBy=timers.target\n",
    }


def install() -> bool:
    """Set up the timer and check the remotes from inside systemd."""
    directory = unit_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in unit_texts().items():
        config.atomic_write(directory / name, text)
    _systemctl("daemon-reload")
    _systemctl("enable", TIMER)
    _systemctl("restart", TIMER)  # also applies changes when it was already running
    print("The timer is installed. It checks for due backups every 5 minutes.")
    healthy = _check_from_systemd()
    _explain_linger()
    return healthy


def remove() -> None:
    directory = unit_dir()
    if not any((directory / name).exists() for name in (SERVICE, TIMER)):
        print("The timer is not installed.")
        return
    _systemctl("disable", "--now", TIMER)
    for name in (SERVICE, TIMER):
        (directory / name).unlink(missing_ok=True)
    _systemctl("daemon-reload")
    print("The timer is removed. Your folders are still tracked; `backer run` works as before.")


def is_active() -> bool:
    try:
        return _call("systemctl", "--user", "is-active", "--quiet", TIMER).returncode == 0
    except BackerError:
        return False


def _check_from_systemd() -> bool:
    if not any(f.remotes for f in config.load_config()):
        print("No remotes to check yet. After adding some, run `backer schedule install` again to test them.")
        return True
    print("Checking that the remotes work from inside systemd ...", flush=True)
    settings = [f"--setenv={k}={v}" for k, v in _environment().items()]
    try:
        result = _call("systemd-run", "--user", "--wait", "--pipe", "--collect", "--quiet", *settings,
                       "--", *_command("check-remotes"), timeout=600)
    except BackerError as exc:
        print(f"  The check could not run: {exc}")
        return False
    print(result.stdout.rstrip() or result.stderr.rstrip())
    if result.returncode == 0:
        return True
    print("""
Some remotes do not work from the timer. If they work in your terminal, this is
usually because the timer cannot reach your ssh-agent. To fix it, either
  - share the agent of this session with systemd (needed after each login):
      systemctl --user import-environment SSH_AUTH_SOCK
  - or use a key without a passphrase that may only access the backup
    repository (a deploy key), and select it in ~/.ssh/config.
Then run `backer schedule install` again to repeat this check.""")
    return False


def check_remotes() -> bool:
    """The part that runs inside systemd."""
    healthy = True
    for folder in config.load_config():
        for remote in folder.remotes:
            if not os.path.isdir(folder.path):
                problem = "the folder is missing"
            else:
                problem = gitops.check_remote(folder.path, remote.name)
            healthy = healthy and not problem
            print(f"  {folder.path} -> {remote.name}: {problem or 'ok'}")
    return healthy


def _explain_linger() -> None:
    user = getpass.getuser()
    try:
        enabled = _call("loginctl", "show-user", user, "--property=Linger", "--value").stdout.strip() == "yes"
    except BackerError:
        enabled = False
    if enabled:
        print("Lingering is enabled, so backups also run while you are logged out.")
    else:
        print("Backups run only while you are logged in. To run them while logged out too:\n"
              f"  loginctl enable-linger {user}\n"
              "An ssh-agent that belongs to your desktop session is not available then, "
              "so use a key without a passphrase.")
