"""Terminal output helpers with a small, consistent Hydra visual identity."""
from __future__ import annotations

import os
import shutil
import sys
from typing import Iterable, Sequence

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[38;5;51m"
VIOLET = "\033[38;5;141m"
GREEN = "\033[38;5;114m"
YELLOW = "\033[38;5;221m"
RED = "\033[38;5;203m"
BLUE = "\033[38;5;75m"


def color_enabled(stream=None) -> bool:
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def paint(text: str, *codes: str, stream=None) -> str:
    if not color_enabled(stream):
        return text
    return "".join(codes) + text + RESET


def bold(text: str) -> str:
    return paint(text, BOLD)


def dim(text: str) -> str:
    return paint(text, DIM)


def cyan(text: str) -> str:
    return paint(text, CYAN)


def heading(text: str) -> None:
    print(paint(text, BOLD, CYAN))


def banner() -> None:
    width = 58
    side = paint("│", VIOLET)
    top = paint("╭" + "─" * width + "╮", VIOLET)
    bottom = paint("╰" + "─" * width + "╯", VIOLET)

    def row(content: str, *codes: str) -> None:
        padded = content.ljust(width)
        print("  " + side + paint(padded, *codes) + side)

    print()
    print("  " + top)
    print("  " + side + " " * width + side)
    row("   H Y D R A", BOLD, CYAN)
    row("   Many heads. One command.", DIM)
    print("  " + side + " " * width + side)
    print("  " + bottom)
    print()


def ok(message: str) -> None:
    print(f"  {paint('✓', GREEN)} {message}")


def fail(message: str) -> None:
    print(f"  {paint('✗', RED)} {message}")


def warn(message: str) -> None:
    print(f"  {paint('!', YELLOW)} {message}")


def info(message: str) -> None:
    print(f"  {paint('·', VIOLET)} {message}")


def arrow(message: str) -> None:
    print(f"  {paint('→', CYAN)} {message}")


def table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> None:
    rows = [[str(cell) for cell in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(cell))
    header_line = "  " + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(paint(header_line.rstrip(), BOLD, CYAN))
    for row in rows:
        line = "  " + "  ".join(
            (cell if i == len(row) - 1 else cell.ljust(widths[i])) for i, cell in enumerate(row)
        )
        print(line.rstrip())


def which(program: str) -> bool:
    try:
        from .install import find_binary

        return bool(find_binary(program))
    except Exception:
        return bool(shutil.which(program))
