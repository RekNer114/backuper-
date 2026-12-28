"""Running git without a shell, without prompts and with timeouts."""

import os
import re
import shlex
import signal
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .config import BackerError

CHECK_TIMEOUT = 60  # contacting a remote without moving data
NET_TIMEOUT = 3600  # fetch and push; stalled connections end much earlier
LOCAL_TIMEOUT = 1800

# Variables that would point git at another repository, for example when
# backer is started from a git hook.
_REPO_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "LANGUAGE",
)


@dataclass
class Result:
    code: int
    out: str
    err: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0


class GitError(BackerError):
    pass


def _execute(args: list[str], cwd, env: dict, stdin: str | None, timeout: float) -> Result:
    # A new session detaches git and ssh from the terminal, so they cannot prompt,
    # and lets a timeout stop the whole process group.
    try:
        proc = subprocess.Popen(
            args, cwd=cwd, env=env, start_new_session=True,
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise GitError(f"Cannot run {args[0]}: {exc}") from exc
    data = None if stdin is None else os.fsencode(stdin)
    timed_out = False
    try:
        out, err = proc.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        out, err = _stop(proc)
    except BaseException:
        _stop(proc)
        raise
    result = Result(proc.returncode, os.fsdecode(out), os.fsdecode(err), timed_out)
    if timed_out:
        result.code = result.code or 124
        result.err = f"timed out after {timeout:g} seconds\n{result.err}"
    return result


def _stop(proc) -> tuple[bytes, bytes]:
    # SIGTERM first: git then removes its own lock files.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            return proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            continue
    return b"", b""


def _base_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _REPO_VARS}
    env.update(
        LC_ALL="C.UTF-8",
        GIT_TERMINAL_PROMPT="0",
        GIT_ASKPASS="",  # an empty value also disables core.askPass and SSH_ASKPASS
        SSH_ASKPASS_REQUIRE="never",
        GCM_INTERACTIVE="never",
        GIT_HTTP_LOW_SPEED_LIMIT="100",
        GIT_HTTP_LOW_SPEED_TIME="60",
    )
    return env


def git(cwd, *args: str, stdin: str | None = None, timeout: float = LOCAL_TIMEOUT,
        env: dict | None = None, network: bool = False) -> Result:
    """Run git in cwd and return the result, whatever the exit code."""
    full_env = _base_env() | (env or {})
    if network:
        full_env["GIT_SSH_COMMAND"] = _ssh_command(cwd, full_env)
    return _execute(["git", *args], cwd, full_env, stdin, timeout)


def must(cwd, *args: str, **kwargs) -> str:
    """Run git and return its output. Raise GitError if it fails."""
    result = git(cwd, *args, **kwargs)
    if not result.ok:
        raise GitError(f"git {args[0]} failed: {clean(result.err or result.out)}")
    return result.out


def _ssh_command(cwd, env: dict) -> str:
    # GIT_SSH_COMMAND is a shell string by definition. Keep the user's own command
    # and add options that stop ssh from prompting or hanging.
    base = env.get("GIT_SSH_COMMAND")
    if not base and env.get("GIT_SSH"):
        base = shlex.quote(env["GIT_SSH"])
    if not base:
        base = _execute(["git", "config", "--get", "core.sshCommand"], cwd, env, None, 30).out.strip()
    return (f"{base or 'ssh'} -o BatchMode=yes -o ConnectTimeout=20 "
            "-o ServerAliveInterval=15 -o ServerAliveCountMax=4")


def clean(text: str) -> str:
    """Remove credentials from git output and put it on one line."""
    text = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1***@", text)
    lines = [line.strip() for line in text.splitlines()]
    return " | ".join(line for line in lines if line) or "no details from git"


def explain(result: Result) -> str:
    """Say in plain words why a remote operation failed."""
    err = result.err
    hints = [
        (r"timed out|timeout", "the connection timed out"),
        (r"Could not resolve host|Name or service not known|Temporary failure in name",
         "the host name could not be resolved; you may be offline"),
        (r"Host key verification failed",
         "the SSH host key is not trusted yet; run `ssh <host>` once to accept it"),
        (r"Permission denied \(|Too many authentication failures",
         "SSH authentication failed; the key must be in ssh-agent or have no passphrase"),
        (r"terminal prompts disabled|could not read (Username|Password)|Authentication failed",
         "the server wants a login; set up a git credential helper or use an SSH URL"),
        (r"403|Permission to .* denied|write access|read-only",
         "the server refused access; check that this account may push"),
        (r"Connection refused|No route to host|Network is unreachable|Couldn't connect",
         "the server cannot be reached"),
        (r"not found|does not appear to be a git repository|does not exist|Could not read from remote",
         "no repository was found at this address"),
    ]
    for pattern, hint in hints:
        if re.search(pattern, err, re.IGNORECASE):
            return f"{hint} ({clean(err)})"
    return clean(err)


