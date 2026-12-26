"""Polling file watcher with debounce for shader hot reload."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable, Iterable

from .deps import HEADER_EXTENSIONS, SHADER_EXTENSIONS, file_key

Snapshot = dict[str, tuple[int, int]]


def scan(roots: Iterable[Path]) -> tuple[Snapshot, dict[str, Path]]:
    snap: Snapshot = {}
    paths: dict[str, Path] = {}
    for root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                p = Path(dirpath) / name
                if p.suffix.lower() not in SHADER_EXTENSIONS | HEADER_EXTENSIONS:
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                k = file_key(p)
                snap[k] = (st.st_mtime_ns, st.st_size)
                paths[k] = p.resolve()
    return snap, paths


def diff_snapshots(old: Snapshot, new: Snapshot) -> set[str]:
    changed = {k for k, v in new.items() if old.get(k) != v}
    changed |= {k for k in old if k not in new}
    return changed


class Watcher:
    """Polls directories and calls a callback with changed paths after a quiet period."""

    def __init__(
        self,
        roots: list[Path],
        on_change: Callable[[list[Path]], None],
        interval: float = 0.25,
        debounce: float = 0.15,
    ) -> None:
        self.roots = roots
        self.on_change = on_change
        self.interval = max(0.02, interval)
        self.debounce = max(0.0, debounce)

    def run(self, max_iterations: int | None = None, stop: Callable[[], bool] | None = None) -> None:
        snapshot, paths = scan(self.roots)
        pending: set[str] = set()
        last_event = 0.0
        iterations = 0
        while True:
            if max_iterations is not None and iterations >= max_iterations:
                return
            if stop is not None and stop():
                return
            iterations += 1
            time.sleep(self.interval)
            current, current_paths = scan(self.roots)
            paths.update(current_paths)
            changed = diff_snapshots(snapshot, current)
            snapshot = current
            if changed:
                pending |= changed
                last_event = time.monotonic()
            if pending and time.monotonic() - last_event >= self.debounce:
                batch = [paths[k] for k in sorted(pending) if k in paths]
                pending.clear()
                if batch:
                    self.on_change(batch)
