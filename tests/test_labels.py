# Executable programs with labels: "go to L" and "if c go to L" (functional.py)
import json
import random
import re
import unittest

from RVCAT import functional as F
from RVCAT.program import Program, _program
from RVCAT.scheduler import _scheduler

ALU, LD, ST, FADD, BR = 0b11, 0b100, 0b1000, 0b10000, 0b100000


def assemble(source):
    # "L1: text {S=1}" in each line -> instructions, as the program editor makes them
    out = []
    for line in source.strip().splitlines():
        m = re.match(r'^\s*(?:(\w+):)?\s*(.*?)\s*(?:\{S=(-?\d+)\})?\s*$', line)
        label, text, S = m.groups()
        d = dict(text=text, destin='', source1='', source2='', source3='', constant='', size='word',
                 lanes=1, latency=1, ports=ALU, type='INT', oper='ARITH')
        if label:
            d['label'] = label
        if 'go to' in text or 'go back' in text or 'skip' in text:
            d.update(type='BRANCH', oper='', size='', ports=BR)
            if text.startswith('if'):
                d['source1'] = text.split()[1]
            if S is not None:
                d['stride'] = int(S)
        else:
            left, right = [x.strip() for x in re.split(r'(?<![=<>!])=(?!=)', text, maxsplit=1)]
            names = re.findall(r'[A-Za-z_]\w*', right)
            if '[' in left:
                array, *index = re.findall(r'[A-Za-z_]\w*', left)
                d.update(type='MEM', oper='STORE', ports=ST, source1=names[0] if names else '', source2=array,
                         source3=index[0] if index else '')
            elif '[' in right:
                d.update(type='MEM', oper='LOAD', ports=LD, latency=4, destin=left, source1=names[1],
                         source2=names[0], source3=names[2] if len(names) > 2 else '')
            else:
                d.update(destin=left, source1=names[0] if names else '', source2=names[1] if len(names) > 1 else '')
        out.append(d)
    return out


def program(source, arrays=None, registers=None, **kw):
    return {'instruction_list': assemble(source),
            'data': {'arrays': arrays or {}, 'registers': registers or {}}, **kw}


def values(v):
    return {'length': len(v), 'init': {'kind': 'list', 'values': v}}


def process(prog, N=400, nBlocks=0, dispatch=4):
    return dict(name='t', Nloop=N, dispatch=dispatch, retire=dispatch, ROBsize=64, sched='optimal', nBlocks=nBlocks,
                blkSize=32, mPenalty=10, mIssueTime=1, bPenalty=10, **prog)


def simulate(prog, N=400, **kw):
    return json.loads(_scheduler.get_results(process(prog, N, **kw), N))


MATRIX = '''
        s = 0
        i = 0
    Li: j = 0
    Lj: x = A[i][j]
        s = s + x
        j = j + 1
        c = j < M
        if c go to Lj
        i = i + 1
        c = i < N
        if c go to Li
'''
FIND = '''
        i = 0
  Loop: c = i >= N
        if c go to end
        x = A[i]
        c = x == key
        if c go to end
        i = i + 1
        go to Loop
'''
IF_ELSE = '''
        i = 0
  Loop: x = A[i]
        c = x < T
        if c go to Less
        hi = hi + x
        go to Next
  Less: lo = lo + x
  Next: i = i + 1
        c = i < N
        if c go to Loop
'''
UNROLLED = '''
        s = 0
        i = 0
        n4 = N - 3
        c = i >= n4
        if c go to Rest
    L4: x0 = V[i]
        s = s + x0
        x1 = V[i+1]
        s = s + x1
        x2 = V[i+2]
        s = s + x2
        x3 = V[i+3]
        s = s + x3
        i = i + 4
        c = i < n4
        if c go to L4 {S=4}
  Rest: c = i >= N
        if c go to end
    L1: x0 = V[i]
        s = s + x0
        i = i + 1
        c = i < N
        if c go to L1 {S=1}
'''
SORT = '''
        i = 1
    Li: x = A[i]
        j = i - 1
    Lj: y = A[j]
        c = y <= x
        if c go to Put
        A[j+1] = y
        j = j - 1
        c = j >= 0
        if c go to Lj
   Put: A[j+1] = x
        i = i + 1
        c = i < N
        if c go to Li
'''


