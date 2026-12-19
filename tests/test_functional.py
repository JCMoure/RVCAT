import json
import math
import unittest

from RVCAT import functional as F
from RVCAT.program import _program
from RVCAT.scheduler import _scheduler

ALU, LD, ST, FADD, BR = 0b11, 0b100, 0b1000, 0b10000, 0b100000


def I(text, type_, oper, size, destin, s1='', s2='', s3='', const='', lat=1, ports=ALU, **kw):
    return dict(text=text, type=type_, oper=oper, size=size, destin=destin, source1=s1, source2=s2,
                source3=s3, constant=const, stride=1, lanes=1, latency=lat, ports=ports, **kw)


LOOP = [I('i = i + 1', 'INT', 'ARITH', 'word', 'i', 'i', const='1'),
        I('c = i != N', 'INT', 'ARITH', 'word', 'c', 'i', 'N'),
        I('if c go back', 'BRANCH', '', '', '', 'c', ports=BR)]

BASE = [I('tmp = V[i]', 'MEM', 'LOAD', 'word', 'tmp', 'i', 'V', lat=4, ports=LD),
        I('sum = sum + tmp', 'FLOAT', 'ADD', 'single', 'sum', 'sum', 'tmp', lat=2, ports=FADD)] + LOOP


def program(instrs, arrays=None, registers=None, seed=1, declarations=None):
    return {'instruction_list': instrs, 'declarations': declarations or [],
            'data': {'seed': seed, 'arrays': arrays or {}, 'registers': registers or {}}}


def f1(kind):
    # if (A[x] < B[x]) C[x] = A[x], with A random or sorted
    body = [I('a = A[x]', 'MEM', 'LOAD', 'word', 'a', 'x', 'A', lat=4, ports=LD),
            I('b = B[x]', 'MEM', 'LOAD', 'word', 'b', 'x', 'B', lat=4, ports=LD),
            I('t = a >= b', 'FLOAT', 'CMP', 'single', 't', 'a', 'b', lat=3, ports=FADD),
            I('if t skip 1', 'BRANCH', 'SKIP', '', '', 't', const='1', ports=BR),
            I('C[x] = a', 'MEM', 'STORE', 'word', '', 'a', 'C', 'x', ports=ST),
            I('x = x + 1', 'INT', 'ARITH', 'word', 'x', 'x', const='1'),
            I('c = x != X', 'INT', 'ARITH', 'word', 'c', 'x', 'X'),
            I('if c go back', 'BRANCH', '', '', '', 'c', ports=BR)]
    decl = [{'name': n, 'type': 'FLOAT', 'size': 'single'} for n in ('A', 'B', 'C', 'a', 'b')]
    return program(body, {'A': {'length': 'N', 'init': {'kind': kind, 'min': 0, 'max': 1}},
                          'B': {'length': 'N', 'init': {'kind': 'constant', 'value': 0.5}},
                          'C': {'length': 'N'}},
                   {'X': 'N'}, seed=3, declarations=decl)


def simulate(prog, N=400, nBlocks=0):
    proc = dict(name='t', Nloop=N, dispatch=4, retire=4, ROBsize=64, sched='optimal', nBlocks=nBlocks,
                blkSize=32, mPenalty=10, mIssueTime=1, bPenalty=10, **prog)
    return json.loads(_scheduler.get_results(proc, N))


