"""The `run` flow: lock, check, commit, sync and push."""

import hashlib
import os
import re
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import config, gitops, log, safety
from .config import BackerError, Folder, Remote
from .gitops import explain, git, must

# A run may start a little earlier in its 5 minute slot than the previous one did.
DUE_SLACK = 60


@dataclass
class Report:
    result: str = "ok"  # ok, diverged, skipped, error or busy
    done: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    kinds: list[str] = field(default_factory=list)  # stable names, to spot new problems
    branches: dict[str, str] = field(default_factory=dict)  # remote -> backup branch used

    def problem(self, result: str, kind: str, text: str) -> None:
        rank = ["ok", "diverged", "skipped", "error"]
        self.result = max(self.result, result, key=rank.index)
        self.problems.append(text)
        self.kinds.append(kind)

    def warn(self, kind: str, text: str) -> None:
        self.warnings.append(text)
        self.kinds.append(kind)

    def text(self) -> str:
        return "; ".join(self.problems + self.done + self.warnings) or "no changes"


def is_due(folder: Folder, state: dict, now: datetime) -> bool:
    if folder.paused:
        return False
    after = next_run(folder, state)
    if after is None:
        return True
    # A last run in the future means that the clock was changed.
    return now >= after - timedelta(seconds=DUE_SLACK) or last_run(state) > now + timedelta(minutes=5)


