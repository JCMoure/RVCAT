import json
import unittest

from RVCAT.scheduler import _scheduler

ALU, LD, FADD, BR = 0b11, 0b1100, 0b110000, 0b1000000


def I(text, type_, oper, size, destin, s1='', s2='', const='', lat=1, ports=ALU, stride=1):
    return dict(text=text, type=type_, oper=oper, size=size, destin=destin, source1=s1, source2=s2,
                source3='', constant=const, stride=stride, lanes=1, latency=lat, ports=ports)


# my_sum, scalar, unrolled 2 times by gcc (SUM-scalar): one accumulator
MY_SUM = [I('t0 = V[i]', 'MEM', 'LOAD', 'long', 't0', 'i', 'V', lat=5, ports=LD, stride=2),
          I('sum = sum + t0', 'FLOAT', 'ADD', 'double', 'sum', 'sum', 't0', lat=2, ports=FADD),
          I('t1 = V[i+1]', 'MEM', 'LOAD', 'long', 't1', 'i', 'V', const='1', lat=5, ports=LD, stride=2),
          I('sum = sum + t1', 'FLOAT', 'ADD', 'double', 'sum', 'sum', 't1', lat=2, ports=FADD),
          I('i = i + 2', 'INT', 'ARITH', 'word', 'i', 'i', const='2'),
          I('c = i != N', 'INT', 'ARITH', 'word', 'c', 'i', 'N'),
          I('if c go back', 'BRANCH', '', '', '', 'c', ports=BR, stride=2)]


def process(N=1000, nBlocks=16, **kw):
    p = dict(name='t', Nloop=N, dispatch=6, retire=8, ROBsize=200, sched='optimal', nBlocks=nBlocks,
             blkSize=64, mPenalty=12, mIssueTime=1, nFillBuffers=16, nWriteBuffers=16, rThru=2,
             instruction_list=MY_SUM)
    p.update(kw)
    return p


def results(N=1000, **kw):
    return json.loads(_scheduler.get_results(process(N, **kw), N // 2))


class RepetitionTest(unittest.TestCase):

    def test_one_repetition_is_the_simulation_of_before(self):
        before = results()
        self.assertEqual(results(rep=1), before)
        self.assertEqual(results(rep=1, repIndependent=False, repStrides={'V': 0}), before)

    def test_dynamic_dispatch_gives_the_same_results_as_the_static_one(self):
        # the repetitions use the dynamic dispatch: without repetitions it must simulate the same
        static, dynamic = results(), results(forceDynamic=True)
        for key in ('total_iterations', 'total_instructions', 'total_cycles', 'reads',
                    'read_primary_misses', 'read_secondary_misses', 'MM_Reads'):
            self.assertEqual(dynamic[key], static[key], key)
        self.assertEqual(dynamic['critical_path']['instructions'], static['critical_path']['instructions'])

    def test_totals_count_all_the_repetitions(self):
        one, three = results(), results(rep=3, repStrides={'V': 1000})
        self.assertEqual(three['total_iterations'], 3 * one['total_iterations'])
        self.assertEqual(three['total_instructions'], 3 * one['total_instructions'])
        self.assertEqual((three['repetitions'], three['iterations_per_repetition']), (3, 500))

    def test_the_same_data_are_found_in_the_cache_in_the_next_repetitions(self):
        # N = 64 doubles: 8 blocks, the cache has 16: only the first call misses
        r = results(N=64, rep=4, repStrides={'V': 0})
        self.assertEqual(r['read_primary_misses'], 8)
        self.assertEqual([m['primary'] for m in r['rep_misses']], [8, 0, 0, 0])

    def test_data_that_do_not_fit_miss_again_in_every_repetition(self):
        # N = 1,000 doubles: 125 blocks do not fit in 16: every call misses in every block
        r = results(rep=3, repStrides={'V': 0})
        self.assertEqual([m['primary'] for m in r['rep_misses']], [125, 125, 125])

    def test_new_data_in_each_repetition(self):
        # each repetition reads the next 1,000 elements (like the rows of a matrix)
        r = results(N=64, rep=4, repStrides={'V': 64})
        self.assertEqual([m['primary'] for m in r['rep_misses']], [8, 8, 8, 8])

    def test_independent_repetitions_overlap(self):
        # one chain of additions per call: independent calls overlap, dependent ones do not
        independent = results(N=100, rep=10, repIndependent=True, nBlocks=0)
        dependent = results(N=100, rep=10, repIndependent=False, nBlocks=0)
        single = results(N=100, nBlocks=0)
        self.assertLess(independent['total_cycles'], dependent['total_cycles'])
        self.assertLess(independent['total_cycles'], 10 * single['total_cycles'])
        self.assertGreaterEqual(dependent['total_cycles'], 10 * 50 * 4)   # 2 additions of 2 cycles per iteration

    def test_timeline_rows_know_their_repetition(self):
        t = json.loads(_scheduler.get_timeline(process(N=8, rep=3, nBlocks=0), nret=60))
        reps = [row[7]['rep'] for row in t['instructions']]
        self.assertEqual(sorted(set(reps)), [0, 1, 2])
        self.assertEqual(reps, sorted(reps))
        self.assertEqual((t['repetitions'], t['iterations_per_repetition']), (3, 4))

    def test_size_limits(self):
        with self.assertRaises(ValueError):
            results(N=1000, rep=58)                 # 58 × 500 iterations × 7 instructions = 203,000 > 200,000
        with self.assertRaises(ValueError):         # 57 × (3,500 + 10 instructions of the block) = 200,070 > 200,000
            results(N=1000, rep=57, epilogue=EPILOGUE * 10)
        results(N=20, rep=50)                       # 50 × 10 × 7 = 3,500: allowed
        with self.assertRaises(ValueError):
            results(rep=0)
        with self.assertRaises(ValueError):
            results(rep=2, repStrides={'V': -1})


ST = 0b10000000
# after each call: y[j] = sum (the result of the call)
EPILOGUE = [I('Y[j] = sum', 'MEM', 'STORE', 'long', '', 'sum', 'Y', ports=ST)]


def exec_cycle(row):
    return row[2] + row[4].index('E')


class EpilogueTest(unittest.TestCase):

    def test_the_block_runs_once_after_each_call(self):
        r = results(N=100, rep=3, epilogue=EPILOGUE, repStrides={'V': 0, 'Y': 1}, nBlocks=0)
        self.assertEqual(r['total_instructions'], 3 * 50 * 7 + 3)
        self.assertEqual(r['writes'], 3)

    def test_the_store_writes_the_element_of_each_call_after_the_array_V(self):
        t = json.loads(_scheduler.get_timeline(process(N=8, rep=3, epilogue=EPILOGUE, nBlocks=0,
                                                       repStrides={'V': 8, 'Y': 1}), nret=200))
        stores = [row for row in t['instructions'] if row[1] == 7]
        v_bytes = 3 * 8 * 8                       # V: 8 doubles in each of the 3 calls
        self.assertEqual([row[6] for row in stores], [v_bytes, v_bytes + 8, v_bytes + 16])
        self.assertEqual([row[7]['rep'] for row in stores], [0, 1, 2])

    def test_the_block_waits_for_the_result_of_its_call(self):
        t = json.loads(_scheduler.get_timeline(process(N=8, rep=2, epilogue=EPILOGUE, nBlocks=0), nret=200))
        rows = t['instructions']
        for rep in (0, 1):
            last_add = max(exec_cycle(r) for r in rows if r[1] == 3 and r[7]['rep'] == rep)
            store = next(r for r in rows if r[1] == 7 and r[7]['rep'] == rep)
            self.assertGreater(exec_cycle(store), last_add)

    def test_the_exit_of_each_call_is_mispredicted(self):
        slow = results(N=100, rep=4, nBlocks=0, bPenalty=17)
        fast = results(N=100, rep=4, nBlocks=0, bPenalty=0)
        # one per call followed by another one (the exit of the last call has no effect)
        self.assertEqual(slow['branch']['exit_mispredictions'], 3)
        # it costs time, although part of the penalty is hidden: the previous call is still finishing
        self.assertGreater(slow['total_cycles'], fast['total_cycles'])
        one = results(N=100, epilogue=EPILOGUE, nBlocks=0)
        self.assertEqual(one['branch']['exit_mispredictions'], 1)


    def test_the_branch_of_an_outer_loop_after_the_block_is_mispredicted_at_the_end(self):
        # after each call: the store, j = 0, i = i + 1, c = i != N, if c go back (the outer loop)
        outer = EPILOGUE + [I('j = 0', 'INT', 'ARITH', 'word', 'j', const='0'), I('i = i + 1', 'INT', 'ARITH', 'word', 'i', 'i', const='1'),
                            I('c = i != N', 'INT', 'ARITH', 'word', 'c', 'i', 'N'), I('if c go back', 'BRANCH', '', '', '', 'c', ports=BR)]
        r = results(N=100, rep=3, epilogue=outer, nBlocks=0)
        # the exit of the inner loop in each call, and the outer branch in the last call only
        self.assertEqual(r['branch']['exit_mispredictions'], 4)
        self.assertEqual(r['total_instructions'], 3 * (50 * 7 + 5))


class ProgressTest(unittest.TestCase):

    def test_the_simulation_reports_its_progress(self):
        import RVCAT.scheduler as sch
        reports = []
        old_fn, old_every = sch._progress_function, sch.REPORT_EVERY
        sch._progress_function, sch.REPORT_EVERY = (lambda: reports.append), 0
        try:
            results(N=1000, rep=4, repStrides={'V': 0})     # dynamic dispatch
            dynamic = list(reports)
            reports.clear()
            results(N=1000)                                 # static dispatch
        finally:
            sch._progress_function, sch.REPORT_EVERY = old_fn, old_every
        for got in (dynamic, reports):
            self.assertGreater(len(got), 3)
            self.assertEqual(got, sorted(got))
            self.assertTrue(0 <= got[0] and got[-1] <= 1)
            self.assertGreater(got[-1], 0.8)


if __name__ == '__main__':
    unittest.main()