# --- repository facts -------------------------------------------------------


def is_repo_root(path: str) -> bool:
    """True if path is the top of a git work tree. Raises if git cannot use it."""
    result = git(path, "rev-parse", "--show-toplevel")
    if result.ok:
        return os.path.realpath(result.out.rstrip("\n")) == os.path.realpath(path)
    if os.path.lexists(os.path.join(path, ".git")) or "dubious ownership" in result.err:
        raise GitError(f"git cannot use the repository in {path}: {clean(result.err)}")
    if git(path, "rev-parse", "--is-bare-repository").out.strip() == "true":
        raise GitError(f"{path} is a bare repository or a .git directory, which has no files to back up.")
    return False


def enclosing_repo(path: str) -> str | None:
    result = git(path, "rev-parse", "--show-toplevel")
    return result.out.rstrip("\n") if result.ok else None


def current_branch(path: str) -> str | None:
    """The checked-out branch, or None if HEAD is detached."""
    result = git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    return result.out.strip() if result.ok else None


def has_commits(path: str) -> bool:
    return git(path, "rev-parse", "--verify", "--quiet", "HEAD").ok


def operation_in_progress(path: str) -> str | None:
    git_dir = Path(must(path, "rev-parse", "--absolute-git-dir").rstrip("\n"))
    for marker, name in (
        ("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"),
        ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"),
        ("sequencer", "cherry-pick or revert"), ("BISECT_LOG", "bisect"),
    ):
        if (git_dir / marker).exists():
            return name
    return None


def remote_url(path: str, name: str) -> str | None:
    result = git(path, "config", "--get-all", f"remote.{name}.url")
    return result.out.splitlines()[0] if result.ok and result.out.strip() else None


def list_remotes(path: str) -> list[tuple[str, str]]:
    names = must(path, "remote").splitlines()
    return [(n, url) for n in names if (url := remote_url(path, n))]


# --- URLs -------------------------------------------------------------------


def has_credentials(url: str) -> bool:
    """True if the URL holds a password or something that looks like a token."""
    if "://" not in url:
        return False
    try:
        parts = urlsplit(url)
        user, password = parts.username or "", parts.password
    except ValueError:
        return True
    if password:
        return True
    return parts.scheme in ("http", "https") and (
        len(user) >= 20 or user.startswith(("ghp_", "gho_", "github_pat_", "glpat-")))


def same_url(a: str, b: str) -> bool:
    return _canonical(a) == _canonical(b)


def _canonical(url: str) -> str:
    url = url.strip()
    if url.startswith("file://"):
        url = url[len("file://"):]
    if "://" in url:
        parts = urlsplit(url)
        host = parts.netloc.rsplit("@", 1)[-1].lower()
        kind = "ssh" if parts.scheme in ("ssh", "git+ssh") else parts.scheme
        text = f"{kind}://{host}/{parts.path.lstrip('/')}"
    elif match := re.match(r"(?:[^@/:]+@)?([^/:]+):(?!/)(.+)", url):
        text = f"ssh://{match[1].lower()}/{match[2]}"
    else:
        text = os.path.abspath(url)
    return text.rstrip("/").removesuffix(".git")


# --- remote checks ----------------------------------------------------------


@contextmanager
def scratch_repo():
    """A throwaway repository, for questions about a folder that has none yet."""
    with tempfile.TemporaryDirectory(prefix="backer-") as tmp:
        must(tmp, "init", "-q")
        yield tmp


def check_remote(path: str, target: str) -> str | None:
    """Check that target can be read and pushed to. Returns an explanation, or None."""
    if os.path.isdir(path) and enclosing_repo(path) and has_commits(path):
        return _check_from(path, target)
    with scratch_repo() as tmp:
        ident = {"GIT_AUTHOR_NAME": "backer", "GIT_AUTHOR_EMAIL": "backer@localhost",
                 "GIT_COMMITTER_NAME": "backer", "GIT_COMMITTER_EMAIL": "backer@localhost"}
        must(tmp, "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
             "commit", "-q", "--allow-empty", "-m", "check", env=ident)
        # A remote name means nothing in the scratch repository, so use its URL.
        return _check_from(tmp, remote_url(path, target) or target)


def _check_from(cwd: str, target: str) -> str | None:
    result = git(cwd, "ls-remote", "--heads", "--", target, timeout=CHECK_TIMEOUT, network=True)
    if not result.ok:
        return explain(result)
    # Reading may be public, so also log in for a push. A dry run sends nothing.
    result = git(cwd, "push", "--dry-run", "--no-verify", "--no-follow-tags", "--recurse-submodules=no",
                 "--", target, "HEAD:refs/heads/backer-access-check", timeout=CHECK_TIMEOUT, network=True)
    return None if result.ok else f"it can be read but not pushed to: {explain(result)}"
