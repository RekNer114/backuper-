"""The `add` flow: every check and question first, all changes at the end."""

import os
import re

from . import config, gitops, safety, ui
from .config import BackerError, Folder, Remote


def add(raw_path: str) -> None:
    path = config.normalize(raw_path)
    if not os.path.isdir(path):
        raise BackerError(f"{path} does not exist or is not a directory.")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise BackerError("The folder path is not valid UTF-8, so it cannot be stored in the config.") from None

    existing = config.find(config.load_config(), path)
    is_repo, branch = _check_repo(path)
    if existing:
        print(f"{path} is already tracked. You can add another remote to it.")
        if existing.branch != branch:
            raise BackerError(f"It is tracked on branch {existing.branch}, but {branch} is checked out.")

    chosen, new_names = _pick_remotes(path, is_repo, existing)
    interval = _ask_interval(existing)
    primary = _ask_primary(existing, chosen)
    approved = _review_files(path, is_repo, existing)

    print("\nSummary")
    print(f"  folder:   {path} (branch {branch}{'' if is_repo else ', new repository'})")
    for r in (existing.remotes if existing else []) + chosen:
        print(f"  remote:   {r.name}  {r.url}{'  (primary)' if r.name == primary else ''}")
    if not chosen:
        print("  remote:   none, local commits only")
    print(f"  interval: {interval}")
    if not ui.confirm("Save this?"):
        raise ui.Cancelled

    _apply(Folder(path, branch, interval, False, primary, chosen, approved), is_repo, new_names)
    print(f"Now tracking {path}. Run `backer run` to back it up now, "
          "or `backer schedule install` to do it automatically.")


def _check_repo(path: str) -> tuple[bool, str]:
    is_repo = gitops.is_repo_root(path)
    if is_repo:
        if operation := gitops.operation_in_progress(path):
            raise BackerError(f"A {operation} is in progress in {path}. Finish it first.")
        branch = gitops.current_branch(path)
        if not branch:
            raise BackerError(f"HEAD is detached in {path}. Check out a branch first.")
    else:
        if outer := gitops.enclosing_repo(path):
            print(f"Note: {path} is inside another repository, {outer}.")
        if not ui.confirm(f"{path} is not a git repository. Run `git init` there?"):
            raise ui.Cancelled
        branch = gitops.git(path, "config", "--get", "init.defaultBranch").out.strip() or "main"
    if not gitops.git(path, "var", "GIT_COMMITTER_IDENT").ok:
        raise BackerError("git does not know who you are, so it cannot commit. Run:\n"
                          "  git config --global user.name 'Your Name'\n"
                          "  git config --global user.email 'you@example.com'")
    return is_repo, branch


def _reject_duplicate(remote: Remote, others: list[Remote], path: str) -> None:
    for other in others:
        if other.name == remote.name or gitops.same_url(other.url, remote.url):
            raise BackerError(f"{path} is already backed up to {other.name} ({other.url}).")


def _pick_remotes(path: str, is_repo: bool, existing: Folder | None) -> tuple[list[Remote], set[str]]:
    """Returns the remotes to track and the names that must be created in the repo."""
    tracked = existing.remotes if existing else []
    in_repo = [Remote(n, u) for n, u in gitops.list_remotes(path)] if is_repo else []
    chosen: list[Remote] = []
    new_names: set[str] = set()
    ask_url = not in_repo

    if in_repo:
        print("Remotes in this repository:")
        options = [f"{r.name}  {gitops.clean(r.url)}" for r in in_repo] + ["Add a new URL"]
        for index in ui.choose("Choose one or more numbers", options, many=True):
            if index == len(in_repo):
                ask_url = True
                continue
            remote = in_repo[index]
            if gitops.has_credentials(remote.url):
                raise BackerError(f"The URL of {remote.name} contains a password or token, which backer will not "
                                  "store. Change it to an SSH URL, or use a git credential helper.")
            _reject_duplicate(remote, tracked + chosen, path)
            if _check(path, remote.name, remote.name):
                chosen.append(remote)

    while ask_url:
        url = ui.ask("Remote URL (leave empty to " + ("finish" if chosen or in_repo else "keep local commits only") + ")")
        if not url:
            break
        if url.startswith("-") or any(ord(c) < 32 for c in url):
            print("That is not a valid URL.")
            continue
        if gitops.has_credentials(url):
            print("This URL contains a password or token, which backer will not store. "
                  "Use an SSH URL or a git credential helper.")
            continue
        if os.path.isdir(os.path.expanduser(url)):
            url = config.normalize(url)
        _reject_duplicate(Remote("", url), tracked + chosen, path)
        same = next((r for r in in_repo if gitops.same_url(r.url, url)), None)
        if same:
            print(f"This repository already has that URL as {same.name}, so that remote will be used.")
        remote = same or Remote(_ask_name(in_repo + chosen + tracked), url)
        if _check(path, remote.name if same else url, remote.name):
            chosen.append(remote)
            if not same:
                new_names.add(remote.name)

    if not chosen:
        if existing:
            raise BackerError(f"{path} is already tracked, and no new remote was given.")
        if not ui.confirm("No remote selected. Keep a local-only backup (commits, no push)?"):
            raise ui.Cancelled
    return chosen, new_names