def matrix(N=50, M=8):
    return program(MATRIX, {'A': {'dims': [N, M], 'init': {'kind': 'range', 'start': 0, 'step': 1}}}, {'M': M})


class LabelsTest(unittest.TestCase):

    def error(self, source, text, **kw):
        with self.assertRaises(F.ExecError) as e:
            F.execute(program(source, {'A': values([1, 2, 3])}, **kw), 3)
        self.assertIn(text, str(e.exception))

    def test_nested_loops(self):
        m = F.execute(matrix(), 50)
        self.assertEqual(m.regs['s'], sum(range(400)))
        self.assertEqual(len(m.trace), 2202)
        self.assertEqual(m.operations, 400)                 # the inner loop counts 1, the outer one 0
        self.assertEqual(m.iterations, 400)
        self.assertEqual(m.loops, [(2, 10), (3, 7)])

    def test_iteration_of_each_loop(self):
        m = F.execute(matrix(3, 4), 3)
        got = [(s, p) for (s, *_), p in zip(m.trace, m.paths())]
        self.assertEqual([p for s, p in got if s < 2], [[], []])
        self.assertEqual([p for s, p in got if s == 2], [[0], [1], [2]])
        self.assertEqual([p for s, p in got if s == 3], [[i, j] for i in range(3) for j in range(4)])
        self.assertEqual([p for s, p in got if s == 10], [[0], [1], [2]])
        self.assertEqual(len({(k, s) for s, k, *_ in m.trace}), len(m.trace))    # k and s identify each one

    def test_while_with_two_conditions(self):
        A = {'A': {'length': 'N', 'init': {'kind': 'range', 'start': 0, 'step': 1}}}
        for key, i in ((30, 30), (-1, 100)):
            m = F.execute(program(FIND, A, {'key': key}), 100)
            self.assertEqual((m.regs['i'], m.operations), (i, i))
        r = simulate(program(FIND, A, {'key': 30}), 100)
        self.assertEqual(r['branch']['mispredictions'], 1)                       # the exit
        self.assertEqual(sorted(r['execution']['branches']), ['2', '5'])         # (go to: not predicted)

    def test_the_body_may_not_be_executed(self):
        prog = program(FIND.replace('i = 0', 'i = N'), {'A': values([1])}, {'key': 3})
        self.assertEqual([s for s, *_ in F.execute(prog, 1).trace], [0, 1, 2])
        r = simulate(prog, 1)
        self.assertEqual((r['total_instructions'], r['operations'], r['cycles_per_operation']), (3, 0, None))

    def test_if_else(self):
        rnd = random.Random(3)
        V = [rnd.randint(0, 99) for _ in range(200)]
        miss = []
        for data in (V, sorted(V)):
            prog = program(IF_ELSE, {'A': values(data)}, {'T': 50})
            m = F.execute(prog, 200)
            self.assertEqual((m.regs['lo'], m.regs['hi']), (sum(v for v in V if v < 50), sum(v for v in V if v >= 50)))
            self.assertEqual(m.operations, 200)
            miss.append(simulate(prog, 200)['execution']['branches']['3']['mispredicted'])
        self.assertGreater(miss[0], 60)
        self.assertLess(miss[1], 5)

    def test_unrolled_loop_with_the_rest(self):
        for n in (1, 2, 3, 4, 5, 100, 103):
            m = F.execute(program(UNROLLED, {'V': values(list(range(n)))}), n)
            self.assertEqual((m.regs['s'], m.operations), (sum(range(n)), n))

    def test_insertion_sort(self):
        rnd = random.Random(1)
        V = [rnd.randint(0, 99) for _ in range(40)]
        m = F.execute(program(SORT, {'A': values(V)}), 40)
        self.assertEqual(m.arrays['A'].values, sorted(V))
        m = F.execute(program(SORT, {'A': values(sorted(V))}), 40)
        self.assertEqual((len(m.trace), m.operations), (352, 0))

    def test_same_times_as_the_one_loop_form(self):
        loop = '''
            x = V[i]
            s = s + x
            i = i + 1
            c = i != N
            if c go back'''
        new = loop.replace('x = V[i]', 'Loop: x = V[i]').replace('go back', 'go to Loop')
        data = {'V': {'length': 'N', 'init': {'kind': 'range', 'start': 0, 'step': 1}}}
        for kw in ({}, {'nBlocks': 8}, {'dispatch': 1}):
            a, b = simulate(program(loop, data), **kw), simulate(program(new, data), **kw)
            for key in ('total_cycles', 'total_iterations', 'total_instructions', 'operations', 'critical_path', 'read_misses'):
                same = json.dumps(b[key]).replace('go to Loop', 'go back')      # (the texts are different)
                self.assertEqual(a[key], json.loads(same), key)

    def test_a_program_without_loops(self):
        m = F.execute(program('a = 3\nb = a + 4'), 1)
        self.assertEqual((m.regs['b'], m.operations, m.iterations), (7, 0, 1))

    def test_errors(self):
        self.error('go to L2', 'there is no label L2')
        self.error('L1: a = 1\nL1: b = 2', 'repeated')
        self.error('end: a = 1', 'reserved')
        self.error('a: a = 1', 'name of a variable')
        self.error('A: x = A[i]', 'name of a variable or an array')
        self.error('L1: i = i + 1\nif i < N go to L1', "'c = i < N'")
        self.error('L1: i = i + 1\nc = i < N\nif c go back', "'if c go to L'")
        self.error('a = 1', 'outer loop', rep=2)
        self.error('Out: i = 0\nIn: i = i + 1\nc = 1\nif c go to In\ngo to Out', 'loop In, iteration')

    def test_unreachable_instructions(self):
        self.assertEqual(F.execute(program('go to L\na = 1\nL: b = 2'), 1).unreachable, [1])

    def test_timeline_and_cache_trace(self):
        t = json.loads(_scheduler.get_timeline(process(matrix(3, 4), 3, nBlocks=8), 3, 60))
        paths = [p for row, p in zip(t['instructions'], t['paths']) if row[1] == 3]
        self.assertEqual(paths[:5], [[0, 0], [0, 1], [0, 2], [0, 3], [1, 0]])
        c = json.loads(_program.get_cache_trace(matrix(3, 4), 3, 8, 32))
        self.assertEqual([s['path'] for s in c['steps']], [[i, j] for i in range(3) for j in range(4)])
        self.assertEqual([s['elem'] for s in c['steps']], list(range(12)))

    def test_hardware_prefetcher(self):
        # it learns the stride of a LOAD from its addresses: a vector in order, not a linked list
        def run(source, arrays, distance):
            prog = program(source, arrays)
            p = {**process(prog, 200, nBlocks=8), 'prefetchDistance': distance, 'mPenalty': 30}
            return json.loads(_scheduler.get_results(p, 200))
        walk = 'i = 0\nL: x = V[i]\ns = s + x\ni = i + 1\nc = i < N\nif c go to L'
        chase = 'p = 0\nL: p = V[p]\nc = p != 0\nif c go to L'
        ordered = {'V': {'length': 'N', 'init': {'kind': 'range', 'start': 0, 'step': 1}}}
        chain = {'V': {'length': 'N', 'init': {'kind': 'permutation'}}}
        without, with_pf = run(walk, ordered, 0), run(walk, ordered, 2)
        self.assertGreater(with_pf['prefetch']['issued'], 10)        # 25 blocks, some dropped
        self.assertLess(with_pf['total_cycles'], without['total_cycles'])
        self.assertLess(run(chase, chain, 2)['prefetch']['issued'], 3)


