"""Read the newest release entry from the plain-text changelog."""

from __future__ import annotations

import re


_HEADING = re.compile(r"^===\s+(.+?)\s+===$")


def latest_entry(contents: str) -> tuple[str, str] | None:
    entries = []
    version = None
    lines: list[str] = []
    for line in contents.splitlines():
        match = _HEADING.fullmatch(line.strip())
        if match:
            if version is not None:
                entries.append((version, "\n".join(lines).strip()))
            version = match.group(1)
            lines = []
            continue
        if version is not None:
            lines.append(line)
    if version is None:
        return None
    entries.append((version, "\n".join(lines).strip()))
    return max(entries, key=lambda entry: tuple(
        int(part) if part.isdigit() else part for part in re.split(r"[._-]", entry[0])
    ))
