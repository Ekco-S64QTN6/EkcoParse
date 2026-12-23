"""Failures worth showing.

A feature that quietly does nothing looks exactly like one with nothing to do.
Whatever has to carry on after an error reports it here: the first of each kind
goes to stderr, and the HUD shows the newest one as a row.
"""

import sys
from typing import Dict, List

_problems: Dict[str, str] = {}


def report(where: str, detail: object) -> None:
    """Record a failure. ``where`` names the feature, in words the player knows."""
    text = f"{type(detail).__name__}: {detail}" if isinstance(detail, BaseException) else str(detail)
    first = where not in _problems
    _problems.pop(where, None)
    _problems[where] = text
    if first:
        print(f"[Ekco Parse] {where}: {text}", file=sys.stderr, flush=True)


def resolve(where: str) -> None:
    """The feature works again: stop showing its failure."""
    _problems.pop(where, None)


def current() -> List[str]:
    """Open problems, newest first."""
    return [f"{where}: {text}" for where, text in reversed(list(_problems.items()))]
