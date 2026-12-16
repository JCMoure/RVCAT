# Vector instructions of the executable programs, and the comparison of two versions (functional.py)
import json
import re
import struct
import unittest

from RVCAT import functional as F
from RVCAT.program import _program
from RVCAT.scheduler import _scheduler
from RVCAT.tests.test_labels import FADD, LD, ST, assemble as scalar, process, values

single = lambda x: struct.unpack('f', struct.pack('f', x))[0]


def var(name, type_='FLOAT', size='single', **kw):
    return dict(name=name, type=type_, size=size, **kw)


def assemble(source, arrays):
    # the instructions with lanes or ranges, as the program editor makes them (the other ones: test_labels)
    out = []
    for line in filter(str.strip, source.splitlines()):
        label, text = re.match(r'^\s*(?:(\w+):(?=\s))?\s*(.*?)\s*$', line).groups()
        if not re.search(r'\[[^\]]*:|\[\d+', text):
            out += scalar(line)
            continue
        left, right = [x.strip() for x in re.split(r'(?<![=<>!])=(?!=)', text, maxsplit=1)]
        names = [n for n in dict.fromkeys(re.findall(r'[A-Za-z_]\w*(?!\w*\()', right)) if n != 'if']
        index = lambda access: ([n for n in re.findall(r'\[([A-Za-z_]\w*)', access)] + [''])[0]
        lanes = [int(b) - int(a) + 1 for a, b in re.findall(r'\[(\d+):(\d+)\]', text)]
        d = dict(text=text, destin='', source1='', source2='', source3='', constant='', size='word', stride=0,
                 lanes=max(lanes, default=1), latency=4, ports=FADD, type='VFLOAT', oper='ADD')
        array = re.match(r'\w+', left).group()
        if label:
            d['label'] = label
        if array in arrays:
            d.update(type='VMEM', oper='STORE', ports=ST, latency=1, source1=names[0], source2=array, source3=index(left))
        elif names and names[0] in arrays:
            d.update(type='VMEM', oper='LOAD', ports=LD, destin=array, source1=index(right), source2=names[0])
        else:
            d.update(destin=array, **{f'source{i + 1}': n for i, n in enumerate(names[:3])})
        out.append(d)
    return out


def program(source, arrays=None, registers=None, declarations=(), **data):
    return {'instruction_list': assemble(source, arrays or {}), 'declarations': list(declarations),
            'data': {'arrays': arrays or {}, 'registers': registers or {}, **data}}


def run(source, N=8, **kw):
    return F.execute(program(source, **kw), N)


FLOATS = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
V = dict(arrays={'V': values(FLOATS)}, declarations=[var('V')] + [var(x) for x in ('x', 'y', 'z', 's', 'h', 'l')])

SCALAR = '''
        s = 0.0
        i = 0
  Loop: x = V[i]
        s = s + x
        i = i + 1
        c = i < N
        if c go to Loop
'''
SIMD = '''
        v[0:3] = 0.0
        i = 0
  Loop: x[0:3] = V[i:i+3]
        v[0:3] = v[0:3] + x[0:3]
        i = i + 4
        c = i < N
        if c go to Loop {S=4}
        h[0:1] = permute(v[0:3], [2, 3])
        l[0:1] = v[0:1] + h[0:1]
        h[0:1] = shuffle(l[0:1], [1, 0])
        s = l[0] + h[0]
'''


