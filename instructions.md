# Task: build `backer`, an automatic folder backup tool that uses git

`backer` is a CLI tool. The user registers folders and remotes. On a schedule, `backer`
commits changes, syncs with the remote safely, and pushes.

## Before writing code

1. Ask me which OS and language to target. Suggested default: Linux, Python 3.11+,
   standard library plus the system `git`.
2. Show a short plan (modules, config format, milestones) and wait for my approval.

## Commands

| Command | Behavior |
|---|---|
| `backer add <path>` | Track a folder (flow below) |
| `backer delete` | Show a numbered list of entries and remove the chosen one |
| `backer delete <path>` | Remove the entry. If it has several remotes, ask which one, or all |
| `backer delete <path> <remote-name-or-url>` | Stop backing up to that remote |
| `backer list` | Show tracked folders and remotes, or say the list is empty |
| `backer run [<path>] [-m MSG] [--date DATE]` | Back up now (one folder or all) |
| `backer run --due` | Back up only folders whose interval has passed |
| `backer status` | Last run, result and next run for each folder |
| `backer log [<path>]` | Show backup history and errors |
| `backer pause <path>` / `backer resume <path>` | Turn scheduled backups off or on |
| `backer schedule install` / `remove` | Set up or remove the OS timer |

## `add` flow

1. If the directory does not exist, print an error and exit.
2. If it is not a git repo, ask whether to run `git init`. If no, exit.
3. If the repo has remotes, show them as a numbered list. The user picks one or more,
   or adds a new URL.
4. If it has no remotes, ask for a URL. The user may skip this and keep a local-only
   backup (commits, no push).
5. Check that each new remote is reachable and that authentication works without a prompt.
   On failure, explain why and let the user retry, skip or cancel.
6. Reject a duplicate path + remote pair.
7. Ask for the interval (default: 1 hour). With several remotes, ask which one is the
   primary (used for pulling).
8. Warn about likely secrets and large files, and ask for confirmation.

Do all checks and questions first. Change the repo and save the entry only at the end,
so that cancelling leaves nothing behind.

## `run` flow, for each folder

1. Take a lock so that two runs cannot work on the same folder.
2. Skip with a clear status if the folder is missing, HEAD is detached, or a merge,
   rebase or cherry-pick is in progress.
3. Stage and commit if there are changes. Do not create empty commits.
   - Default message: `backup: <ISO 8601 date and time>`.
   - `-m` sets the message. `--date` sets both the author date and the committer date
     (`GIT_COMMITTER_DATE`).
4. Fetch from the primary remote. Then:
   - Local branch only behind: `git merge --ff-only`.
   - Only ahead: push.
   - Diverged, or a fast-forward would overwrite local files: do not merge or rebase.
     Push to `backup/<hostname>` and notify the user. If that push is rejected, use a new
     branch with a timestamp.
5. Push to every selected remote. One failing remote must not stop the others. A rejected
   push to a secondary remote also goes to the backup branch.
6. Save the time and result, and write the log.

## Safety rules

- Never force-push, never run `reset --hard`, never delete user files or `.git`.
- `delete` only stops tracking.
- Never block on a prompt during scheduled runs: set `GIT_TERMINAL_PROMPT=0` and SSH
  `BatchMode=yes`. Add timeouts to network commands.
- Do not commit new files that look like secrets (`.env`, private keys) or files over
  100 MiB unless the user has approved them. Report what was left out.
- Respect `.gitignore`. Detect nested repos and warn about them.
- Do not store passwords or tokens in the config or the logs.
- Call git with argument lists, never by building shell strings.

## Storage

Keep everything in `~/.backer/` (overridable with `BACKER_HOME` for tests):

- `config.toml`: per folder, the absolute path, remotes, primary remote, branch,
  interval, paused flag.
- `state.json`: last run, last result, last error. Write it atomically.
- `backer.log`: rotating log.

## Scheduling

Do not write a daemon. Use the OS scheduler to call `backer run --due` every 5 minutes.
On Linux, use a systemd user service and timer with `OnCalendar=*:0/5` and
`Persistent=true`. Check that SSH authentication works from inside the timer, and tell
the user how to fix it if it does not. Explain `loginctl enable-linger` for running while
logged out.

Notify the user of failures with a desktop notification where available, and always show
them in `backer status`.

## Out of scope for version 1

File watching, `restore`, and a GUI.

## Milestones

1. Config storage, `add`, `list`, `delete`.
2. `run` with commit, sync, push and locking.
3. Scheduler, `status`, `log`, notifications.
4. README with install, usage and troubleshooting.

After each milestone, run the tests and summarize what works before continuing.

## Tests

Use temporary directories and local bare repos as remotes. Never touch my real repos,
config or timers. Cover at least: duplicate entry, cancelled `add`, no changes, offline
remote, diverged history, merge in progress, one of several remotes failing, secret file,
and two runs at the same time.
