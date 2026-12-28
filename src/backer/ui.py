"""Prompts and small output helpers."""

import re


class Cancelled(Exception):
    pass


def ask(question: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        return input(f"{question}{suffix}: ").strip() or default
    except EOFError:
        raise Cancelled from None


def confirm(question: str, default: bool = True) -> bool:
    while True:
        answer = ask(f"{question} [{'Y/n' if default else 'y/N'}]").lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("Please answer y or n.")


def choose(question: str, options: list[str], many: bool = False, default: int | None = None) -> list[int]:
    """Show a numbered list and return the chosen indexes."""
    for number, option in enumerate(options, 1):
        print(f"  {number}) {option}")
    while True:
        parts = re.split(r"[\s,]+", ask(question, str(default + 1) if default is not None else ""))
        if all(p.isascii() and p.isdigit() and 1 <= int(p) <= len(options) for p in parts):
            picked = list(dict.fromkeys(int(p) - 1 for p in parts))
            if many or len(picked) == 1:
                return picked
        print(f"Please enter {'numbers' if many else 'one number'} from 1 to {len(options)}.")


def show_files(items, limit: int = 15) -> None:
    items = list(items)
    for item in items[:limit]:
        print(f"  - {item}")
    if len(items) > limit:
        print(f"  ... and {len(items) - limit} more")
