"""What a reviewer reads for a release: the brief, the test result and every file.

Each file is read as a regular file inside the workspace (never through a link) and checked
against the hash in the release, so a file edited or swapped after the build is flagged here, and
``deploy`` refuses it anyway. Shared by the review screen and ``dev-team show``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .workspace import UnsafeFile, read_regular, sha256

MAX_SHOWN = 40_000


def render_release(payload: Mapping[str, Any]) -> Iterable[tuple[str, str]]:
    yield "Brief", str(payload.get("brief", ""))
    yield "Language", str(payload.get("language", "python"))
    yield "Tests", str(payload.get("test_summary", ""))
    root = Path(str(payload.get("workspace", "")))
    files: dict[str, str] = dict(payload.get("files") or {})
    for path, digest in sorted(files.items()):
        try:
            data = read_regular(root, path)
        except UnsafeFile as exc:
            yield path, f"({exc}: deploy will refuse this release)"
            continue
        if data is None:
            yield path, "(missing from the workspace: deploy will refuse this release)"
            continue
        text = data.decode("utf-8", errors="replace")
        if sha256(data) != digest:
            yield path, "(CHANGED since the build: deploy will refuse this release)\n\n" + text
            continue
        yield path, text if len(text) <= MAX_SHOWN else text[:MAX_SHOWN] + "\n...(truncated)"