def _ask_name(taken: list[Remote]) -> str:
    names = {r.name for r in taken}
    candidates = ["origin", "backup"] + [f"backup{n}" for n in range(2, 1000)]
    default = next(c for c in candidates if c not in names)
    while True:
        name = ui.ask("Name for this remote", default)
        if name in names:
            print("That name is already used.")
        elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
            return name
        else:
            print("Use letters, digits, '-' and '_'.")


def _check(path: str, target: str, label: str) -> bool:
    """Check a remote. Returns False if the user skips it."""
    while True:
        print(f"Checking {label} ...", flush=True)
        problem = gitops.check_remote(path, target)
        if not problem:
            print("  reachable, and pushing is allowed")
            return True
        print(f"  Failed: {problem}")
        answer = ui.ask("[r]etry, [s]kip this remote or [c]ancel", "r").lower()
        if answer.startswith("s"):
            return False
        if answer.startswith("c"):
            raise ui.Cancelled


def _ask_interval(existing: Folder | None) -> str:
    while True:
        text = ui.ask("Back up every (such as 30m, 1h, 1d)", existing.interval if existing else "1h")
        try:
            config.parse_interval(text)
            return text.replace(" ", "").lower()
        except BackerError as exc:
            print(exc)


def _ask_primary(existing: Folder | None, chosen: list[Remote]) -> str:
    remotes = (existing.remotes if existing else []) + chosen
    if len(remotes) < 2:
        return remotes[0].name if remotes else ""
    names = [r.name for r in remotes]
    current = existing.primary if existing and existing.primary else names[0]
    print("Which remote is the primary one, used for pulling?")
    return names[ui.choose("Primary", names, default=names.index(current))[0]]


def _review_files(path: str, is_repo: bool, existing: Folder | None) -> list[str]:
    """Warn about risky files. Returns the paths the user approved."""
    approved = list(existing.approved) if existing else []
    scan = safety.scan_new(path, is_repo, approved)
    if is_repo and (risks := safety.tracked_risks(path)):
        print("\nWarning: git already tracks these files, so they will continue to be backed up:")
        ui.show_files(f"{f} ({reason})" for f, reason in risks.items())
    if scan.nested:
        print("\nWarning: these folders are separate git repositories and will NOT be backed up:")
        ui.show_files(scan.nested)
        print("  Add them with `backer add` if you want them backed up.")
    if scan.held:
        print("\nWarning: these files need your approval:")
        ui.show_files((f"{f} ({reason})" for f, reason in scan.held.items()), limit=100)
        while True:
            answer = ui.ask("[l]eave them out, [i]nclude them or [c]ancel", "l").lower()
            if answer[0] in "lic":
                break
        if answer[0] == "c":
            raise ui.Cancelled
        if answer[0] == "i":
            for name in scan.held:
                try:
                    name.encode("utf-8")
                    approved.append(name)
                except UnicodeEncodeError:
                    print(f"{name!r} is not valid UTF-8 and will be left out.")
    return approved


def _apply(new: Folder, is_repo: bool, new_names: set[str]) -> None:
    created: list[str] = []
    try:
        with config.edit_config() as folders:
            folder = config.find(folders, new.path)
            if folder:  # check again, now that the config is locked
                for remote in new.remotes:
                    _reject_duplicate(remote, folder.remotes, new.path)
            if not is_repo:
                gitops.must(new.path, "init", "-q", "-b", new.branch)
            for remote in new.remotes:
                if remote.name in new_names:
                    gitops.must(new.path, "remote", "add", "--", remote.name, remote.url)
                    created.append(remote.name)
            if folder:
                folder.remotes += new.remotes
                folder.interval, folder.primary, folder.approved = new.interval, new.primary, new.approved
            else:
                folders.append(new)
    except BaseException:
        for name in created:
            gitops.git(new.path, "remote", "remove", name)
        raise
