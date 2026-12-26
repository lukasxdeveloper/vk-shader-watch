"""Recursive #include parsing and shader dependency graph construction."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

SHADER_EXTENSIONS = {
    ".vert",
    ".frag",
    ".comp",
    ".geom",
    ".tesc",
    ".tese",
    ".mesh",
    ".task",
    ".rgen",
    ".rint",
    ".rahit",
    ".rchit",
    ".rmiss",
    ".rcall",
    ".hlsl",
}
HEADER_EXTENSIONS = {".glsl", ".hlsli", ".h", ".hh", ".hpp", ".inc", ".inl"}

_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*(["<])([^">]+)[">]')


def is_shader(path: Path) -> bool:
    return path.suffix.lower() in SHADER_EXTENSIONS


def is_header(path: Path) -> bool:
    return path.suffix.lower() in HEADER_EXTENSIONS


def strip_comments(text: str) -> str:
    """Remove // and /* */ comments while keeping line structure intact."""
    out: list[str] = []
    i, n = 0, len(text)
    in_block = False
    while i < n:
        if in_block:
            end = text.find("*/", i)
            if end == -1:
                out.append("\n" * text.count("\n", i))
                break
            out.append("\n" * text.count("\n", i, end))
            i = end + 2
            in_block = False
            continue
        if text.startswith("/*", i):
            in_block = True
            i += 2
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end == -1 else end
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def parse_includes(text: str) -> list[str]:
    """Return include targets in source order (comments ignored)."""
    result: list[str] = []
    for line in strip_comments(text).splitlines():
        m = _INCLUDE_RE.match(line)
        if m:
            result.append(m.group(2).strip())
    return result


def file_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


@dataclass
class DependencyGraph:
    """Include graph for a shader source tree."""

    root: Path
    include_dirs: list[Path] = field(default_factory=list)
    shaders: list[Path] = field(default_factory=list)
    headers: list[Path] = field(default_factory=list)
    includes: dict[str, list[Path]] = field(default_factory=dict)
    missing: dict[str, list[str]] = field(default_factory=dict)
    cycles: list[list[Path]] = field(default_factory=list)

    def direct_includes(self, path: Path) -> list[Path]:
        return self.includes.get(file_key(path), [])

    def dependencies(self, shader: Path) -> list[Path]:
        """All files transitively included by shader (excluding itself)."""
        seen: dict[str, Path] = {}
        stack = list(self.direct_includes(shader))
        while stack:
            dep = stack.pop()
            k = file_key(dep)
            if k in seen or k == file_key(shader):
                continue
            seen[k] = dep
            stack.extend(self.direct_includes(dep))
        return sorted(seen.values(), key=lambda p: str(p))

    def inputs(self, shader: Path) -> list[Path]:
        return [shader, *self.dependencies(shader)]

    def dependents(self) -> dict[str, set[Path]]:
        """Map each file to the set of shaders that (transitively) include it."""
        rev: dict[str, set[Path]] = {}
        for shader in self.shaders:
            for dep in self.dependencies(shader):
                rev.setdefault(file_key(dep), set()).add(shader)
        return rev

    def shaders_affected_by(self, changed: Path) -> list[Path]:
        if file_key(changed) in {file_key(s) for s in self.shaders}:
            return [changed]
        affected = self.dependents().get(file_key(changed), set())
        return sorted(affected, key=lambda p: str(p))

    def cycles_involving(self, shader: Path) -> list[list[Path]]:
        keys = {file_key(p) for p in self.inputs(shader)}
        return [c for c in self.cycles if any(file_key(p) in keys for p in c)]

    def missing_for(self, shader: Path) -> list[tuple[Path, str]]:
        out: list[tuple[Path, str]] = []
        for f in self.inputs(shader):
            for target in self.missing.get(file_key(f), []):
                out.append((f, target))
        return out

    def rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()

    def to_dict(self) -> dict[str, object]:
        return {
            "root": str(self.root),
            "shaders": {
                self.rel(s): {
                    "includes": [self.rel(d) for d in self.direct_includes(s)],
                    "dependencies": [self.rel(d) for d in self.dependencies(s)],
                    "missing": [t for _, t in self.missing_for(s)],
                }
                for s in self.shaders
            },
            "headers": {
                self.rel(h): [self.rel(d) for d in self.direct_includes(h)] for h in self.headers
            },
            "cycles": [[self.rel(p) for p in c] for c in self.cycles],
        }


def _resolve(target: str, including: Path, root: Path, include_dirs: list[Path]) -> Path | None:
    candidates = [including.parent / target, root / target, *(d / target for d in include_dirs)]
    for c in candidates:
        if c.is_file():
            return c.resolve()
    return None


def _find_cycles(nodes: list[Path], edges: dict[str, list[Path]]) -> list[list[Path]]:
    """Iterative DFS cycle detection; returns each distinct cycle once."""
    white, gray, black = 0, 1, 2
    color: dict[str, int] = {}
    cycles: list[list[Path]] = []
    seen_cycles: set[frozenset[str]] = set()

    for start in nodes:
        if color.get(file_key(start), white) != white:
            continue
        stack: list[tuple[Path, int]] = [(start, 0)]
        path: list[Path] = [start]
        color[file_key(start)] = gray
        while stack:
            node, idx = stack[-1]
            children = edges.get(file_key(node), [])
            if idx < len(children):
                stack[-1] = (node, idx + 1)
                child = children[idx]
                ck = file_key(child)
                state = color.get(ck, white)
                if state == white:
                    color[ck] = gray
                    stack.append((child, 0))
                    path.append(child)
                elif state == gray:
                    pos = next(i for i, p in enumerate(path) if file_key(p) == ck)
                    cyc = path[pos:] + [child]
                    sig = frozenset(file_key(p) for p in cyc)
                    if sig not in seen_cycles:
                        seen_cycles.add(sig)
                        cycles.append(cyc)
            else:
                color[file_key(node)] = black
                stack.pop()
                path.pop()
    return cycles


def build_graph(root: str | Path, include_dirs: list[str | Path] | None = None) -> DependencyGraph:
    """Scan root recursively and build the include dependency graph."""
    root = Path(root).resolve()
    dirs = [Path(d).resolve() for d in (include_dirs or [])]
    graph = DependencyGraph(root=root, include_dirs=dirs)

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if is_shader(p):
                graph.shaders.append(p.resolve())
                files.append(p.resolve())
            elif is_header(p):
                graph.headers.append(p.resolve())
                files.append(p.resolve())

    queue = list(files)
    visited: set[str] = set()
    while queue:
        f = queue.pop()
        k = file_key(f)
        if k in visited:
            continue
        visited.add(k)
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            graph.includes[k] = []
            continue
        resolved: list[Path] = []
        for target in parse_includes(text):
            found = _resolve(target, f, root, dirs)
            if found is None:
                graph.missing.setdefault(k, []).append(target)
            else:
                resolved.append(found)
                if file_key(found) not in visited:
                    queue.append(found)
                    if not is_shader(found) and found not in graph.headers:
                        graph.headers.append(found)
        graph.includes[k] = resolved

    nodes = [*graph.shaders, *graph.headers]
    graph.cycles = _find_cycles(nodes, graph.includes)
    return graph
