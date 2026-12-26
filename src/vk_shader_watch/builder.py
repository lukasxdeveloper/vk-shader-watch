"""Incremental, dependency-aware, parallel SPIR-V batch builder."""

from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .compiler import Compiler, run_compiler
from .deps import DependencyGraph, build_graph, file_key

CACHE_FILENAME = ".vk-shader-cache.json"
CACHE_VERSION = 1


def output_path_for(shader: Path, root: Path, out_dir: Path) -> Path:
    rel = shader.resolve().relative_to(root.resolve())
    return out_dir / rel.parent / (rel.name + ".spv")


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def input_fingerprint(graph: DependencyGraph, shader: Path) -> str | None:
    """Hash of the shader and all its transitive includes (path + content)."""
    h = hashlib.sha256()
    for f in sorted(graph.inputs(shader), key=lambda p: graph.rel(p)):
        try:
            digest = _hash_file(f)
        except OSError:
            return None
        h.update(graph.rel(f).encode("utf-8"))
        h.update(b"\0")
        h.update(digest.encode("ascii"))
        h.update(b"\0")
    return h.hexdigest()


class BuildCache:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.entries: dict[str, dict[str, object]] = {}
        self.dirty = False

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.entries = {}
            return
        if isinstance(data, dict) and data.get("version") == CACHE_VERSION:
            entries = data.get("entries", {})
            self.entries = entries if isinstance(entries, dict) else {}
        else:
            self.entries = {}

    def save(self) -> None:
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"version": CACHE_VERSION, "entries": self.entries}, indent=1, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)
        self.dirty = False

    def get(self, key: str) -> dict[str, object] | None:
        return self.entries.get(key)

    def put(self, key: str, value: dict[str, object]) -> None:
        self.entries[key] = value
        self.dirty = True


@dataclass
class ShaderOutcome:
    shader: Path
    output: Path
    status: str  # compiled | cached | failed | skipped | planned
    elapsed_ms: float = 0.0
    messages: list[str] = field(default_factory=list)


@dataclass
class BuildReport:
    outcomes: list[ShaderOutcome]
    graph: DependencyGraph

    def count(self, status: str) -> int:
        return sum(1 for o in self.outcomes if o.status == status)

    @property
    def failed(self) -> int:
        return self.count("failed")

    @property
    def ok(self) -> bool:
        return self.failed == 0

    @property
    def total_ms(self) -> float:
        return sum(o.elapsed_ms for o in self.outcomes)


@dataclass
class BuildOptions:
    src_dir: Path
    out_dir: Path
    include_dirs: list[Path] = field(default_factory=list)
    extra_args: list[str] = field(default_factory=list)
    jobs: int = 0
    force: bool = False
    dry_run: bool = False
    use_cache: bool = True
    cache_path: Path | None = None


class Builder:
    def __init__(self, options: BuildOptions, compiler: Compiler | None) -> None:
        self.options = options
        self.compiler = compiler
        cache_path = options.cache_path or (options.out_dir / CACHE_FILENAME)
        self.cache = BuildCache(cache_path)
        if options.use_cache:
            self.cache.load()
        self.graph: DependencyGraph | None = None

    def refresh_graph(self) -> DependencyGraph:
        self.graph = build_graph(self.options.src_dir, list(self.options.include_dirs))
        return self.graph

    def _config_key(self) -> str:
        o = self.options
        parts = [
            self.compiler.identity() if self.compiler else "no-compiler",
            *sorted(str(Path(d).resolve()) for d in o.include_dirs),
            *o.extra_args,
        ]
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]

    def _precheck(self, graph: DependencyGraph, shader: Path) -> list[str]:
        problems: list[str] = []
        for cycle in graph.cycles_involving(shader):
            problems.append("circular include: " + " -> ".join(graph.rel(p) for p in cycle))
        for owner, target in graph.missing_for(shader):
            problems.append(f"{graph.rel(owner)}: include not found: {target}")
        return problems

    def build(self, only: list[Path] | None = None) -> BuildReport:
        o = self.options
        graph = self.refresh_graph()
        shaders = list(graph.shaders)
        if only is not None:
            wanted = {file_key(p) for p in only}
            shaders = [s for s in shaders if file_key(s) in wanted]
        config = self._config_key()

        outcomes: dict[str, ShaderOutcome] = {}
        todo: list[tuple[Path, Path, str, str | None]] = []

        for shader in shaders:
            out = output_path_for(shader, graph.root, o.out_dir)
            key = graph.rel(shader)
            problems = self._precheck(graph, shader)
            if problems:
                outcomes[key] = ShaderOutcome(shader, out, "failed", messages=problems)
                continue
            fingerprint = input_fingerprint(graph, shader)
            cached = self.cache.get(key) if o.use_cache else None
            fresh = (
                not o.force
                and cached is not None
                and fingerprint is not None
                and cached.get("fingerprint") == fingerprint
                and cached.get("config") == config
                and out.is_file()
            )
            if fresh:
                outcomes[key] = ShaderOutcome(shader, out, "cached")
                continue
            if o.dry_run:
                outcomes[key] = ShaderOutcome(shader, out, "planned")
                continue
            todo.append((shader, out, key, fingerprint))

        if todo and self.compiler is None:
            for shader, out, key, _ in todo:
                outcomes[key] = ShaderOutcome(shader, out, "failed", messages=["no compiler available"])
            todo = []

        if todo:
            jobs = o.jobs if o.jobs > 0 else min(32, (os.cpu_count() or 1) + 4)
            jobs = max(1, min(jobs, len(todo)))
            for _, out, _, _ in todo:
                out.parent.mkdir(parents=True, exist_ok=True)
            compiler = self.compiler
            assert compiler is not None

            def work(item: tuple[Path, Path, str, str | None]) -> tuple[str, str | None, object]:
                shader, out, key, fp = item
                cmd = compiler.command(shader, out, [graph.root, *o.include_dirs], o.extra_args)
                return key, fp, run_compiler(compiler, cmd, shader, out)

            with ThreadPoolExecutor(max_workers=jobs) as pool:
                for key, fp, result in pool.map(work, todo):
                    res = result  # CompileResult
                    if res.ok:  # type: ignore[attr-defined]
                        outcomes[key] = ShaderOutcome(res.source, res.output, "compiled", res.elapsed_ms)  # type: ignore[attr-defined]
                        if o.use_cache and fp is not None:
                            self.cache.put(key, {"fingerprint": fp, "config": config})
                    else:
                        msgs = [m for m in (res.stderr.strip(), res.stdout.strip()) if m]  # type: ignore[attr-defined]
                        if not msgs:
                            msgs = [f"compiler exited with code {res.returncode}"]  # type: ignore[attr-defined]
                        outcomes[key] = ShaderOutcome(res.source, res.output, "failed", res.elapsed_ms, msgs)  # type: ignore[attr-defined]
                        if o.use_cache and key in self.cache.entries:
                            del self.cache.entries[key]
                            self.cache.dirty = True

        if o.use_cache and not o.dry_run:
            self.cache.save()
        ordered = [outcomes[graph.rel(s)] for s in shaders]
        return BuildReport(ordered, graph)

    def prune_cache(self) -> None:
        """Drop cache entries for shaders that no longer exist."""
        if self.graph is None:
            return
        live = {self.graph.rel(s) for s in self.graph.shaders}
        for key in list(self.cache.entries):
            if key not in live:
                del self.cache.entries[key]
                self.cache.dirty = True