def last_run(state: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(state["last_run"]).astimezone()
    except (KeyError, TypeError, ValueError):
        return None


def next_run(folder: Folder, state: dict) -> datetime | None:
    last = last_run(state)
    return last + timedelta(seconds=config.parse_interval(folder.interval)) if last else None


def parse_date(text: str) -> datetime:
    try:
        date = datetime.fromisoformat(text)
        if date.tzinfo is None:
            date = date.astimezone()  # no offset given, so use local time
        if date.timestamp() < 0:
            raise ValueError
        return date
    except (ValueError, OverflowError, OSError):
        raise BackerError(f"Invalid date {text!r}. Use ISO 8601, such as 2026-01-31 or 2026-01-31T18:30.") from None


def run_folder(folder: Folder, message: str | None = None, date: datetime | None = None,
               only_if_due: bool = False) -> tuple[Report, bool] | None:
    """Back up one folder and save the outcome.

    Returns the report and whether it has problems the last run did not have,
    or None if the folder turned out not to be due.
    """
    key = hashlib.sha256(os.fsencode(folder.path)).hexdigest()[:24]
    with config.lock(key, blocking=False) as acquired:
        if not acquired:
            # The other run saves its own result, so leave the state alone.
            report = Report()
            report.result = "busy"
            report.problems.append("another run is already working on this folder")
            return report, False
        previous = config.load_state().get(folder.path, {})
        started = datetime.now().astimezone()
        if only_if_due and not is_due(folder, previous, started):
            return None  # another run finished just before we got the lock
        report = Report()
        try:
            _backup(folder, report, message, date, previous.get("backup_branches", {}))
        except (BackerError, OSError) as exc:
            report.problem("error", "exception", str(exc))
        kinds = sorted(set(report.kinds))
        failed = report.result != "ok"
        config.set_state(folder.path, {
            "last_run": started.isoformat(timespec="seconds"),
            "last_result": report.result,
            "last_message": gitops.clean(report.text()),
            "last_error": gitops.clean("; ".join(report.problems)) if failed else None,
            "last_success": previous.get("last_success") if failed else started.isoformat(timespec="seconds"),
            "warnings": [gitops.clean(w) for w in report.warnings],
            "problem_kinds": kinds,
            "backup_branches": previous.get("backup_branches", {}) | report.branches,
        })
        level = {"ok": "WARN" if report.warnings else "INFO", "error": "ERROR"}.get(report.result, "WARN")
        log.write(level, folder.path, f"{report.result}: {report.text()}")
        is_new = bool(set(kinds) - set(previous.get("problem_kinds", [])))
        return report, is_new


# --- steps ------------------------------------------------------------------


def _backup(folder: Folder, report: Report, message, date, old_branches: dict) -> None:
    if reason := _reason_to_skip(folder):
        report.problem("skipped", f"skipped:{reason}", reason)
        return
    _commit(folder, report, message, date)
    if folder.remotes:
        _sync(folder, report, old_branches)


def _reason_to_skip(folder: Folder) -> str | None:
    path = folder.path
    if not os.path.isdir(path):
        return "the folder is missing"
    if not gitops.is_repo_root(path):
        return "the folder is no longer a git repository"
    if operation := gitops.operation_in_progress(path):
        return f"a {operation} is in progress"
    if must(path, "ls-files", "--unmerged"):
        return "there are unresolved merge conflicts"
    branch = gitops.current_branch(path)
    if branch is None:
        return "HEAD is detached"
    if branch != folder.branch:
        return f"branch {branch} is checked out, but this backup uses {folder.branch}"
    return None


def _commit(folder: Folder, report: Report, message, date) -> None:
    path = folder.path
    # Files the user already staged also need approval if they are new.
    staged = safety.classify(path, safety.staged_new(path), folder.approved)
    if staged.held:
        must(path, "--literal-pathspecs", "reset", "-q", "--", *staged.held)
    scan = safety.classify(path, safety.untracked(path), folder.approved)

    unreadable = _stage(path, ["add", "--update", "--ignore-errors", "--", "."])
    if scan.allowed:
        unreadable += _stage(path, ["--literal-pathspecs", "add", "--ignore-errors",
                                    "--pathspec-from-file=-", "--pathspec-file-nul"], "\0".join(scan.allowed))
    if unreadable:
        report.problem("error", "stage", f"some files could not be added: {gitops.clean(unreadable)}")

    if scan.held:
        listed = ", ".join(f"{f} ({reason})" for f, reason in list(scan.held.items())[:10])
        more = f" and {len(scan.held) - 10} more" if len(scan.held) > 10 else ""
        report.warn("held:" + ",".join(sorted(scan.held)),
                    f"left out until approved: {listed}{more}. To approve, add the path to `approved` "
                    f"for this folder in {config.home() / 'config.toml'}")
    if scan.nested:
        report.warn("nested:" + ",".join(sorted(scan.nested)),
                    f"nested git repositories are not backed up: {', '.join(scan.nested[:10])}")

    diff = git(path, "diff", "--cached", "--quiet")
    if diff.code == 0:
        return
    if diff.code != 1:
        raise BackerError(f"git diff failed: {gitops.clean(diff.err)}")
    for name in must(path, "diff", "--cached", "--name-only", "--no-renames", "--diff-filter=M", "-z").split("\0"):
        if name and (reason := safety.reason_to_hold(path, name)) and reason.startswith("large"):
            report.warn(f"large:{name}", f"{name} is a tracked {reason}, which some servers reject")

    stamp = date or datetime.now().astimezone()
    env = {}
    if date:
        git_date = f"@{int(date.timestamp())} {date.strftime('%z')[:5]}"
        env = {"GIT_AUTHOR_DATE": git_date, "GIT_COMMITTER_DATE": git_date}
    must(path, "commit", "-q", "-m", message or f"backup: {stamp.isoformat(timespec='seconds')}",
         env=env, timeout=600)
    count = len([f for f in must(path, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z",
                                 "HEAD").split("\0") if f])
    report.done.append(f"committed {count} file{'' if count == 1 else 's'}")


def _stage(path: str, args: list[str], stdin: str | None = None) -> str:
    """Stage files. Returns git's message if only some of them could be added."""
    result = git(path, *args, stdin=stdin)
    if result.ok:
        return ""
    if result.code == 1:
        return result.err or "unknown reason"
    raise BackerError(f"git add failed: {gitops.clean(result.err)}")


def _sync(folder: Folder, report: Report, old_branches: dict) -> None:
    path = folder.path
    remotes = sorted(folder.remotes, key=lambda r: r.name != folder.primary)  # primary first
    to_backup_branch = False  # the primary has commits we cannot take over
    for remote in remotes:
        try:
            _check_url(path, remote)
            if remote.name == folder.primary:
                to_backup_branch = _pull(folder, report, remote)
            if not gitops.has_commits(path):
                continue  # an empty folder without any commit
            old = old_branches.get(remote.name)
            if remote.name == folder.primary and to_backup_branch:
                _push_backup_branch(path, report, remote, old, to_backup_branch)
            else:
                _push(folder, report, remote, old)
        except BackerError as exc:
            report.problem("error", f"remote:{remote.name}", f"{remote.name}: {exc}")


def _check_url(path: str, remote: Remote) -> None:
    url = gitops.remote_url(path, remote.name)
    if url is None:
        raise BackerError("this remote no longer exists in the repository")
    if url != remote.url:
        raise BackerError("its URL in the repository differs from the one in backer. If that is intended, "
                          "delete this remote from backer and add it again")


def _pull(folder: Folder, report: Report, remote: Remote) -> str:
    """Fetch and fast-forward. Returns why the backup branch is needed, or ''."""
    path, ref = folder.path, f"refs/heads/{folder.branch}"
    listed = git(path, "ls-remote", "--heads", "--", remote.name, ref,
                 timeout=gitops.CHECK_TIMEOUT, network=True)
    if not listed.ok:
        raise BackerError(f"fetch failed: {explain(listed)}")
    if not listed.out.strip():
        return ""  # the branch is not on the remote yet
    tracking = f"refs/remotes/{remote.name}/{folder.branch}"
    # The '+' only lets our record of the remote follow it. No local branch changes.
    fetched = git(path, "fetch", "-q", "--no-recurse-submodules", "--", remote.name, f"+{ref}:{tracking}",
                  timeout=gitops.NET_TIMEOUT, network=True)
    if not fetched.ok:
        raise BackerError(f"fetch failed: {explain(fetched)}")

    if gitops.has_commits(path):
        ahead, behind = map(int, must(path, "rev-list", "--left-right", "--count", f"HEAD...{tracking}").split())
        if not behind:
            return ""
        if ahead:
            return f"local and remote history have diverged ({ahead} local, {behind} remote commits)"
    # By default a merge silently replaces ignored files, so forbid that too.
    merged = git(path, "merge", "-q", "--ff-only", "--no-autostash", "--no-overwrite-ignore", tracking)
    if not merged.ok:
        return f"new remote commits could not be applied: {gitops.clean(merged.err or merged.out)}"
    report.done.append(f"fast-forwarded from {remote.name}")
    return ""


def _try_push(path: str, remote: Remote, branch: str) -> str:
    """Push HEAD to a branch, never forced. Returns 'pushed', 'same' or 'rejected: <why>'."""
    result = git(path, "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no", "--",
                 remote.name, f"HEAD:refs/heads/{branch}", timeout=gitops.NET_TIMEOUT, network=True)
    if result.ok:
        return "same" if re.search(r"^=\t", result.out, re.MULTILINE) else "pushed"
    if rejected := re.search(r"^!\t[^\t]*\t(.*)", result.out, re.MULTILINE):
        return f"rejected: {rejected[1]}"
    raise BackerError(f"push failed: {explain(result)}")


def _push(folder: Folder, report: Report, remote: Remote, old: str | None) -> None:
    outcome = _try_push(folder.path, remote, folder.branch)
    if outcome == "pushed":
        report.done.append(f"pushed to {remote.name}")
    elif outcome != "same":
        _push_backup_branch(folder.path, report, remote, old, f"push to {folder.branch} was {outcome}")


def _push_backup_branch(path: str, report: Report, remote: Remote, old: str | None, why: str) -> None:
    host = re.sub(r"[^A-Za-z0-9_-]+", "-", socket.gethostname()).strip("-") or "unknown-host"
    base = f"backup/{host}"
    fresh = f"{base}-{datetime.now():%Y%m%dT%H%M%S}"
    # Reuse the branch from the last run, so that a lasting conflict does not
    # create another branch every hour.
    for branch in dict.fromkeys(b for b in (base, old, fresh) if b):
        outcome = _try_push(path, remote, branch)
        if not outcome.startswith("rejected"):
            report.branches[remote.name] = branch
            report.problem("diverged", f"diverged:{remote.name}",
                           f"{remote.name}: {why}. Your commits are safe on its branch {branch}; "
                           "merge the histories by hand")
            return
    raise BackerError(f"{why}, and the backup branch was {outcome}")
