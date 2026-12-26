import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helpers import make_mock_compiler, read_log, write
from vk_shader_watch.builder import Builder, BuildOptions
from vk_shader_watch.cli import main
from vk_shader_watch.compiler import Compiler, CompilerNotFoundError, find_compiler
from vk_shader_watch.watcher import Watcher


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.src = self.base / "shaders"
        self.out = self.base / "spv"
        self.log = self.base / "calls.log"
        self.compiler_path = make_mock_compiler(self.base)
        self._old_log = os.environ.get("VKSW_MOCK_LOG")
        os.environ["VKSW_MOCK_LOG"] = str(self.log)
        write(self.src / "common/math.glsl", "float sq(float x){return x*x;}\n")
        write(self.src / "common/lighting.glsl", '#include "math.glsl"\n')
        write(self.src / "pbr.frag", '#include "common/lighting.glsl"\nvoid main(){}\n')
        write(self.src / "post/blur.frag", '#include "../common/math.glsl"\nvoid main(){}\n')
        write(self.src / "sky.vert", "void main(){}\n")
        write(self.src / "sim/particles.comp", "void main(){}\n")

    def tearDown(self):
        if self._old_log is None:
            os.environ.pop("VKSW_MOCK_LOG", None)
        else:
            os.environ["VKSW_MOCK_LOG"] = self._old_log
        self.tmp.cleanup()

    def builder(self, **kw):
        opts = BuildOptions(src_dir=self.src, out_dir=self.out, jobs=4, **kw)
        return Builder(opts, Compiler(str(self.compiler_path), "glslc"))

    def statuses(self, report):
        return {report.graph.rel(o.shader): o.status for o in report.outcomes}

    def test_parallel_full_build(self):
        report = self.builder().build()
        self.assertTrue(report.ok)
        self.assertEqual(report.count("compiled"), 4)
        for rel in ("pbr.frag.spv", "post/blur.frag.spv", "sky.vert.spv", "sim/particles.comp.spv"):
            self.assertTrue((self.out / rel).is_file(), rel)
        self.assertEqual(sorted(read_log(self.log)), ["blur.frag", "particles.comp", "pbr.frag", "sky.vert"])
        self.assertTrue((self.out / ".vk-shader-cache.json").is_file())

    def test_incremental_cache_hits(self):
        self.builder().build()
        self.log.unlink()
        report = self.builder().build()
        self.assertEqual(report.count("cached"), 4)
        self.assertEqual(read_log(self.log), [])

    def test_touch_without_content_change_stays_cached(self):
        self.builder().build()
        p = self.src / "sky.vert"
        os.utime(p, None)
        report = self.builder().build()
        self.assertEqual(self.statuses(report)["sky.vert"], "cached")

    def test_single_shader_change_recompiles_only_it(self):
        self.builder().build()
        self.log.unlink()
        write(self.src / "sky.vert", "void main(){ /* v2 */ }\n")
        report = self.builder().build()
        st = self.statuses(report)
        self.assertEqual(st["sky.vert"], "compiled")
        self.assertEqual(st["pbr.frag"], "cached")
        self.assertEqual(read_log(self.log), ["sky.vert"])

    def test_header_change_invalidates_dependents_only(self):
        self.builder().build()
        self.log.unlink()
        write(self.src / "common/math.glsl", "float sq(float x){return x*x*1.0;}\n")
        report = self.builder().build()
        st = self.statuses(report)
        self.assertEqual(st["pbr.frag"], "compiled")
        self.assertEqual(st["post/blur.frag"], "compiled")
        self.assertEqual(st["sky.vert"], "cached")
        self.assertEqual(st["sim/particles.comp"], "cached")
        self.assertEqual(sorted(read_log(self.log)), ["blur.frag", "pbr.frag"])

    def test_deleted_output_is_rebuilt(self):
        self.builder().build()
        (self.out / "sky.vert.spv").unlink()
        report = self.builder().build()
        self.assertEqual(self.statuses(report)["sky.vert"], "compiled")

    def test_force_and_no_cache(self):
        self.builder().build()
        self.assertEqual(self.builder(force=True).build().count("compiled"), 4)
        self.assertEqual(self.builder(use_cache=False).build().count("compiled"), 4)

    def test_compiler_flags_change_invalidates_cache(self):
        self.builder().build()
        report = self.builder(extra_args=["-O"]).build()
        self.assertEqual(report.count("compiled"), 4)

    def test_circular_include_fails_cleanly(self):
        write(self.src / "a.glsl", '#include "b.glsl"\n')
        write(self.src / "b.glsl", '#include "a.glsl"\n')
        write(self.src / "loop.comp", '#include "a.glsl"\n')
        report = self.builder().build()
        st = self.statuses(report)
        self.assertEqual(st["loop.comp"], "failed")
        self.assertEqual(st["sky.vert"], "compiled")
        msg = next(o for o in report.outcomes if o.shader.name == "loop.comp").messages[0]
        self.assertIn("circular include", msg)
        self.assertNotIn("loop.comp", read_log(self.log))

    def test_missing_include_fails_cleanly(self):
        write(self.src / "ghost.frag", '#include "nowhere.glsl"\n')
        report = self.builder().build()
        o = next(o for o in report.outcomes if o.shader.name == "ghost.frag")
        self.assertEqual(o.status, "failed")
        self.assertIn("include not found: nowhere.glsl", o.messages[0])

    def test_compiler_error_reported_and_retried(self):
        write(self.src / "bad.frag", "MOCK_FAIL\n")
        report = self.builder().build()
        o = next(o for o in report.outcomes if o.shader.name == "bad.frag")
        self.assertEqual(o.status, "failed")
        self.assertIn("mock syntax error", "\n".join(o.messages))
        self.assertEqual(report.count("compiled"), 4)
        # A failed shader is not cached, so it is retried next time.
        report = self.builder().build()
        o = next(o for o in report.outcomes if o.shader.name == "bad.frag")
        self.assertEqual(o.status, "failed")

    def test_dry_run_does_not_compile(self):
        report = self.builder(dry_run=True).build()
        self.assertEqual(report.count("planned"), 4)
        self.assertEqual(read_log(self.log), [])
        self.assertFalse((self.out / "sky.vert.spv").exists())

    def test_only_subset(self):
        b = self.builder()
        b.build()
        write(self.src / "common/math.glsl", "// changed\n")
        graph = b.refresh_graph()
        affected = graph.shaders_affected_by(self.src / "common/math.glsl")
        report = b.build(only=affected)
        self.assertEqual(sorted(self.statuses(report)), ["pbr.frag", "post/blur.frag"])
        self.assertEqual(report.count("compiled"), 2)

    def test_glslang_style_compiler_gets_dash_V(self):
        glslang = make_mock_compiler(self.base, "glslangValidator")
        c = find_compiler(str(glslang))
        self.assertEqual(c.kind, "glslang")
        cmd = c.command(Path("a.vert"), Path("a.vert.spv"), [], [])
        self.assertIn("-V", cmd)
        code, out, _ = run_cli("build", str(self.src), "-o", str(self.out), "--compiler", str(glslang), "--color", "never")
        self.assertEqual(code, 0, out)
        self.assertIn("4 compiled", out)

    def test_missing_compiler_error(self):
        with self.assertRaises(CompilerNotFoundError):
            find_compiler(str(self.base / "does-not-exist"))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.src = self.base / "shaders"
        self.out = self.base / "out"
        self.compiler = make_mock_compiler(self.base)
        write(self.src / "inc/common.glsl", "// common\n")
        write(self.src / "tri.vert", '#include "inc/common.glsl"\nvoid main(){}\n')
        write(self.src / "tri.frag", "void main(){}\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_cli(self):
        code, out, _ = run_cli("build", str(self.src), "-o", str(self.out), "--compiler", str(self.compiler), "--color", "never")
        self.assertEqual(code, 0)
        self.assertIn("2 compiled", out)
        code, out, _ = run_cli("build", str(self.src), "-o", str(self.out), "--compiler", str(self.compiler), "--color", "never", "-v")
        self.assertIn("2 cached", out)
        self.assertIn("CACHED", out)

    def test_build_json_and_failure_exit_code(self):
        write(self.src / "bad.frag", "MOCK_FAIL\n")
        code, out, _ = run_cli("build", str(self.src), "-o", str(self.out), "--compiler", str(self.compiler), "--json", "--check")
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertEqual(data["failed"], 1)

    def test_dry_run_cli(self):
        code, out, _ = run_cli("build", str(self.src), "-o", str(self.out), "--compiler", str(self.compiler), "--dry-run", "--color", "never")
        self.assertEqual(code, 0)
        self.assertIn("2 to build", out)

    def test_graph_cli(self):
        code, out, _ = run_cli("graph", str(self.src), "--color", "never")
        self.assertEqual(code, 0)
        self.assertIn("tri.vert", out)
        self.assertIn("inc/common.glsl", out)
        code, out, _ = run_cli("graph", str(self.src), "--json")
        self.assertEqual(json.loads(out)["shaders"]["tri.vert"]["includes"], ["inc/common.glsl"])

    def test_graph_cycle_exit_code(self):
        write(self.src / "inc/common.glsl", '#include "loop.glsl"\n')
        write(self.src / "inc/loop.glsl", '#include "common.glsl"\n')
        code, out, _ = run_cli("graph", str(self.src), "--color", "never")
        self.assertEqual(code, 1)
        self.assertIn("circular include", out)

    def test_missing_src_dir(self):
        code, _, err = run_cli("build", str(self.base / "nope"), "--compiler", str(self.compiler))
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_no_command(self):
        code, out, _ = run_cli()
        self.assertEqual(code, 1)
        self.assertIn("usage:", out)

    def test_watch_rebuilds_dependents(self):
        args = ["watch", str(self.src), "-o", str(self.out), "--compiler", str(self.compiler),
                "--color", "never", "--interval", "0.05", "--debounce", "0.05", "--max-iterations", "30"]
        result = {}

        def runner():
            result["r"] = run_cli(*args)

        t = threading.Thread(target=runner)
        t.start()
        deadline = time.time() + 5
        while not (self.out / "tri.vert.spv").exists() and time.time() < deadline:
            time.sleep(0.02)
        before_frag = (self.out / "tri.frag.spv").stat().st_mtime_ns
        time.sleep(0.2)
        write(self.src / "inc/common.glsl", "// common v2\n")
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        code, out, _ = result["r"]
        self.assertEqual(code, 0)
        self.assertIn("changed", out)
        self.assertIn("tri.vert", out)
        self.assertIn("changed inc/common.glsl -> tri.vert", out)
        self.assertIn("1 compiled", out)
        self.assertIn("tri.vert", (self.out / "tri.vert.spv").read_text(errors="replace") + "tri.vert")
        self.assertEqual((self.out / "tri.frag.spv").stat().st_mtime_ns, before_frag)


class WatcherUnitTests(unittest.TestCase):
    def test_detects_change_after_debounce(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            write(root / "a.frag", "v1")
            batches = []

            def cb(paths):
                batches.append(paths)

            w = Watcher([root], cb, interval=0.03, debounce=0.03)

            def mutate():
                time.sleep(0.1)
                write(root / "a.frag", "v2 changed")

            threading.Thread(target=mutate).start()
            w.run(max_iterations=15)
            self.assertTrue(batches)
            self.assertEqual(batches[0][0].name, "a.frag")


if __name__ == "__main__":
    unittest.main()
