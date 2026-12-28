"""Storage in BACKER_HOME: config.toml, state.json and lock files."""

import contextlib
import fcntl
import json
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class BackerError(Exception):
    """An expected problem, shown to the user without a traceback."""


@dataclass
class Remote:
    name: str
    url: str


@dataclass
class Folder:
    path: str
    branch: str
    interval: str = "1h"
    paused: bool = False
    primary: str = ""
    remotes: list[Remote] = field(default_factory=list)
    approved: list[str] = field(default_factory=list)


def home() -> Path:
    override = os.environ.get("BACKER_HOME")
    return Path(override).expanduser().absolute() if override else Path.home() / ".backer"


def ensure_home() -> Path:
    path = home()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def normalize(path: str) -> str:
    return str(Path(path).expanduser().resolve())


# --- locks and atomic writes ------------------------------------------------


@contextlib.contextmanager
def lock(name: str, blocking: bool = True):
    """Hold an exclusive lock. Yields False if it is busy and blocking is off."""
    path = ensure_home() / "locks" / f"{name}.lock"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with open(path, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# --- intervals --------------------------------------------------------------

_UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_interval(text: str) -> int:
    """Turn '30m', '1h', '2d' or '1w' into seconds."""
    match = re.fullmatch(r"(\d{1,6})\s*([mhdw])", str(text).strip().lower())
    if not match:
        raise BackerError(f"Invalid interval {text!r}. Use a number and m, h, d or w, such as 30m or 1h.")
    seconds = int(match[1]) * _UNITS[match[2]]
    if seconds < 300:
        raise BackerError("The shortest interval is 5m, because the timer runs every 5 minutes.")
    return seconds


# --- config.toml ------------------------------------------------------------


def _toml(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    # JSON string escapes are valid TOML, except that TOML also forbids a raw DEL.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def dump_config(folders: list[Folder]) -> str:
    lines = ["# Managed by backer. You can edit this file while backer is not running."]
    for f in folders:
        lines += ["", "[[folder]]"]
        for key in ("path", "branch", "interval", "paused", "primary", "approved"):
            lines.append(f"{key} = {_toml(getattr(f, key))}")
        for r in f.remotes:
            lines += ["", "[[folder.remote]]", f"name = {_toml(r.name)}", f"url = {_toml(r.url)}"]
    return "\n".join(lines) + "\n"


def load_config() -> list[Folder]:
    path = home() / "config.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        folders = []
        for item in data.get("folder", []):
            item = dict(item)
            remotes = [Remote(**r) for r in item.pop("remote", [])]
            folder = Folder(**item, remotes=remotes)
            parse_interval(folder.interval)
            if remotes and folder.primary not in [r.name for r in remotes]:
                raise BackerError(f"primary of {folder.path} is not one of its remotes")
            folders.append(folder)
        return folders
    except FileNotFoundError:
        return []
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, TypeError, AttributeError, BackerError) as exc:
        raise BackerError(f"Cannot read {path}: {exc}") from exc


def save_config(folders: list[Folder]) -> None:
    atomic_write(ensure_home() / "config.toml", dump_config(folders))


@contextlib.contextmanager
def edit_config():
    """Load the config, let the caller change the list, then save it."""
    with lock("config"):
        folders = load_config()
        yield folders
        save_config(folders)


def find(folders: list[Folder], path: str) -> Folder | None:
    wanted = {normalize(path), os.path.abspath(os.path.expanduser(path))}
    return next((f for f in folders if f.path in wanted), None)


def require(folders: list[Folder], path: str) -> Folder:
    folder = find(folders, path)
    if folder is None:
        raise BackerError(f"{normalize(path)} is not tracked. See `backer list`.")
    return folder


# --- state.json -------------------------------------------------------------


def load_state() -> dict:
    path = home() / "state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except ValueError:
        pass
    # Unreadable state only costs run history, so keep a copy and start again.
    with contextlib.suppress(OSError):
        os.replace(path, path.with_name("state.json.corrupt"))
    return {}


def set_state(path: str, entry: dict | None) -> None:
    """Replace one folder's state. None removes it."""
    with lock("state"):
        state = load_state()
        if entry is None:
            state.pop(path, None)
        else:
            state[path] = entry
        atomic_write(ensure_home() / "state.json", json.dumps(state, indent=2) + "\n")
