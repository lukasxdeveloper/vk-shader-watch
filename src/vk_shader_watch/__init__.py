"""vk-shader-watch: dependency-aware SPIR-V builds and shader hot reload."""

from .builder import Builder, BuildOptions, BuildReport, ShaderOutcome
from .compiler import Compiler, CompilerNotFoundError, find_compiler
from .deps import DependencyGraph, build_graph, parse_includes
from .watcher import Watcher

__version__ = "1.0.0"
__all__ = [
    "Builder",
    "BuildOptions",
    "BuildReport",
    "ShaderOutcome",
    "Compiler",
    "CompilerNotFoundError",
    "find_compiler",
    "DependencyGraph",
    "build_graph",
    "parse_includes",
    "Watcher",
    "__version__",
]
