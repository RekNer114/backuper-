# backer

Automatic folder backups using git. You register folders and remotes. On a schedule, `backer`
commits changes, syncs with the remote without risking your files, and pushes.

It never force-pushes, never resets, and never deletes your files or `.git`.

## Install

Requires Linux, Python 3.11 or newer, and git 2.28 or newer. Scheduling needs systemd.
Desktop notifications use `notify-send` if it is installed.

```sh
pipx install .
```

To try it without installing: `PYTHONPATH=src python3 -m backer --help`.

## Quick start

```sh
backer add ~/notes          # asks for remotes, interval and approvals
backer run                  # back up now
backer schedule install     # back up automatically from now on
backer status
```

## Commands

| Command | What it does |
|---|---|
| `backer add <path>` | Track a folder, or add a remote to a tracked one |
| `backer delete [<path> [<remote>]]` | Stop tracking a folder or one remote. Files and history stay |
| `backer list` | Show tracked folders and remotes |
| `backer run [<path>] [-m MSG] [--date DATE]` | Back up now, including paused folders |
| `backer run --due` | Back up folders whose interval has passed (used by the timer) |
| `backer status` | Last run, result and next run |
| `backer log [<path>] [-n N]` | History and errors |
| `backer pause <path>` / `resume <path>` | Turn scheduled backups off or on |
| `backer schedule install` / `remove` | Set up or remove the systemd timer |
| `backer check-remotes` | Check that every remote can be reached and pushed to |

Intervals look like `30m`, `1h`, `1d` or `1w`. The shortest is `5m`.
`--date` takes ISO 8601, such as `2026-01-31T18:30`.

## Results

| Result | Meaning |
|---|---|
| `ok` | Everything is committed and pushed. Files left out are listed |
| `diverged` | Your commits are safe on a `backup/<hostname>` branch, but you need to merge by hand |
| `skipped` | Nothing was done: folder missing, detached HEAD, other branch, or an unfinished merge or rebase |
| `error` | Something failed, such as one remote. Other remotes were still tried |
| `busy` | Another run is working on the folder |

A failed run is tried again after the normal interval. Scheduled runs notify you when a
problem first appears, not each time it repeats.

## Files that are left out

- Everything in `.gitignore`.
- New files that look like secrets (`.env`, private keys and similar) or are over 100 MiB, until
  you approve them. `add` asks. For files that appear later, add the path, relative to the folder,
  to `approved` in `config.toml`:

  ```toml
  approved = ["certs/dev.pem"]
  ```

- Nested git repositories. Track them separately with `backer add`.

Secret detection uses file names and private key headers. It does not find passwords inside
ordinary files, and it does not remove secrets that are already in the git history. Files that
git already tracks continue to be backed up.

## Storage

Everything is in `~/.backer/`, or in `BACKER_HOME` if set: `config.toml`, `state.json`,
`backer.log` (rotated) and `locks/`. Passwords and tokens are never stored; URLs that contain
them are rejected.

## Troubleshooting

**It works in the terminal but not from the timer.** The timer usually cannot reach your
ssh-agent, and it can never ask for a passphrase. Run
`systemctl --user import-environment SSH_AUTH_SOCK` (needed after each login), or use a key without
a passphrase that can only access the backup repository. Run `backer schedule install` again
to repeat the check.

**Backups stop when I log out.** Run `loginctl enable-linger $USER`. The agent of your desktop
session is not available while logged out, so use a key without a passphrase.

**HTTPS remotes ask for a login.** Set up a git credential helper, or use an SSH URL.

**"Host key verification failed".** Run `ssh <host>` once and accept the key.

**The result is `diverged`.** Another computer pushed commits you do not have. In the folder, run
`git fetch` and `git merge origin/main` (use your remote and branch), then `backer run`. You can
delete the `backup/...` branch on the remote afterwards.

**Commits fail or time out because of signing.** If `commit.gpgSign` is on, the key must work
without a prompt. To turn it off for one folder: `git config commit.gpgSign false`.

**A remote's URL changed.** `backer` refuses to push to a URL you did not choose. Remove the remote
with `backer delete <path> <remote>` and add it again.

**See what the timer did.** `backer log`, `systemctl --user list-timers backer.timer` and
`journalctl --user -u backer.service`.

## Uninstall

```sh
backer schedule remove
pipx uninstall backer
```

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests use temporary folders and local bare repositories, and a fake `systemctl`.