class InterpreterTest(unittest.TestCase):

    def test_the_loop_computes_its_values(self):
        p = program(BASE, {'V': {'length': 'N', 'init': {'kind': 'range', 'start': 1, 'step': 1}}},
                    declarations=[{'name': 'V', 'type': 'FLOAT', 'size': 'single'}])
        m = F.execute(p, 10)
        self.assertEqual(m.iterations, 10)
        self.assertEqual(len(m.trace), 50)
        self.assertEqual(m.regs['sum'], 55.0)
        self.assertEqual(m.regs['i'], 10)
        # the trace: (instruction, iteration, address, outcome); V[3] is at byte 12
        self.assertEqual(m.trace[15], (0, 3, 12, None))
        self.assertEqual(m.trace[4], (4, 0, -1, True))
        self.assertEqual(m.trace[-1], (4, 9, -1, False))

    def test_single_floats_are_rounded(self):
        p = program(BASE, {'V': {'length': 'N', 'init': {'kind': 'constant', 'value': 0.1}}},
                    declarations=[{'name': 'V', 'type': 'FLOAT', 'size': 'single'}])
        s = F.execute(p, 10).regs['sum']
        exact = 0.0
        for _ in range(10):
            exact = F.to_single(exact + F.to_single(0.1))
        self.assertEqual(s, exact)
        self.assertNotEqual(s, sum([0.1] * 10))

    def test_integers_wrap_around_and_divide_as_in_c(self):
        body = [I('x = x + 100', 'INT', 'ARITH', 'byte', 'x', 'x', const='100'),
                I('q = m / d', 'INT', 'ARITH', 'word', 'q', 'm', 'd'),
                I('r = m % d', 'INT', 'ARITH', 'word', 'r', 'm', 'd')] + LOOP
        decl = [{'name': 'x', 'type': 'INT', 'size': 'byte'}]
        m = F.execute(program(body, registers={'m': -7, 'd': 2}, declarations=decl), 2)
        self.assertEqual(m.regs['x'], -56)          # 200 in a signed byte
        self.assertEqual(m.regs['q'], -3)           # truncation toward zero
        self.assertEqual(m.regs['r'], -1)

    def test_unsigned_values_and_conversions(self):
        body = [I('u = u - 1', 'INT', 'ARITH', 'word', 'u', 'u', const='1'),
                I('k = word(f)', 'INT', 'CVT', 'word', 'k', 'f'),
                I('g = single(k)', 'FLOAT', 'CVT', 'single', 'g', 'k')] + LOOP
        decl = [{'name': 'u', 'type': 'INT', 'size': 'word', 'signed': False},
                {'name': 'f', 'type': 'FLOAT', 'size': 'double'}, {'name': 'g', 'type': 'FLOAT', 'size': 'single'}]
        m = F.execute(program(body, registers={'f': -2.7}, declarations=decl), 1)
        self.assertEqual(m.regs['u'], 2**32 - 1)
        self.assertEqual(m.regs['k'], -2)
        self.assertEqual(m.regs['g'], -2.0)

    def test_errors_name_the_instruction(self):
        cases = [
            ([I('x = m / d', 'INT', 'ARITH', 'word', 'x', 'm', 'd')], {}, 'division by zero'),
            ([I('t = V[i]', 'MEM', 'LOAD', 'word', 't', 'i', 'V')], {'V': {'length': 2}}, 'out of the array'),
            ([I('x = f + i', 'INT', 'ARITH', 'word', 'x', 'f', 'i')], {}, 'mixes INT and FLOAT'),
            ([I('t[0:3] = V[i:i+3]', 'VMEM', 'LOAD', 'word', 't', 'i', 'V')], {'V': {'length': 2}}, 'out of the array'),
        ]
        for body, arrays, message in cases:
            p = program(body + LOOP, arrays, {'f': 1.5} if 'f' in body[0]['text'] else {},
                        declarations=[{'name': 'f', 'type': 'FLOAT', 'size': 'single'}])
            with self.assertRaises(F.ExecError) as e:
                F.execute(p, 4)
            self.assertIn(message, str(e.exception))
            self.assertIn('Instruction 0', str(e.exception))

    def test_a_loop_that_never_ends_is_stopped(self):
        body = [I('c = 1 + 0', 'INT', 'ARITH', 'word', 'c', const='1'),
                I('if c go back', 'BRANCH', '', '', '', 'c', ports=BR)]
        with self.assertRaises(F.ExecError) as e:
            F.execute(program(body), 4, max_steps=1000)
        self.assertIn('did not end', str(e.exception))

    def test_a_linked_list_is_visited_with_a_permutation(self):
        # p = NEXT[p] until p comes back to 0: a single cycle visits every element
        body = [I('p = NEXT[p]', 'MEM', 'LOAD', 'word', 'p', 'p', 'NEXT', lat=4, ports=LD),
                I('i = i + 1', 'INT', 'ARITH', 'word', 'i', 'i', const='1'),
                I('c = p != 0', 'INT', 'ARITH', 'word', 'c', 'p', const='0'),
                I('if c go back', 'BRANCH', '', '', '', 'c', ports=BR)]
        m = F.execute(program(body, {'NEXT': {'length': 'N', 'init': {'kind': 'permutation'}}}, seed=9), 64)
        self.assertEqual(m.iterations, 64)
        visited = {addr // 4 for s, _, addr, _ in m.trace if s == 0}
        self.assertEqual(visited, set(range(64)))

    def test_two_dimensional_arrays_are_stored_by_rows(self):
        body = [I('a = A[i][j]', 'MEM', 'LOAD', 'word', 'a', 'i', 'A', lat=4, ports=LD),
                I('j = j + 1', 'INT', 'ARITH', 'word', 'j', 'j', const='1')] + LOOP
        p = program(body, {'A': {'dims': [4, 8], 'init': {'kind': 'range'}}}, {'j': 0})
        m = F.execute(p, 3)
        # (i, j) = (0,0), (1,1), (2,2): elements 0, 9, 18
        self.assertEqual([addr // 4 for s, _, addr, _ in m.trace if s == 0], [0, 9, 18])
        self.assertEqual(m.regs['a'], 18)

    def test_the_data_are_reproducible(self):
        arrays = {'V': {'length': 'N'}, 'A': {'length': 100, 'init': {'kind': 'random', 'min': 0, 'max': 9}},
                  'S': {'length': 100, 'init': {'kind': 'sorted', 'min': 0, 'max': 999}},
                  'X': {'length': 100, 'init': {'kind': 'indexes', 'max': 10}}}
        a = F.Machine(program(BASE, arrays, seed=4), 4).arrays
        b = F.Machine(program(BASE, arrays, seed=4), 4).arrays
        c = F.Machine(program(BASE, arrays, seed=5), 4).arrays
        self.assertEqual(a['A'].values, b['A'].values)
        self.assertNotEqual(a['A'].values, c['A'].values)
        self.assertEqual(a['S'].values, sorted(a['S'].values))
        self.assertTrue(all(0 <= v < 10 for v in a['X'].values))
        # the base addresses are aligned
        self.assertTrue(all(arr.base % F.ALIGN == 0 for arr in a.values()))

    def test_fma_rounds_once(self):
        body = [I('t = a*b + z', 'FLOAT', 'FMA', 'double', 't', 'a', 'b', 'z')] + LOOP
        decl = [{'name': n, 'type': 'FLOAT', 'size': 'double'} for n in 'abzt']
        x = 1.0 + 2.0 ** -30
        m = F.execute(program(body, registers={'a': x, 'b': x, 'z': -1.0}, declarations=decl), 1)
        self.assertEqual(m.regs['t'], 2.0 ** -29 + 2.0 ** -60)      # x*x - 1, exactly
        self.assertNotEqual(m.regs['t'], x * x - 1.0)


class SimulationTest(unittest.TestCase):

    def test_the_branch_predictor_learns_sorted_data(self):
        rnd, srt = simulate(f1('random')), simulate(f1('sorted'))
        self.assertEqual(rnd['execution']['iterations'], 400)
        self.assertGreater(rnd['branch']['mispredictions_per_iteration'], 0.3)
        self.assertLess(srt['branch']['mispredictions_per_iteration'], 0.02)
        self.assertGreater(rnd['total_cycles'], 2 * srt['total_cycles'])
        # the same outcomes in both: the sorted data have the same values
        self.assertEqual(rnd['execution']['branches']['3']['taken'], srt['execution']['branches']['3']['taken'])

    def test_the_state_of_the_branch_predictor(self):
        for kind in ('random', 'sorted'):
            r = simulate(f1(kind))
            branches = r['execution']['branches']
            self.assertEqual(sum(b['mispredicted'] for b in branches.values()), r['branch']['mispredictions'])
            for s, start in (('3', 1), ('7', 3)):           # the branch of the loop starts at 3
                b, counter = branches[s], start
                self.assertEqual(len(b['history']), b['executed'])
                for digit in map(int, b['history']):
                    self.assertEqual(digit // 2, counter)
                    counter = min(3, counter + 1) if digit % 2 else max(0, counter - 1)
                self.assertEqual(sum(int(d) % 2 for d in b['history']), b['taken'])
        # the timeline gives the prediction of each branch
        proc = dict(name='t', Nloop=20, dispatch=4, retire=4, ROBsize=64, sched='optimal', nBlocks=0, bPenalty=10)
        t = json.loads(_scheduler.get_timeline({**proc, **f1('random')}, nret=60))
        for row, v in zip(t['instructions'], t['values']):
            self.assertEqual('prediction' in row[7], row[1] in (3, 7))
            if 'prediction' in row[7]:
                counter, taken = row[7]['prediction']
                self.assertEqual(taken, v['t'])
                self.assertEqual(row[7]['mispredicted'], (counter >= 2) != taken)

    def test_the_cache_sees_the_addresses_of_the_execution(self):
        body = [I('p = NEXT[p]', 'MEM', 'LOAD', 'word', 'p', 'p', 'NEXT', lat=4, ports=LD),
                I('c = p != 0', 'INT', 'ARITH', 'word', 'c', 'p', const='0'),
                I('if c go back', 'BRANCH', '', '', '', 'c', ports=BR)]
        chase = program(body, {'NEXT': {'length': 'N', 'init': {'kind': 'permutation'}}}, seed=2)
        seq = program(body, {'NEXT': {'length': 'N', 'init': {'kind': 'range', 'start': 1}}})
        seq['data']['arrays']['NEXT']['init'] = {'kind': 'list', 'values': list(range(1, 256)) + [0]}
        r_chase, r_seq = simulate(chase, 256, nBlocks=8), simulate(seq, 256, nBlocks=8)
        # a random walk misses almost always; a walk in order misses once per block (8 words)
        self.assertGreater(r_chase['read_misses'], 200)
        self.assertLessEqual(r_seq['read_misses'], 40)
        trace = json.loads(_program.get_cache_trace(seq, 256, 8, 32))
        self.assertEqual(trace['iterations'], 256)
        self.assertEqual(trace['totals']['cold'], 32)
        self.assertEqual([s['elem'] for s in trace['steps'][:3]], [0, 1, 2])

    def test_the_values_of_each_step(self):
        m = F.execute(f1('sorted'), 8)
        st = list(m.steps(8))
        self.assertEqual(st[0]['r'], [['x', 0]])
        self.assertEqual(st[0]['e'], 'A[0]')
        self.assertEqual(st[0]['w'], ['a', m.memory0['A'][0]])
        self.assertEqual(st[2], {'r': [['a', st[0]['w'][1]], ['b', 0.5]], 'w': ['t', 0]})
        self.assertEqual(st[3], {'r': [['t', 0]], 't': False})
        self.assertEqual(st[4], {'r': [['a', st[0]['w'][1]], ['x', 0]], 'e': 'C[0]', 'v': st[0]['w'][1]})
        self.assertEqual(m.memory0['C'], [0.0] * 8)            # before the execution
        self.assertEqual(len(list(m.steps())), len(m.trace))

    def test_the_names_of_the_elements_of_a_2D_array(self):
        body = [I('x = A[i][j]', 'MEM', 'LOAD', 'word', 'x', 'i', 'A', 'j', ports=LD)] + LOOP
        m = F.execute(program(body, {'A': {'dims': ['N', 3], 'init': {'kind': 'range'}}}, {'j': 2}), 4)
        self.assertEqual([s['e'] for s in m.steps() if 'e' in s][1], 'A[1][2]')

    def test_the_timeline_and_the_cache_give_the_values(self):
        proc = dict(name='t', Nloop=20, dispatch=4, retire=4, ROBsize=64, sched='optimal', nBlocks=4,
                    blkSize=32, mPenalty=10, mIssueTime=1, bPenalty=10)
        t = json.loads(_scheduler.get_timeline({**proc, **f1('random')}, nret=30))
        self.assertEqual(len(t['values']), len(t['instructions']))
        for row, v in zip(t['instructions'], t['values']):     # the same instruction in both lists
            self.assertEqual('t' in v, row[1] in (3, 7))
            self.assertEqual('v' in v, row[1] == 4)
        self.assertEqual(t['value_types']['a'], 'single')
        self.assertEqual(t['initial']['registers']['X'], 20)                  # the state before the execution
        self.assertEqual(t['initial']['arrays'][0]['values'][0], t['values'][0]['w'][1])
        c = json.loads(_program.get_cache_trace(f1('random'), 20, 4, 32))
        first, store = c['steps'][0], next(s for s in c['steps'] if s['oper'] == 'STORE')
        self.assertEqual(first['value'], c['arrays'][0]['values'][0])
        self.assertEqual(first['regs'], {'a': first['value']})
        self.assertEqual(store['value'], c['arrays'][0]['values'][store['elem']])
        self.assertEqual(c['registers']['X'], 20)

    def test_the_outputs_of_the_other_programs_do_not_change(self):
        c = json.loads(_program.get_cache_trace({'instruction_list': BASE}, 20, 4, 32))
        self.assertNotIn('registers', c)
        self.assertNotIn('value', c['steps'][0])

    def test_a_program_without_data_is_not_executed(self):
        self.assertFalse(F.is_executable({'instruction_list': BASE}))
        r = simulate({'instruction_list': BASE})
        self.assertNotIn('execution', r)


if __name__ == '__main__':
    unittest.main()