class VectorTest(unittest.TestCase):

    def test_load_operation_store(self):
        m = run('x[0:3] = V[i+4:i+7]\ny[0:3] = x[0:3] * 2\nV[i:i+3] = y[0:3]', **V)
        self.assertEqual(m.regs['x'], tuple(single(v) for v in FLOATS[4:]))
        self.assertEqual(m.arrays['V'].values[:4], [single(2 * single(v)) for v in FLOATS[4:]])
        self.assertEqual([t[2] for t in m.trace], [16, -1, 0])
        self.assertEqual([s.get('e') for s in m.steps()], ['V[4:7]', None, 'V[0:3]'])

    def test_broadcast_and_scalar_operand(self):
        m = run('x[0:3] = V[0:3]\ny[0:3] = k\nz[0:3] = x[0:3] * k + y[0:3]', registers={'k': 2.0},
                arrays=V['arrays'], declarations=V['declarations'] + [var('k')])
        self.assertEqual(m.regs['y'], (2.0,) * 4)
        self.assertEqual(m.regs['z'], tuple(single(single(v) * 2 + 2) for v in FLOATS[:4]))

    def test_shuffle_and_permute(self):
        m = run('''x[0:3] = V[0:3]
                   y[0:3] = V[4:7]
                   z[0:3] = shuffle(x[0:3], y[0:3], [0, 4, 1, 5])
                   h[0:1] = permute(x[0:3], [2, 3])''', **V)
        self.assertEqual(m.regs['z'], tuple(single(FLOATS[i]) for i in (0, 4, 1, 5)))
        self.assertEqual(m.regs['h'], tuple(single(v) for v in FLOATS[2:4]))

    def test_horizontal_sum(self):
        big = [1e8, -1e8, 1.0, 1.0]
        m = run('''x[0:3] = V[0:3]
                   h[0:1] = permute(x[0:3], [2, 3])
                   l[0:1] = x[0:1] + h[0:1]
                   h[0:1] = shuffle(l[0:1], [1, 0])
                   s = l[0] + h[0]''', N=4, arrays={'V': values(big)}, declarations=V['declarations'])
        self.assertEqual(m.regs['s'], 0.0)                      # (1e8 + 1) + (-1e8 + 1), in single: the low half plus the high one
        m = run(SCALAR, N=4, arrays={'V': values(big)}, declarations=V['declarations'])
        self.assertEqual(m.regs['s'], 2.0)

    def test_lane_0_is_a_scalar(self):
        a = dict(arrays={'A': values([5, 1, 7, 2])}, declarations=[var(n, 'INT', 'word') for n in 'xky'])
        m = run('x[0:3] = A[0:3]\nk = x[0]\ny = k + 1', **a)
        self.assertEqual((m.regs['k'], m.regs['y'], m.reads[1]), (5, 6, ['x']))
        for source, message in [('x[0:3] = A[0:3]\nk = x[0] + 1', 'move first the lane'), ('x[0:3] = A[0:3]\nk = x[1]', 'only the lane 0')]:
            with self.subTest(source), self.assertRaises(F.ExecError) as e:
                run(source, **a)
            self.assertIn(message, str(e.exception))

    def test_masks(self):
        a = dict(arrays={'A': values([5, 1, 7, 2]), 'C': values([0, 0, 0, 0])}, declarations=[var('y', 'INT', 'word')])
        m = run('''x[0:3] = A[0:3]
                   m[0:3] = x[0:3] < 4
                   C[0:3] = x[0:3] if m[0:3]
                   y[0:3] = m[0:3] ? x[0:3] : 9
                   p = any(m[0:3])
                   q = none(m[0:3])
                   r = all(m[0:3])''', **a)
        self.assertEqual(m.arrays['C'].values, [0, 1, 0, 2])
        self.assertEqual(m.regs['y'], (9, 1, 9, 2))
        self.assertEqual([m.regs[v] for v in 'pqr'], [1, 0, 0])
        self.assertEqual(list(m.steps())[2]['v'], [None, 1, None, 2])

    def test_conversions_and_parts_of_a_register(self):
        a = dict(arrays={'A': values([5, 1, 7, 2])}, declarations=[var('d', size='double'), var('x', 'INT', 'word')])
        m = run('x[0:3] = A[0:3]\nd[0:1] = double(x[2:3])\nx[2:3] = word(d[0:1])\nx[0:1] = word(d[0:1])', **a)
        self.assertEqual(m.regs['d'], (7.0, 2.0))
        self.assertEqual(m.regs['x'], (7, 2, 0, 0))             # x[2:3] keeps the lower lanes, and x[0:1] clears the upper ones
        self.assertEqual(m.reads[2:], [['d', 'x'], ['d']])

    def test_2d(self):
        a = dict(arrays={'A': {'dims': [2, 4], 'init': {'kind': 'range'}}})
        m = run('x[0:3] = A[j][0:3]', registers={'j': 1}, **a)
        self.assertEqual(m.regs['x'], (4, 5, 6, 7))
        self.assertEqual(list(m.steps())[0]['e'], 'A[1][0:3]')

    def test_errors(self):
        for source, message in [('x[0:3] = V[i+6:i+9]', 'V[9] is out of the array'),
                                ('x[0:3] = V[0:1]', '2 lanes written into 4'),
                                ('x[0:3] = V[0:3]\ny[0:1] = x[0:3] + y[0:1]', 'different numbers of lanes'),
                                ('x[0:3] = shuffle(y[0:3], z[0:3])', 'shuffle needs the lanes of the result'),
                                ('x[0:3] = shuffle(y[0:3], [0, 1, 2, 4])', 'from 0 to 3'),
                                ('x[0:3] = V[0:3]\ns = x + 1', 'x is a vector register'),
                                ('x[0:3] = V[0:3]\ns = x[0:3] + 1', 'not a vector register'),
                                ('x[0:3] = V[0:3]\ns = any(h)', 'needs the lanes'),
                                ('x[0:3] = V[0:3]\ns = sum(x[0:3])', 'no instruction that combines')]:
            with self.subTest(source), self.assertRaises(F.ExecError) as e:
                run(source, **V)
            self.assertIn(message, str(e.exception))

    def test_timing_and_json(self):
        p = program(SIMD, arrays={'V': {'init': {'kind': 'random'}}}, declarations=V['declarations'] + [var('v')])
        r = json.loads(_scheduler.get_results(process(p, 400, nBlocks=4), 400))
        self.assertEqual(r['execution']['operations'], 400)
        self.assertEqual(len(r['execution']['registers']['v']['value']), 4)
        self.assertAlmostEqual(sum(r['execution']['registers']['v']['value']), r['execution']['registers']['s']['value'], 3)
        t = json.loads(_program.get_cache_trace(p, 400, 4, 32))
        self.assertEqual(t['steps'][1]['elem'], 4)
        self.assertEqual(len(t['steps'][1]['value']), 4)


