"""Command line: arguments, simple commands and error handling."""

import argparse
import sys
from datetime import datetime

from . import add, config, gitops, log, notify, runner, scheduler, ui
from .config import BackerError, Folder


def cmd_add(args) -> int:
    add.add(args.path)
    return 0


def cmd_list(args) -> int:
    folders = config.load_config()
    if not folders:
        print("No folders are tracked. Add one with `backer add <path>`.")
    for f in folders:
        print(f"{f.path}  (branch {f.branch}, every {f.interval}{', paused' if f.paused else ''})")
        for r in f.remotes:
            print(f"    {r.name}  {r.url}{'  (primary)' if r.name == f.primary else ''}")
        if not f.remotes:
            print("    local only, no remote")
    return 0


def cmd_delete(args) -> int:
    folders = config.load_config()
    if args.path is None:
        if not folders:
            print("No folders are tracked.")
            return 0
        labels = [f"{f.path}  ({', '.join(r.name for r in f.remotes) or 'local only'})" for f in folders]
        folder = folders[ui.choose("Remove which entry", labels)[0]]
    else:
        folder = config.require(folders, args.path)

    names = [r.name for r in folder.remotes]
    if args.remote:
        remove = next((r.name for r in folder.remotes
                       if r.name == args.remote or gitops.same_url(r.url, args.remote)), None)
        if remove is None:
            raise BackerError(f"{folder.path} is not backed up to {gitops.clean(args.remote)}.")
    elif len(names) > 1:
        options = [f"{r.name}  {r.url}" for r in folder.remotes] + ["All, stop tracking the folder"]
        index = ui.choose("Remove which remote", options)[0]
        remove = names[index] if index < len(names) else None
    else:
        remove = None

    primary = folder.primary
    if remove:
        left = [n for n in names if n != remove]
        if primary == remove:
            primary = left[0] if left else ""
            if len(left) > 1:
                print(f"{remove} was the primary remote. Which one replaces it?")
                primary = left[ui.choose("Primary", left)[0]]

    with config.edit_config() as current:
        entry = config.require(current, folder.path)
        if remove:
            entry.remotes = [r for r in entry.remotes if r.name != remove]
            entry.primary = primary
        else:
            current.remove(entry)
    if remove is None:
        config.set_state(folder.path, None)
        print(f"Stopped tracking {folder.path}. Its files and git history were not changed.")
    else:
        print(f"Stopped backing up {folder.path} to {remove}.")
        if len(names) == 1:
            print(f"It is now a local-only backup. To stop tracking it: backer delete {folder.path}")
    return 0


def cmd_run(args) -> int:
    if args.message is not None and not args.message.strip():
        raise BackerError("The commit message is empty.")
    date = runner.parse_date(args.date) if args.date else None
    folders = config.load_config()
    if args.path:
        folders = [config.require(folders, args.path)]
    elif not folders:
        print("No folders are tracked. Add one with `backer add <path>`.")
    if args.due:
        state, now = config.load_state(), datetime.now().astimezone()
        folders = [f for f in folders if runner.is_due(f, state.get(f.path, {}), now)]

    code = 0
    for folder in folders:
        outcome = runner.run_folder(folder, args.message, date, only_if_due=args.due)
        if outcome is None:
            continue
        report, is_new = outcome
        print(f"{folder.path}: {report.result}")
        for line in report.problems + report.done + report.warnings or ["no changes"]:
            print(f"    {line}")
        if report.result != "ok":
            code = 1
        # Scheduled runs have no terminal. Notify once per problem, not every hour.
        if args.due and is_new:
            notify.send(f"Backup of {folder.path}: {report.result}", "\n".join(report.problems + report.warnings))
    return code


def cmd_status(args) -> int:
    folders, state = config.load_config(), config.load_state()
    if not folders:
        print("No folders are tracked. Add one with `backer add <path>`.")
        return 0
    active = scheduler.is_active()
    now = datetime.now().astimezone()
    for f in folders:
        entry = state.get(f.path, {})
        last, upcoming = runner.last_run(entry), runner.next_run(f, entry)
        if f.paused:
            following = "paused"
        elif not active:
            following = "not scheduled"
        elif upcoming is None or upcoming <= now:
            following = "within 5 minutes"
        else:
            following = _time(upcoming)
        print(f.path)
        print(f"    last run: {_time(last) if last else 'never'}")
        if last:
            print(f"    result:   {entry.get('last_result')}: {entry.get('last_message')}")
            if entry.get("last_error"):
                good = entry.get("last_success")
                print(f"    last good backup: {_time(datetime.fromisoformat(good)) if good else 'never'}")
        print(f"    next run: {following}")
    if not active:
        print("\nThe timer is not running. Set it up with `backer schedule install`.")
    return 0


def _time(value: datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def cmd_log(args) -> int:
    folder = None
    if args.path:
        # History stays readable after a folder is no longer tracked.
        found = config.find(config.load_config(), args.path)
        folder = found.path if found else config.normalize(args.path)
    entries = log.read(folder)
    if not entries:
        print("The log is empty." if folder is None else f"There is no history for {folder}.")
    for when, level, path, message in entries[-args.lines:]:
        print(f"{when}  {level:<5}  {path}  {message}")
    return 0


def _set_paused(path: str, paused: bool) -> int:
    with config.edit_config() as folders:
        folder = config.require(folders, path)
        folder.paused = paused
    print(f"Scheduled backups of {folder.path} are {'paused' if paused else 'on'}."
          + (" `backer run` still backs it up." if paused else ""))
    return 0


def cmd_pause(args) -> int:
    return _set_paused(args.path, True)


def cmd_resume(args) -> int:
    return _set_paused(args.path, False)


def cmd_schedule(args) -> int:
    if args.action == "install":
        return 0 if scheduler.install() else 1
    scheduler.remove()
    return 0


def cmd_check_remotes(args) -> int:
    return 0 if scheduler.check_remotes() else 1


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise ValueError
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="backer", description="Automatic folder backups using git.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    def command(name, func, help_text):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func)
        return p

    command("add", cmd_add, "Track a folder").add_argument("path")
    p = command("delete", cmd_delete, "Stop tracking a folder or one of its remotes")
    p.add_argument("path", nargs="?")
    p.add_argument("remote", nargs="?", help="remote name or URL")
    command("list", cmd_list, "Show tracked folders and remotes")
    p = command("run", cmd_run, "Back up now")
    p.add_argument("path", nargs="?", help="only this folder")
    p.add_argument("-m", dest="message", metavar="MSG", help="commit message")
    p.add_argument("--date", help="author and committer date, ISO 8601")
    p.add_argument("--due", action="store_true", help="only folders whose interval has passed")
    command("status", cmd_status, "Show the last run, result and next run of each folder")
    p = command("log", cmd_log, "Show backup history and errors")
    p.add_argument("path", nargs="?", help="only this folder")
    p.add_argument("-n", dest="lines", type=positive, default=50, help="number of lines (default: 50)")
    command("pause", cmd_pause, "Turn off scheduled backups of a folder").add_argument("path")
    command("resume", cmd_resume, "Turn scheduled backups back on").add_argument("path")
    command("schedule", cmd_schedule, "Set up or remove the systemd timer").add_argument(
        "action", choices=["install", "remove"])
    command("check-remotes", cmd_check_remotes, "Check that every remote can be reached and pushed to")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ui.Cancelled, KeyboardInterrupt):
        print("\nCancelled.", file=sys.stderr)
        return 1
    except (BackerError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def entry() -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")  # file names may not be valid UTF-8
    sys.exit(main())
