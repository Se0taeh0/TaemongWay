"""Terminal presentation shared by the setup steps."""
import os
import sys


class Back(Exception):
    """Return to the previous interactive step."""


def heading(text):
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb":
        text = f"\033[1;36m{text}\033[0m"
    print("\n" + text)


def step(number, title):
    bar = "● " * number + "○ " * (3 - number)
    heading(f"{bar} [{number}/3] {title}")