class CompareTest(unittest.TestCase):
    DATA = dict(arrays={'V': {'init': {'kind': 'random'}}}, declarations=V['declarations'] + [var('v')], results=['s'])

    def test_scalar_and_vector(self):
        r = F.compare(program(SCALAR, **self.DATA), program(SIMD, **self.DATA), 400)
        self.assertEqual(r['result'], 'close')                  # another order of the sums, another rounding
        self.assertEqual((r['a']['operations'], r['b']['operations']), (400, 400))
        self.assertLess(r['results'][0]['max_rel'], 1e-5)
        json.dumps(r)

    def test_a_wrong_version(self):
        wrong = program(SIMD.replace('i = i + 4', 'i = i + 8'), **self.DATA)
        r = F.compare(program(SCALAR, **self.DATA), wrong, 400)
        self.assertEqual(r['result'], 'different')

    def test_arrays_written(self):
        a = dict(arrays={'A': {'init': {'kind': 'range'}}, 'C': {}}, declarations=[var('y', 'INT', 'word')])
        scalar = program('i = 0\nL: x = A[i]\nC[i] = x\ni = i + 1\nc = i < N\nif c go to L', **a)
        bad = program('i = 0\nL: x[0:3] = A[i:i+3]\ny[0:3] = shuffle(x[0:3], [0, 2, 1, 3])\nC[i:i+3] = y[0:3]\ni = i + 4\nc = i < N\nif c go to L', **a)
        self.assertEqual(F.compare(scalar, scalar, 8)['result'], 'equal')
        item, = F.compare(scalar, bad, 8)['results']
        self.assertEqual((item['name'], item['result'], item['differ'], item['at'], item['a'], item['b']), ('C', 'different', 4, 1, 1, 2))

    def test_overlapping_copy(self):
        # V[i+1] = V[i]: the vector version reads the old values
        a = dict(arrays={'V': {'length': 'N+1', 'init': {'kind': 'range'}}})
        scalar = program('i = 0\nL: x = V[i]\nV[i+1] = x\ni = i + 1\nc = i < N\nif c go to L', **a)
        vector = program('i = 0\nL: x[0:3] = V[i:i+3]\nV[i+1:i+4] = x[0:3]\ni = i + 4\nc = i < N\nif c go to L', **a)
        self.assertEqual(F.compare(scalar, vector, 8)['result'], 'different')

    def test_errors_and_other_data(self):
        r = F.compare(program(SCALAR, **self.DATA), program(SIMD, **self.DATA), 398)
        self.assertEqual(r['program'], 'b')
        self.assertIn('out of the array', r['error'])
        other = program(SCALAR, seed=2, **self.DATA)
        self.assertEqual(F.compare(program(SCALAR, **self.DATA), other, 8)['inputs'], ['V'])
        self.assertEqual(F.compare(program(SCALAR, **self.DATA), program('i = 0', **{**self.DATA, 'arrays': {}}), 8)['result'], 'missing')
        self.assertIsNone(F.compare(program('i = 0'), program('i = 0'), 8)['result'])


if __name__ == '__main__':
    unittest.main()
