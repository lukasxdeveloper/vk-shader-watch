# vk-shader-watch

[![CI](https://github.com/lukasxdeveloper/vk-shader-watch/actions/workflows/ci.yml/badge.svg)](https://github.com/lukasxdeveloper/vk-shader-watch/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)

Fast **hot-reload watcher** and **dependency-aware batch compiler** for GLSL/HLSL shaders to SPIR-V, driving `glslc` or `glslangValidator`. Zero runtime dependencies, pure Python 3.10+.

## Features

- **Recursive `#include` graph**: parses `#include "..."` and `#include <...>` (comments ignored), resolves includes relative to the including file, the source root, and extra `-I` directories.
- **Circular include detection** with a readable cycle path (`a.glsl -> b.glsl -> a.glsl`), reported per shader instead of letting the compiler hang or spam errors.
- **Precise invalidation**: when a shared `.glsl` header changes, only the shaders that transitively include it are recompiled.
- **Incremental cache** (`.vk-shader-cache.json`) keyed by SHA-256 content hashes of each shader plus all of its dependencies, and by compiler identity and flags. Touching a file without changing its content does not trigger a rebuild.
- **Parallel batch compilation** with a thread pool (`-j/--jobs`).
- **`glslc` and `glslangValidator`** support with auto-detection, or an explicit `--compiler <path>` (handy for mock compilers and custom wrappers).
- **Polling watcher** with debounce, per-shader compile timings in milliseconds, and crisp ANSI diagnostics (disabled with `--color never` or `NO_COLOR`).
- **`--dry-run`** to preview work and **`--check`** for CI (non-zero exit on any failure).
- **Dependency tree** or JSON export via the `graph` subcommand.

## Installation

```bash
pip install git+https://github.com/lukasxdeveloper/vk-shader-watch.git
```

Or from a clone:

```bash
git clone https://github.com/lukasxdeveloper/vk-shader-watch.git
cd vk-shader-watch
pip install -e .
```

You also need a SPIR-V compiler on `PATH`: [`glslc`](https://github.com/google/shaderc) from the Vulkan SDK / Shaderc, or `glslangValidator` from [glslang](https://github.com/KhronosGroup/glslang).

## CLI usage

```text
vk-shader-watch build <src_dir> [-o <out_dir>] [-I <dir>] [-j N] [--compiler <path>] [--force] [--dry-run] [--check] [--json]
vk-shader-watch watch <src_dir> [-o <out_dir>] [--interval 0.25] [--debounce 0.15]
vk-shader-watch graph <src_dir> [--json]
```

Recognized shader extensions: `.vert`, `.frag`, `.comp`, `.geom`, `.tesc`, `.tese`, `.mesh`, `.task`, `.rgen`, `.rint`, `.rahit`, `.rchit`, `.rmiss`, `.rcall`, `.hlsl`. Headers: `.glsl`, `.hlsli`, `.h`, `.hpp`, `.inc`, `.inl`. Output files keep the source name and add `.spv` (for example `pbr.frag` becomes `pbr.frag.spv`), preserving subdirectories.

### Build

```console
$ vk-shader-watch build shaders -o spv
vk-shader-watch build  shaders -> spv  [glslc]
  OK      blur.comp    14.6 ms
  OK      fullscreen.vert    14.0 ms
  OK      pbr.frag    12.4 ms
Summary: 3 compiled, 0 cached, 0 failed  (41.1 ms compile time)

$ vk-shader-watch build shaders -o spv -v
vk-shader-watch build  shaders -> spv  [glslc]
  CACHED  blur.comp
  CACHED  fullscreen.vert
  CACHED  pbr.frag
Summary: 0 compiled, 3 cached, 0 failed  (0.0 ms compile time)
```

Errors are reported per shader and the exit code is `1`:

```console
$ vk-shader-watch build shaders -o spv
vk-shader-watch build  shaders -> spv  [glslc]
  FAILED  broken.frag
           broken.frag: include not found: missing.glsl
Summary: 0 compiled, 3 cached, 1 failed  (0.0 ms compile time)
```

### Watch (hot reload)

```console
$ vk-shader-watch watch shaders -o spv
vk-shader-watch watch  shaders -> spv  [glslc]
  OK      tri.frag    15.8 ms
  OK      tri.vert    12.4 ms
Summary: 2 compiled, 0 cached, 0 failed  (28.2 ms compile time)
Watching for changes (Ctrl+C to stop)...
13:18:27 changed inc/common.glsl -> tri.vert
  OK      tri.vert    12.5 ms
Summary: 1 compiled, 0 cached, 0 failed  (12.5 ms compile time)
```

### Dependency graph

```console
$ vk-shader-watch graph shaders
Include graph for shaders
blur.comp
`-- common/math.glsl
fullscreen.vert
pbr.frag
`-- common/lighting.glsl
    `-- common/math.glsl
```

## Python API

```python
from pathlib import Path
from vk_shader_watch import Builder, BuildOptions, build_graph, find_compiler

graph = build_graph("shaders")
for shader in graph.shaders:
    print(graph.rel(shader), "depends on", [graph.rel(d) for d in graph.dependencies(shader)])

compiler = find_compiler()  # glslc, then glslangValidator
builder = Builder(BuildOptions(src_dir=Path("shaders"), out_dir=Path("spv"), jobs=4), compiler)
report = builder.build()
print(report.count("compiled"), "compiled,", report.count("cached"), "cached,", report.failed, "failed")
```

## Architecture

```text
src/vk_shader_watch/
  deps.py       include parsing, dependency graph, cycle detection, reverse dependents
  compiler.py   compiler discovery (glslc / glslangValidator) and subprocess invocation
  builder.py    incremental cache, pre-checks, parallel compilation, build reports
  watcher.py    polling snapshot watcher with debounce
  cli.py        argparse front-end (build, watch, graph) and ANSI reporting
```

Build pipeline for each shader:

1. Rebuild the include graph from disk.
2. Reject shaders involved in circular or missing includes before invoking the compiler.
3. Compute a fingerprint from the content hashes of the shader and its transitive includes.
4. Skip compilation when the fingerprint, compiler configuration, and output file all match the cache.
5. Compile the remaining shaders in parallel, record successes in the cache, and never cache failures.

The watcher polls modification times and sizes, waits for a short quiet period (debounce) so editors that write files in several steps trigger one rebuild, then recompiles only affected shaders.

## Development

```bash
pip install -e .
python -m unittest discover -s tests -v
```

The test suite uses a mock compiler, so no Vulkan SDK is required to run it.

## License

MIT © 2026 [LukasX](https://lukasxgames.vercel.app)
