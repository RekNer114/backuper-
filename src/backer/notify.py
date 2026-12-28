"""Desktop notifications. Failing to show one is never an error."""

import subprocess


def send(title: str, body: str) -> None:
    try:
        subprocess.run(["notify-send", "--app-name=backer", "--icon=dialog-warning", "--", title, body[:500]],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass
