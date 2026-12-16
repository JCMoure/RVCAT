# Executable programs: register copies eliminated by the renaming, and the wrong path after a misprediction
import json
import unittest

from RVCAT import functional as F
from RVCAT.scheduler import _scheduler
from RVCAT.tests.test_labels import assemble, process, values


def program(source, moves=True, **data):
    instrs = assemble(source)
    for d in instrs:
        if moves and d['text'] in ('y = x', 'b = e'):
            d.update(oper='MOVE', latency=0, ports=0)
    return {'instruction_list': instrs, 'declarations': [], 'data': {'arrays': {}, 'registers': {}, **data}}


def results(p, N, **kw):
    return json.loads(_scheduler.get_results(dict(process(p, N), **kw), N))


def timeline(p, N, **kw):
    return json.loads(_scheduler.get_timeline(dict(process(p, N), **kw), N, 200))


CHAIN = '''
        x = 0
        i = 0
  Loop: y = x
        x = y + 1
        i = i + 1
        c = i < N
        if c go to Loop
'''
# a random branch that skips a load
RANDOM = '''
        s = 0
        i = 0
  Loop: x = A[i]
        c = x < T
        if c go to Sk
        y = B[x]
        s = s + y
  Sk:   i = i + 1
        c = i < N
        if c go to Loop
'''
ARRAYS = {'A': {'length': 'N', 'init': {'kind': 'random', 'min': 0, 'max': 99}},
          'B': {'length': 100, 'init': {'kind': 'range'}}}


class MoveTest(unittest.TestCase):

    def test_a_copy_has_no_latency_and_no_port(self):
        a, b = results(program(CHAIN, moves=False), 100), results(program(CHAIN), 100)
        self.assertEqual(a['execution']['registers'], b['execution']['registers'])
        self.assertEqual(a['total_instructions'], b['total_instructions'])      # (it is dispatched and retired)
        self.assertGreater(a['cycles_per_iteration'], b['cycles_per_iteration'] + 0.4)

    def test_timeline(self):
        t = timeline(program(CHAIN), 10)
        rows = t['instructions']
        copies = [i for i, r in enumerate(rows) if r[1] == 2]
        for i in copies:
            self.assertRegex(rows[i][4], r'^D-*R$')
            self.assertIsNone(rows[i][3])                                       # no port
            self.assertTrue(rows[i][7]['eliminated'])
        # the copy of the second iteration takes x from the first one, and x = y + 1 depends on it, not on the copy
        second = copies[1]
        self.assertEqual(t['producers'][second], [second - 4])
        self.assertEqual(t['producers'][second + 1], [second - 4])
        self.assertEqual(t['values'][second]['w'], ['y', 1])


class WrongPathTest(unittest.TestCase):

    def run_both(self, N=200, **kw):
        p = program(RANDOM, arrays=ARRAYS, registers={'T': 50})
        return [results(p, N, speculation=s, **kw) for s in ('stall', 'wrong-path')]

    def test_the_results_do_not_change(self):
        stall, wrong = self.run_both()
        self.assertEqual(stall['execution'], wrong['execution'])
        self.assertEqual(stall['branch']['mispredictions'], wrong['branch']['mispredictions'])
        self.assertEqual(stall['total_instructions'], wrong['total_instructions'])
        self.assertEqual(stall['branch']['wrong_path_dispatched'], 0)
        self.assertGreater(wrong['branch']['wrong_path_dispatched'], 100)
        self.assertEqual(stall['reads'], wrong['reads'])                        # (those of the correct path)

    def test_with_a_cache(self):
        stall, wrong = self.run_both(nBlocks=8)
        self.assertEqual(stall['execution'], wrong['execution'])
        self.assertGreater(wrong['branch']['wrong_path_read_misses'], 0)
        self.assertGreater(wrong['MM_Reads'], stall['MM_Reads'] - 20)

    def test_timeline(self):
        p = program(RANDOM, arrays=ARRAYS, registers={'T': 50})
        t = timeline(p, 40, speculation='wrong-path')
        rows = t['instructions']
        self.assertTrue(len(rows) == len(t['values']) == len(t['paths']) == len(t['producers']))
        branch = next(i for i, r in enumerate(rows) if r[7]['mispredicted'])
        wrong = [i for i, r in enumerate(rows) if r[7]['wrong']]
        self.assertEqual(wrong[0], branch + 1)
        self.assertTrue(all(rows[i][4].endswith('x') for i in wrong))
        self.assertNotEqual(rows[branch + 1][1], next(r[1] for r in rows[branch + 1:] if not r[7]['wrong']))
        # the values of the correct path are those of the execution
        machine = F.execute(p, 40)
        correct = [v for v, r in zip(t['values'], rows) if not r[7]['wrong']]
        self.assertEqual(correct, json.loads(json.dumps(list(machine.steps(len(correct))))))

    def test_an_error_of_the_wrong_path_is_not_an_error(self):
        # the exit of the loop is mispredicted: the wrong path reads A[N], out of the array, and divides by 0
        p = program('''
        i = N
  Loop: i = i - 1
        x = A[i]
        y = 10 / i
        c = i > 1
        if c go to Loop
        s = x + y
        s = s + 1
''', arrays={'A': values([7] * 20)})
        for d in (0, 8):
            r = results(p, 20, speculation='wrong-path', nBlocks=d)
            self.assertEqual(r['execution']['registers']['s']['value'], 18)
            self.assertGreater(r['branch']['wrong_path_dispatched'], 0)

    def test_the_wrong_path_sees_the_state_at_its_branch(self):
        m = F.execute(program('''
        i = 0
        A[i] = k
        x = A[i]
        A[i] = i
''', arrays={'A': values([1, 2])}, registers={'k': 9}), 2)
        w = m.speculation()
        w.advance(0); w.advance(1)
        w.start()
        self.assertEqual(w.step(2, None)[3]['w'], ['x', 9])
        self.assertEqual(w.step(3, None)[3]['v'], 0)
        self.assertEqual(w.step(2, None)[3]['w'], ['x', 0])                     # its own store
        self.assertEqual((w.memory['A'], m.regs['x']), ([9, 2], 9))             # not changed


if __name__ == '__main__':
    unittest.main()
