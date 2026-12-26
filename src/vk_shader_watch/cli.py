"""Command-line interface for vk-shader-watch."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Sequence

from . import __version__
from .builder import Builder, BuildOptions, BuildReport
from .compiler import Compiler, CompilerNotFoundError, find_compiler
from .deps import build_graph, file_key
from .watcher import Watcher


class Palette:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def green(self, t: str) -> str:
        return self._wrap("32", t)

    def red(self, t: str) -> str:
        return self._wrap("31;1", t)

    def yellow(self, t: str) -> str:
        return self._wrap("33", t)

    def cyan(self, t: str) -> str:
        return self._wrap("36", t)

    def dim(self, t: str) -> str:
        return self._wrap("2", t)

    def bold(self, t: str) -> str:
        return self._wrap("1", t)


def color_enabled(mode: str) -> bool:
    if mode == "always":
        return True
    if mode == "never" or os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def _enable_windows_ansi() -> None:
    if os.name == "nt":
        os.system("")  # enables VT processing on Windows 10+


def print_report(report: BuildReport, pal: Palette, verbose: bool = False) -> None:
    graph = report.graph
    labels = {
        "compiled": pal.green("OK     "),
        "cached": pal.dim("CACHED "),
        "failed": pal.red("FAILED "),
        "planned": pal.cyan("BUILD  "),
        "skipped": pal.yellow("SKIP   "),
    }
    for o in report.outcomes:
        if o.status == "cached" and not verbose:
            continue
        timing = f" {pal.dim(f'{o.elapsed_ms:7.1f} ms')}" if o.status in ("compiled", "failed") and o.elapsed_ms else ""
        print(f"  {labels.get(o.status, o.status)} {graph.rel(o.shader)}{timing}")
        for msg in o.messages:
            for line in msg.splitlines():
                print(f"           {pal.red(line) if o.status == 'failed' else line}")
    parts = [
        f"{report.count('compiled')} compiled",
        f"{report.count('cached')} cached",
    ]
    if report.count("planned"):
        parts.append(f"{report.count('planned')} to build")
    failed = report.failed
    parts.append(pal.red(f"{failed} failed") if failed else "0 failed")
    print(pal.bold("Summary: ") + ", ".join(parts) + pal.dim(f"  ({report.total_ms:.1f} ms compile time)"))


def _options(args: argparse.Namespace) -> BuildOptions:
    src = Path(args.src_dir)
    out = Path(args.output) if args.output else src / "spv"
    return BuildOptions(
        src_dir=src,
        out_dir=out,
        include_dirs=[Path(d) for d in (args.include or [])],
        extra_args=list(args.define_args or []),
        jobs=args.jobs,
        force=getattr(args, "force", False),
        dry_run=getattr(args, "dry_run", False),
        use_cache=not getattr(args, "no_cache", False),
    )


def _compiler_for(args: argparse.Namespace, options: BuildOptions) -> Compiler | None:
    try:
        return find_compiler(args.compiler)
    except CompilerNotFoundError:
        if options.dry_run:
            return None
        raise


def cmd_build(args: argparse.Namespace) -> int:
    pal = Palette(color_enabled(args.color))
    src = Path(args.src_dir)
    if not src.is_dir():
        print(f"error: source directory not found: {src}", file=sys.stderr)
        return 1
    options = _options(args)
    try:
        compiler = _compiler_for(args, options)
    except CompilerNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    builder = Builder(options, compiler)
    report = builder.build()
    builder.prune_cache()
    builder.cache.save()
    if args.json:
        print(json.dumps({
            "ok": report.ok,
            "compiled": report.count("compiled"),
            "cached": report.count("cached"),
            "planned": report.count("planned"),
            "failed": report.failed,
            "shaders": [
                {
                    "shader": report.graph.rel(o.shader),
                    "output": str(o.output),
                    "status": o.status,
                    "elapsed_ms": round(o.elapsed_ms, 2),
                    "messages": o.messages,
                }
                for o in report.outcomes
            ],
        }, indent=2))
    else:
        name = compiler.name if compiler else "none (dry run)"
        print(pal.bold(f"vk-shader-watch build") + f"  {src} -> {options.out_dir}  " + pal.dim(f"[{name}]"))
        if not report.outcomes:
            print(pal.yellow("  no shader files found"))
        print_report(report, pal, verbose=args.verbose)
    return 0 if report.ok else 1


def cmd_watch(args: argparse.Namespace) -> int:
    pal = Palette(color_enabled(args.color))
    src = Path(args.src_dir)
    if not src.is_dir():
        print(f"error: source directory not found: {src}", file=sys.stderr)
        return 1
    options = _options(args)
    options.dry_run = False
    try:
        compiler = find_compiler(args.compiler)
    except CompilerNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    builder = Builder(options, compiler)
    print(pal.bold("vk-shader-watch watch") + f"  {src} -> {options.out_dir}  " + pal.dim(f"[{compiler.name}]"))
    report = builder.build()
    print_report(report, pal, verbose=args.verbose)
    print(pal.cyan("Watching for changes (Ctrl+C to stop)..."))
    sys.stdout.flush()

    def on_change(changed: list[Path]) -> None:
        graph = builder.refresh_graph()
        affected: dict[str, Path] = {}
        stamp = time.strftime("%H:%M:%S")
        for path in changed:
            names = ", ".join(graph.rel(s) for s in graph.shaders_affected_by(path)) or "no dependents"
            print(f"{pal.dim(stamp)} {pal.yellow('changed')} {graph.rel(path)} -> {names}")
            for s in graph.shaders_affected_by(path):
                affected[file_key(s)] = s
        # New shaders are not in any previous dependency set; rebuild picks them up via cache miss.
        known = {file_key(s) for s in graph.shaders}
        for s in graph.shaders:
            if file_key(s) in {file_key(p) for p in changed}:
                affected[file_key(s)] = s
        targets = list(affected.values())
        # Also compile shaders that have no cache entry yet (newly created files).
        for s in graph.shaders:
            if builder.cache.get(graph.rel(s)) is None and file_key(s) in known:
                if all(file_key(s) != file_key(t) for t in targets):
                    targets.append(s)
        if not targets:
            sys.stdout.flush()
            return
        rep = builder.build(only=targets)
        print_report(rep, pal, verbose=False)
        sys.stdout.flush()

    watcher = Watcher([src, *options.include_dirs], on_change, interval=args.interval, debounce=args.debounce)
    try:
        watcher.run(max_iterations=args.max_iterations)
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def cmd_graph(args: argparse.Namespace) -> int:
    pal = Palette(color_enabled(args.color))
    src = Path(args.src_dir)
    if not src.is_dir():
        print(f"error: source directory not found: {src}", file=sys.stderr)
        return 1
    graph = build_graph(src, [Path(d) for d in (args.include or [])])
    if args.json:
        print(json.dumps(graph.to_dict(), indent=2))
        return 1 if graph.cycles else 0
    print(pal.bold(f"Include graph for {src}"))

    def walk(node: Path, prefix: str, stack: set[str]) -> None:
        children = graph.direct_includes(node)
        missing = graph.missing.get(file_key(node), [])
        items: list[tuple[str, Path | None]] = [(graph.rel(c), c) for c in children]
        items += [(m, None) for m in missing]
        for i, (label, child) in enumerate(items):
            last = i == len(items) - 1
            branch = "`-- " if last else "|-- "
            if child is None:
                print(prefix + branch + pal.red(f"{label} (missing)"))
                continue
            if file_key(child) in stack:
                print(prefix + branch + pal.red(f"{label} (circular)"))
                continue
            print(prefix + branch + label)
            walk(child, prefix + ("    " if last else "|   "), stack | {file_key(child)})

    for shader in graph.shaders:
        print(pal.cyan(graph.rel(shader)))
        walk(shader, "", {file_key(shader)})
    if not graph.shaders:
        print(pal.yellow("  no shader files found"))
    if graph.cycles:
        print()
        for cyc in graph.cycles:
            print(pal.red("circular include: ") + " -> ".join(graph.rel(p) for p in cyc))
    return 1 if graph.cycles else 0


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("src_dir", help="directory containing shader sources")
    p.add_argument("-I", "--include", action="append", metavar="DIR", help="extra include directory")
    p.add_argument("--color", choices=("auto", "always", "never"), default="auto", help="ANSI colors")


def _add_build_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("-o", "--output", metavar="DIR", help="output directory (default: <src_dir>/spv)")
    p.add_argument("--compiler", metavar="PATH", help="compiler executable (glslc or glslangValidator)")
    p.add_argument("-j", "--jobs", type=int, default=0, help="parallel compiler processes (default: auto)")
    p.add_argument(
        "--flag",
        dest="define_args",
        action="append",
        metavar="ARG",
        help="extra argument passed to the compiler (repeatable), e.g. --flag=-O",
    )
    p.add_argument("--no-cache", action="store_true", help="ignore the incremental build cache")
    p.add_argument("-v", "--verbose", action="store_true", help="also list cached shaders")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vk-shader-watch",
        description="Hot-reload watcher and dependency-aware batch compiler for GLSL/HLSL shaders to SPIR-V.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    b = sub.add_parser("build", help="compile shaders to SPIR-V (incremental)")
    _add_common(b)
    _add_build_flags(b)
    b.add_argument("--force", action="store_true", help="recompile even if the cache is fresh")
    b.add_argument("--dry-run", action="store_true", help="show what would be compiled without compiling")
    b.add_argument("--check", action="store_true", help="CI mode: same as build, exits non-zero on any failure")
    b.add_argument("--json", action="store_true", help="emit a JSON report")
    b.set_defaults(func=cmd_build)

    w = sub.add_parser("watch", help="watch sources and recompile dependents on change")
    _add_common(w)
    _add_build_flags(w)
    w.add_argument("--interval", type=float, default=0.25, help="polling interval in seconds")
    w.add_argument("--debounce", type=float, default=0.15, help="quiet period before recompiling")
    w.add_argument("--max-iterations", type=int, default=None, help=argparse.SUPPRESS)
    w.set_defaults(func=cmd_watch)

    g = sub.add_parser("graph", help="print the #include dependency tree")
    _add_common(g)
    g.add_argument("--json", action="store_true", help="emit the graph as JSON")
    g.set_defaults(func=cmd_graph)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _enable_windows_ansi()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
