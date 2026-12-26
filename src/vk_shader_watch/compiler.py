"""Compiler discovery and invocation (glslc or glslangValidator)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


class CompilerNotFoundError(RuntimeError):
    """Raised when no supported SPIR-V compiler can be located."""


@dataclass
class Compiler:
    path: str
    kind: str  # "glslc" or "glslang"

    @property
    def name(self) -> str:
        return Path(self.path).name

    def include_flag(self, directory: Path) -> str:
        return f"-I{directory}" if self.kind == "glslc" else f"-I{directory}"

    def command(
        self,
        source: Path,
        output: Path,
        include_dirs: list[Path],
        extra_args: list[str],
    ) -> list[str]:
        cmd = [self.path]
        if self.kind == "glslang":
            cmd.append("-V")
        cmd += [self.include_flag(d) for d in include_dirs]
        cmd += list(extra_args)
        cmd += [str(source), "-o", str(output)]
        return cmd

    def identity(self) -> str:
        try:
            st = os.stat(self.path)
            return f"{self.kind}:{os.path.abspath(self.path)}:{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            return f"{self.kind}:{self.path}"


def detect_kind(path: str) -> str:
    name = Path(path).name.lower()
    if "glslang" in name:
        return "glslang"
    return "glslc"


def find_compiler(explicit: str | None = None) -> Compiler:
    """Locate a compiler: explicit path/name, then glslc, then glslangValidator."""
    if explicit:
        resolved = shutil.which(explicit) or (explicit if Path(explicit).is_file() else None)
        if not resolved:
            raise CompilerNotFoundError(f"compiler not found: {explicit}")
        return Compiler(resolved, detect_kind(resolved))
    for candidate, kind in (("glslc", "glslc"), ("glslangValidator", "glslang")):
        resolved = shutil.which(candidate)
        if resolved:
            return Compiler(resolved, kind)
    raise CompilerNotFoundError(
        "no SPIR-V compiler found: install glslc (Shaderc) or glslangValidator, "
        "or pass --compiler <path>"
    )


@dataclass
class CompileResult:
    source: Path
    output: Path
    ok: bool
    elapsed_ms: float
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    command: list[str] | None = None


def run_compiler(compiler: Compiler, cmd: list[str], source: Path, output: Path, timeout: float = 120.0) -> CompileResult:
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            errors="replace",
        )
        rc, out, err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        rc, out, err = -1, "", f"compiler timed out after {timeout:.0f}s"
    except OSError as exc:
        rc, out, err = -1, "", f"failed to launch compiler: {exc}"
    elapsed = (time.perf_counter() - start) * 1000.0
    ok = rc == 0 and output.is_file()
    if rc == 0 and not output.is_file():
        err = (err + "\ncompiler reported success but produced no output file").strip()
    return CompileResult(source, output, ok, elapsed, out, err, rc, cmd)
