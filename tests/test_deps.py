import tempfile
import unittest
from pathlib import Path

from helpers import write
from vk_shader_watch.deps import build_graph, parse_includes, strip_comments


class IncludeParsingTests(unittest.TestCase):
    def test_quotes_and_angles(self):
        text = '#version 450\n#include "common.glsl"\n  # include <lib/math.glsl>\n'
        self.assertEqual(parse_includes(text), ["common.glsl", "lib/math.glsl"])

    def test_comments_are_ignored(self):
        text = '// #include "nope.glsl"\n/*\n#include "also_nope.glsl"\n*/\n#include "yes.glsl" // trailing\n'
        self.assertEqual(parse_includes(text), ["yes.glsl"])
        self.assertEqual(strip_comments("a/*x\ny*/b").count("\n"), 1)


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_transitive_dependencies(self):
        write(self.root / "common/math.glsl", "float sq(float x){return x*x;}\n")
        write(self.root / "common/lighting.glsl", '#include "math.glsl"\n')
        write(self.root / "pbr.frag", '#include "common/lighting.glsl"\nvoid main(){}\n')
        write(self.root / "sky.vert", "void main(){}\n")
        g = build_graph(self.root)
        self.assertEqual([g.rel(s) for s in g.shaders], ["pbr.frag", "sky.vert"])
        deps = [g.rel(d) for d in g.dependencies(self.root / "pbr.frag")]
        self.assertEqual(deps, ["common/lighting.glsl", "common/math.glsl"])
        affected = [g.rel(s) for s in g.shaders_affected_by(self.root / "common/math.glsl")]
        self.assertEqual(affected, ["pbr.frag"])

    def test_circular_include_detected(self):
        write(self.root / "a.glsl", '#include "b.glsl"\n')
        write(self.root / "b.glsl", '#include "a.glsl"\n')
        write(self.root / "main.comp", '#include "a.glsl"\n')
        g = build_graph(self.root)
        self.assertEqual(len(g.cycles), 1)
        self.assertTrue(g.cycles_involving(self.root / "main.comp"))

    def test_self_include_is_cycle(self):
        write(self.root / "loop.glsl", '#include "loop.glsl"\n')
        write(self.root / "x.vert", '#include "loop.glsl"\n')
        g = build_graph(self.root)
        self.assertTrue(g.cycles)

    def test_missing_include_recorded(self):
        write(self.root / "x.frag", '#include "ghost.glsl"\n')
        g = build_graph(self.root)
        self.assertEqual(g.missing_for(self.root / "x.frag"), [((self.root / "x.frag").resolve(), "ghost.glsl")])

    def test_include_dir_resolution(self):
        inc = self.root / "external"
        write(inc / "shared.glsl", "// shared\n")
        src = self.root / "src"
        write(src / "x.frag", '#include "shared.glsl"\n')
        g = build_graph(src, [inc])
        self.assertEqual(g.missing_for(src / "x.frag"), [])
        self.assertEqual(len(g.dependencies(src / "x.frag")), 1)

    def test_json_shape(self):
        write(self.root / "h.glsl", "")
        write(self.root / "x.frag", '#include "h.glsl"\n')
        d = build_graph(self.root).to_dict()
        self.assertEqual(d["shaders"]["x.frag"]["includes"], ["h.glsl"])


if __name__ == "__main__":
    unittest.main()
