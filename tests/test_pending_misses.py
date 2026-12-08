import json
import unittest

from RVCAT.cache import Cache
from RVCAT.scheduler import Scheduler
from RVCAT.tests.test_sw_prefetch import I


class PendingMissesTest(unittest.TestCase):
    # the misses that wait for a fill buffer: by age, the LOADs and STOREs before the prefetches

    def test_a_load_takes_the_request_of_a_waiting_prefetch_of_its_block(self):
        cache = Cache(4, 32, MissLatency=12, MissIssueTime=1, fill_buffer_count=1)
        cache.request_access(0, 0, 0, 1)            # the LOAD takes the only fill buffer
        cache.request_access(4, 64, 0, 2)           # the PREFETCH waits for it
        cache.advance(1)
        self.assertEqual(cache.request_access(0, 64, 1, 3), "miss")     # a primary miss
        self.assertEqual(cache.get_request_state(2), "cancelled")
        self.assertEqual(cache.sw_prefetch_stats["cancelled"], 1)
        self.assertEqual(cache.sw_prefetch_stats["late"], 0)
        self.assertEqual(cache.get_request_state(3), "queued_fill")
        entry = cache.pending_misses[0]
        self.assertNotIn("prefetch", entry)
        self.assertEqual([w["instruction_index"] for w in entry["waiters"]], [3])

    def test_a_load_that_joins_a_waiting_miss_is_a_secondary_miss(self):
        cache = Cache(4, 32, MissLatency=12, MissIssueTime=1, fill_buffer_count=1)
        cache.request_access(0, 0, 0, 1)
        cache.request_access(0, 64, 0, 2)           # it waits for the fill buffer
        self.assertEqual(cache.request_access(0, 68, 0, 3), "merged")
        self.assertEqual(cache.get_request_state(3), "queued_fill")

    def test_the_misses_are_admitted_loads_first_by_age(self):
        cache = Cache(4, 32, MissLatency=12, MissIssueTime=1, fill_buffer_count=1)
        cache.request_access(0, 0, 0, 1)            # it takes the only fill buffer
        cache.advance(0)
        cache.request_access(3, 128, 0, 5)          # a STORE of the store buffer misses first
        cache.request_access(0, 64, 0, 9)           # then a younger LOAD
        cache.request_access(0, 256, 0, 7)          # and an older one
        cache.request_access(4, 192, 0, 2)          # and a PREFETCH: after all of them
        # the LOADs first, by age; then the stores of the store buffer; then the prefetches
        self.assertEqual([e["block"] for e in cache.pending_misses], [8, 2, 4, 6])

    def test_the_timeline_shows_2_when_the_block_gets_its_fill_buffer(self):
        p = {"Nloop": 6, "ROBsize": 64, "dispatch": 4, "retire": 4, "sched": "optimal", "rep": 1,
             "nBlocks": 4, "blkSize": 32, "mPenalty": 12, "mIssueTime": 1, "bPenalty": 10,
             "nFillBuffers": 1, "nWriteBuffers": 1, "rThru": 2,
             "instruction_list": [I("MEM", "LOAD", "word", "t", "i", "A", latency=4, stride=32, lanes=1),
                                  I("MEM", "LOAD", "word", "u", "i", "A", latency=4, stride=32, lanes=1),
                                  I("INT", "ARITH", "word", "i", "i", const="1"),
                                  I("BRANCH", "", "", "", "i", stride=1, ports=2)]}
        t = json.loads(Scheduler().get_timeline(p, 6))
        rows = t["instructions"]
        for first, second in ((4, 5), (8, 9)):     # both LOADs wait for the only fill buffer
            a, b = rows[first], rows[second]
            states = b[4]
            self.assertIn("!", states)              # (f: it waits to be admitted)
            col2 = b[2] + states.index("2")
            self.assertEqual(states.count("2"), 1)
            self.assertNotIn("!", states[states.index("2"):])            # then : until the block
            self.assertEqual(a[4][col2 - a[2]], "!")                     # the cycle of the admission
            self.assertEqual(a[4][col2 - a[2] + 1], ":")


if __name__ == "__main__":
    unittest.main()
