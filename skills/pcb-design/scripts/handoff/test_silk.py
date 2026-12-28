import ast
import math
from pathlib import Path
from types import SimpleNamespace
import unittest


class Label:
    def SetTextAngleDegrees(self, angle):
        self.angle = angle

    def SetPosition(self, position):
        self.position = position

    def bounds(self):
        x, y = self.position
        return x - .5, y - .5, x + .5, y + .5


class SilkPlacement(unittest.TestCase):
    def setUp(self):
        self.box = (0, 0, 4, 4)
        self.side = dict(pad=[], silk=[], crt=[('U1', self.box)])
        script = Path(__file__).with_name('silk.py')
        tree = ast.parse(script.read_text())
        names = {'place', 'gap', 'hit', 'nearest_is_own', 'legal'}
        tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        self.env = dict(k=SimpleNamespace(VECTOR2I=lambda x, y: (x, y)), MM=float,
                        bb=Label.bounds, obst={0: self.side}, math=math,
                        PAD_GAP=.15, TXT_GAP=.15, inside=lambda box: True)
        exec(compile(tree, str(script), 'exec'), self.env)

    def test_surrounded(self):
        self.env['inside'] = lambda box: min(box) >= 0 and max(box) <= 4
        self.assertFalse(self.env['place'](Label(), 0, {'U1'}, self.box))
        self.assertEqual(self.side['silk'], [])

    def test_room_outside(self):
        self.assertTrue(self.env['place'](Label(), 0, {'U1'}, self.box))
        self.assertGreaterEqual(self.env['gap'](self.side['silk'][0], self.box), .149)


if __name__ == '__main__':
    unittest.main()
