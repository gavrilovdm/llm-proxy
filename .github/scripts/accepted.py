from __future__ import annotations

import re
from typing import Callable, Iterable

from small_fix import PLAN

STATUS = re.compile(r"^(?:- )?\**Status:?\**:?\s*(\w+)", re.M | re.I)


def status_in(text: str) -> str:
    match = STATUS.search(text)
    return match.group(1).lower() if match else ""


def unaccepted_artifacts(paths: Iterable[str], read: Callable[[str], str | None]) -> list[str]:
    folders = sorted({path.rsplit("/", 1)[0] for path in paths if PLAN.fullmatch(path)})
    unaccepted = []
    for folder in folders:
        for name in ("intent.md", "spec.md"):
            path = f"{folder}/{name}"
            status = status_in(read(path) or "") or "missing"
            if status != "accepted":
                unaccepted.append(f"{path}: {status}")
    return unaccepted