class StaticAnalysisTest(unittest.TestCase):
    """The static analysis of the innermost loops, with the paths of the execution."""

    def analyze(self, prog, N=400, **kw):
        return json.loads(Program().get_performance_analysis({**process(prog, N), **kw}))

    def chains(self, a):
        return {(b['variable'], tuple(b['instructions'])): round(b['cycles'], 3) for b in a['Latency-Bounds']}

    def test_inner_loop(self):
        a = self.analyze(matrix(20, 8), 20)
        self.assertEqual([(l['label'], l['first'], l['last'], l['iterations']) for l in a['Loops']], [('Lj', 3, 7, 160)])
        self.assertEqual(self.chains(a), {('s', (4,)): 1, ('j', (5,)): 1})         # indices of the program
        self.assertEqual(a['Throughput-Bounds'][0]['instructions'], [3, 4, 5, 6, 7])
        self.assertEqual([b['index'] for b in a['Branches']], [7])
        self.assertAlmostEqual(a['MispredictionsPerIter'], 1 / 8)                  # the exit of each row
        self.assertEqual(a['OperationsPerIter'], 1)

    def test_several_loops(self):
        prog = program(UNROLLED, {'V': {'length': 'N', 'init': {'kind': 'range', 'start': 0, 'step': 1}}})
        a = self.analyze(prog, 103)
        self.assertEqual([l['label'] for l in a['Loops']], ['L4', 'L1'])
        self.assertEqual((a['Loop'], a['OperationsPerIter'], a['LatencyTime']), (0, 4, 4))   # the longest one
        a = self.analyze(prog, 103, loop=1)
        self.assertEqual((a['Loop'], a['OperationsPerIter'], a['LatencyTime']), (1, 1, 1))
        # with N = 3 the unrolled loop is not executed
        self.assertEqual([l['label'] for l in self.analyze(prog, 3)['Loops']], ['L1'])

    def test_if_else_counts_each_path(self):
        # 3 of each 4 values go to Less: its chain counts 0.75, and the other one 0.25
        prog = program(IF_ELSE, {'A': values([1, 1, 1, 9] * 50)}, {'T': 5})
        a = self.analyze(prog, 200)
        self.assertEqual(self.chains(a), {('i', (7,)): 1, ('lo', (6,)): 0.75, ('hi', (4,)): 0.25})
        self.assertEqual(a['LatencyTime'], 1)
        self.assertAlmostEqual(a['Throughput-Bounds'][0]['expected'], 0.75 * 7 + 0.25 * 8)

    def test_a_chain_with_two_paths(self):
        # p = L[p] or p = R[p]: every iteration waits for a load, whatever the path
        tree = '''
            p = 0
      Loop: c = B[i]
            if c go to Right
            p = L[p]
            go to Next
     Right: p = R[p]
      Next: i = i + 1
            c = i < N
            if c go to Loop
        '''
        n = {'length': 'N', 'init': {'kind': 'random', 'min': 0, 'max': 1}}
        a = self.analyze(program(tree, {'B': n, 'L': n, 'R': n}), 100)
        self.assertAlmostEqual(a['LatencyTime'], 4)
        self.assertEqual({b['variable'] for b in a['Latency-Bounds'] if b['bottleneck']}, {'p'})

    def test_a_chain_found_through_several_ways(self):
        # b has three chains (b, b -> e -> b, and b -> e -> t -> lt -> b): the longest one is the bound
        search = '''
            b = 0
      Loop: h = n >> 1
            e = b + h
            t = A[e]
            lt = t < key
            b = lt ? e : b
            n = n - h
            c = n > 1
            if c go to Loop
        '''
        a = self.analyze(program(search, {'A': values(list(range(256)))}, {'n': 256, 'key': 100}), 8)
        self.assertEqual(self.chains(a)[('b', (2, 3, 4, 5))], 7)
        self.assertEqual(a['LatencyTime'], 7)

    def test_exits_and_errors(self):
        a = self.analyze(program(FIND, {'A': values(list(range(100)))}, {'key': 30}), 100)
        self.assertEqual([round(w) for w in a['ExecProbability']], [0] + [1] * 7)
        self.assertEqual([b['index'] for b in a['Branches']], [2, 5])              # the two exits
        with self.assertRaises(ValueError):
            self.analyze(program('go to L\nL: b = 1'), 1)

    def test_graph(self):
        g = Program().show_graphviz(process(matrix(5, 4), 5), 2, True, True, False, True)
        self.assertIn('i1s3 [', g)
        self.assertIn('i2s7 [', g)
        self.assertNotIn('i1s0 [', g)


if __name__ == '__main__':
    unittest.main()
