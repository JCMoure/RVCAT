from .window   import Window, InstrState, timeline_char
from .program  import Process, _program
from .cache    import Cache
from .         import exec_graph as ex
from .         import functional
import json
import random

MEMORY_KIND = {"LOAD": 1, "STORE": 2, "PREFETCH": 3}   # instr.memory (0: not a memory instruction)
import time


# Progress of a simulation: in the browser, the worker publishes rvcatProgress(fraction), which
# sends it to the page (percentage done, time left, and the option to abort). Elsewhere, nothing.
def _progress_function():
    try:
        import js
        return getattr(js, 'rvcatProgress', None)
    except Exception:
        return None


MAX_HISTORY = 1024     # predictions of each branch given to the web (its first executions)
REPORT_EVERY = 0.2     # seconds between two reports of progress

global _scheduler

# Repetitions of the loop: at most this number of simulated instructions in all, Rep x (iterations
# x instructions of the loop + instructions of the block after each call). The time of a simulation
# grows with the simulated instructions (e.g. 20,000 iterations of 10 instructions: about 15 s in
# the browser, 4 to 5 times less natively)
MAX_REP_INSTRUCTIONS = 200000

# states of an instruction that has its result (its consumers can execute)
DONE = (InstrState.WRITE_BACK, InstrState.RETIRE)
NONE_OR_DATA = (InstrState.NONE, InstrState.WAIT_DATA)
QUEUED = ("queued_fill", "queued_line", "queued_write")   # a miss that waits to be admitted

class Scheduler:

    def __init__(self) -> None:
        self.iterations = 0
        self.window_size= 1
        self.dispWidth  = 1
        self.retrWidth  = 1
        self.sched      = "optimal"
        self.nBlocks    = 1
        self.blkSize    = 1
        self.mPenalty   = 0
        self.mIssueTime = 0
        self.nFillBuffers = 2
        self.nWriteBuffers = 2
        self.rThru = 1
        self.prefetchDistance = 0
        self.nStoreBuffers = 16
        self.sb_stores  = 0       # stores in the ROB (each one has its entry of the store buffer)
        self.sb_senior  = []      # retired stores not written into the cache yet: [d_idx, address]
        self.sb_full_cycles = 0   # cycles in which dispatch waited for a free entry
        self.sb_snapshots = []    # (timeline) occupancy of the store buffer in each cycle
        self.timeline_cache_lines = True   # (timeline) snapshots of the lines of the cache
        self.dispatch_stalls = None        # (timeline) why the dispatch stops in a cycle (the critical path)
        self.stall_branch    = None        # the mispredicted branch whose penalty is being paid
        self.sb_width   = None    # stores written into the cache per cycle (same block): store ports
        self.port_mask  = 0
        self.n_ports    = 0
        self.cache      = None
        self.window     = Window(1)
        self.num_instr  = 0
        self.n          = 0
        self.dispatched = 0
        self.pc         = 0
        self.cycles     = 0
        self.DepEdges   = []
        self.dynamic    = False   # program with conditional branches: dynamic dispatch (see below)
        self.progress_fn = None   # rvcatProgress of the browser (progress of a simulation)
        self.last_report = 0.0

    def next_cycle(self) -> int:

        xw    = self.n_ports
        rw    = self.retrWidth
        sched = self.sched != "greedy"

        issue_queue = {}
        resolved    = []   # mispredicted branches that finish their execution in this cycle
        used_ports  = {port:False for port in range(32) if (self.port_mask >> port) & 1}
        port_owner  = {}   # (the critical path) port -> the instruction that starts in it in this cycle
        ReadMisses  = []
        SecondMisses= []
        WriteMisses = []
        MMupdates   = []
        if self.cache is not None:
            MMupdates.extend(self.cache.advance(self.cycles))

        window = self.window.ordered()        # the instructions in flight, from the oldest one
        for window_idx, instr in enumerate(window):

            static_idx  = instr.s_idx
            dynamic_idx = instr.d_idx
            # (waiting_for and waiting_ports are only read in the cycles of a wait for data or for a
            # port, and they are set again in those cycles)

            if instr.state == InstrState.WRITE_BACK:
                if rw:
                    if window_idx == 0 or window[window_idx-1].state == InstrState.RETIRE:
                        instr.state    = InstrState.RETIRE
                        instr.substate = InstrState.NONE
                        rw -= 1
                        if instr.memory == 2 and self.cache is not None:
                            self.sb_stores -= 1
                            self.sb_senior.append([dynamic_idx, instr.memAddr])
                    else:
                        instr.substate = InstrState.WAIT_RETIRE
                else:
                    instr.substate = InstrState.WAIT_RETIRE

            elif instr.state == InstrState.LOAD or instr.state == InstrState.STORE:
                if self.cache is None:
                    instr.latency -= 1
                    if instr.latency <= 0:
                        instr.state = InstrState.WRITE_BACK
                        self._wake(instr)
                        instr.substate = InstrState.NONE
                        if instr.wrong and instr.memory != 3:
                            kind = "reads" if instr.memory == 1 else "writes"
                            self.wp[kind] += 1
                elif instr.substate in (
                    InstrState.WAIT_MM_REQUEST,
                    InstrState.WAIT_MM_READY,
                    InstrState.WAIT_DATA_READY,
                    InstrState.WAIT_CACHE_2ND,
                    InstrState.WAIT_RETURN_QUEUE,
                ):
                    request_state = self.cache.get_request_state(dynamic_idx)
                    if request_state in ("cancelled", "returned"):
                        self._memory_done(instr, request_state)
                    elif request_state == "return_queue":
                        instr.substate = InstrState.WAIT_RETURN_QUEUE
                        instr.exec_lat += 1
                    else:
                        instr.substate = self._cache_wait(instr, request_state)
                        instr.exec_lat += 1
                else:
                    instr.latency -= 1
                    if instr.latency <= 0:
                        access = 4 if instr.memory == 3 else instr.memory - 1   # 4: software prefetch
                        if instr.memory == 2:
                            # the store goes to the store buffer: it only requests its block (RFO);
                            # a wrong-path store never writes it
                            access = 2 if instr.wrong else 3
                        result = self.cache.request_access(
                            access,
                            instr.memAddr,
                            self.cycles,
                            dynamic_idx,
                        )
                        # prefetching: the stream of the LOAD goes on D blocks ahead (not the wrong path)
                        if instr.memory == 1 and not instr.wrong and instr.s_idx < len(_program.instruction_list):
                            self.cache.prefetch(instr.memAddr, self._stream_stride(instr, dynamic_idx))
                        if instr.wrong and instr.memory != 3:
                            kind = "reads" if instr.memory == 1 else "writes"
                            self.wp[kind] += 1
                            if result != "hit":
                                self.wp[kind[:-1] + "_misses"] += 1
                        if result != "hit" and instr.memory != 3:
                            if instr.memory == 1:
                                ReadMisses.append(dynamic_idx)
                            else:
                                WriteMisses.append(dynamic_idx)
                            if result in ("merged", "secondary"):
                                SecondMisses.append(dynamic_idx)
                        if result == "hit" or instr.memory == 2:   # a store does not wait for its block
                            instr.state = InstrState.WRITE_BACK
                            self._wake(instr)
                            instr.substate = InstrState.NONE
                        else:
                            # a secondary miss: 2 when its block gets a fill buffer (at once, if it
                            # has it), and then : until the block arrives
                            instr.miss2 = result in ("merged", "secondary")
                            instr.shown2 = result == "secondary"
                            instr.substate = (
                                InstrState.WAIT_CACHE_2ND
                                if result == "secondary"
                                else InstrState.WAIT_MM_REQUEST
                            )

            elif instr.state == InstrState.EXECUTE:
                instr.latency -= 1
                if instr.latency == 0:
                    instr.state    = InstrState.WRITE_BACK
                    self._wake(instr)
                    instr.substate = InstrState.NONE
                    if instr.mispredicted:
                        resolved.append(instr)

            elif instr.state == InstrState.DISPATCH:
                if instr.substate in NONE_OR_DATA:
                    if instr.substate == InstrState.WAIT_DATA and not instr.recheck:
                        continue       # still waiting: none of its producers has finished
                    instr.recheck  = False
                    instr.substate = InstrState.NONE
                    instr.waiting_for = []
                  
                    refs = instr.dep_refs
                    if refs is None:   # the first time: the producers that are in the window
                        if self.dynamic:   # producers found by renaming at dispatch
                            refs = [self.window.find(dep_idx) for dep_idx in instr.deps]
                        else:              # producers at fixed distances in the stream
                            refs = [self.window.get_instr(dynamic_idx - dependence_offset)
                                    for dependence_offset in self.DepEdges[static_idx]]
                        # a producer that has written its result (or left the window) stays ready
                        refs = [r for r in refs if r is not None and r.state not in DONE]
                        for r in refs:         # each producer wakes this one up when it finishes
                            if r.waiters is None:
                                r.waiters = []
                            r.waiters.append(instr)
                    else:
                        refs = [r for r in refs if r.state not in DONE]
                    instr.dep_refs = refs
                    if refs:
                        instr.substate = InstrState.WAIT_DATA
                        for instr_dep in refs:
                            if instr_dep.d_idx not in instr.waiting_for:
                                instr.waiting_for.append(instr_dep.d_idx)

                if instr.substate != InstrState.WAIT_DATA:
                    port_mask = _program[static_idx].ports
                    latency   = _program[static_idx].latency
                    required_ports= [port for port in range(32) if (port_mask >> port) & 1]
                    if not sched:  # Greedy scheduling algorithm
                      if xw:
                        for port in required_ports:
                            if not used_ports[port]:
                                used_ports[port] = True
                                port_owner[port] = dynamic_idx
                                instr.exec_cycle = self.cycles
                                instr.latency    = latency
                                instr.exec_lat  += latency
                                if instr.memory > 0:
                                    instr.state = InstrState.STORE if instr.memory == 2 else InstrState.LOAD
                                else:
                                    instr.state = InstrState.EXECUTE
                                instr.substate   = InstrState.NONE
                                instr.port_used  = port
                                instr.port_uses.append((self.cycles, port))
                                xw -= 1
                                break
                        if instr.state == InstrState.DISPATCH:
                            instr.substate  = InstrState.WAIT_RESOURCE
                            instr.waiting_ports = [
                                port for port in required_ports if used_ports[port]
                            ] or required_ports
                            instr.port_blockers = sorted({port_owner[p] for p in instr.waiting_ports if p in port_owner})
                            instr.exec_lat += 1
                      else:   # all the ports are busy (issue width = number of ports): a port conflict
                        instr.substate  = InstrState.WAIT_RESOURCE
                        instr.waiting_ports = required_ports
                        instr.port_blockers = sorted({port_owner[p] for p in required_ports if p in port_owner})
                        instr.exec_lat += 1

                    else:   # Optimal scheduling: first priority is age, second is using most ports
                      issue_queue[window_idx] = required_ports
                      instr.latency           = latency

            elif instr.state != InstrState.RETIRE:
                print("ERROR")


        if sched:  # Improved scheduling algorithm
            issd_isps = ex.old_priority(issue_queue)
            for w_idx in issue_queue:
                instr          = window[w_idx]
                instr.substate = InstrState.NONE
                if xw:
                    if w_idx in issd_isps:
                        port             = issd_isps[w_idx]
                        instr.port_used  = port
                        instr.port_uses.append((self.cycles, port))
                        used_ports[port] = True
                        port_owner[port] = instr.d_idx
                        instr.exec_cycle = self.cycles
                        if instr.memory > 0:
                            instr.state = InstrState.STORE if instr.memory == 2 else InstrState.LOAD
                        else:
                            instr.state = InstrState.EXECUTE
                        instr.exec_lat += instr.latency
                        xw -= 1
                    else:
                        instr.substate = InstrState.WAIT_RESOURCE
                        instr.waiting_ports = [
                            port for port in issue_queue[w_idx] if used_ports[port]
                        ] or issue_queue[w_idx]
                        instr.exec_lat += 1
                else:   # all the ports are busy (issue width = number of ports): a port conflict
                    instr.substate = InstrState.WAIT_RESOURCE
                    instr.waiting_ports = issue_queue[w_idx]
                    instr.exec_lat += 1
            # (the critical path) who had the ports that a waiting instruction needed (known now:
            # the optimal scheduler assigns all the ports of the cycle at once)
            for w_idx in issue_queue:
                instr = window[w_idx]
                if instr.substate == InstrState.WAIT_RESOURCE:
                    instr.port_blockers = sorted({port_owner[p] for p in instr.waiting_ports if p in port_owner})

        for branch in resolved:
            self._resolve(branch)

        if self.cache is not None:
            self._drain_store_buffer(WriteMisses)
            MMupdates.extend(self.cache.advance(self.cycles))
            # a PREFETCH is done in the cycle in which its request gets a fill buffer (W in this
            # cycle, also the cycle of its miss) or is cancelled (- in this cycle)
            # (and a secondary miss shows 2 in the cycle in which its block gets a fill buffer)
            for instr in window:
                if instr.state not in (InstrState.LOAD, InstrState.STORE) or                         instr.substate != InstrState.WAIT_MM_REQUEST:
                    continue
                request_state = self.cache.get_request_state(instr.d_idx)
                if instr.memory == 3 and request_state in ("cancelled", "returned"):
                    self._memory_done(instr, request_state)
                elif instr.miss2 and not instr.shown2 and request_state not in QUEUED:
                    instr.substate = self._cache_wait(instr, request_state)

        retires = self.retrWidth - rw
        return retires, used_ports, ReadMisses, SecondMisses, WriteMisses, MMupdates

    def _cache_wait(self, instr, request_state):
        # a miss that waits for its block: f (shown by the timeline) while it waits to be admitted;
        # then a primary miss shows ! while its request waits (MM, a dirty block) and : while the
        # block comes; a secondary miss shows 2 in the first cycle with a fill buffer, and then :
        if request_state in QUEUED:
            return InstrState.WAIT_MM_REQUEST
        if instr.miss2:
            if not instr.shown2:
                instr.shown2 = True
                return InstrState.WAIT_CACHE_2ND
            return InstrState.WAIT_DATA_READY
        if request_state == "waiting_mm":
            return InstrState.WAIT_MM_REQUEST
        if request_state == "waiting_writeback":
            return InstrState.WAIT_MM_READY
        return InstrState.WAIT_DATA_READY

    def _memory_done(self, instr, request_state):
        self.cache.consume_completion(instr.d_idx)
        instr.state = InstrState.WRITE_BACK
        self._wake(instr)
        if request_state == "cancelled":
            # a PREFETCH cancelled (a LOAD or a STORE missed while it waited for a fill buffer): it
            # is done without writing (no W), and it waits to retire
            instr.substate = InstrState.WAIT_RETIRE
            instr.pf_cancelled = True
        else:
            instr.substate = InstrState.NONE

    def _store_width(self):
        # Stores written into the cache in one cycle: as many as the ports that execute stores (the
        # union of the ports of the STORE instructions of the program), when they go to the same block
        if self.sb_width is None:
            mask = 0
            for instr in _program.instruction_list + _program.epilogue:
                if instr.type in ("MEM", "VMEM") and instr.oper == "STORE":
                    mask |= instr.ports
            self.sb_width = max(1, bin(mask).count("1"))
        return self.sb_width

    def _drain_store_buffer(self, WriteMisses):
        # The oldest retired store is written into the cache when its block is there; in the same
        # cycle, the next stores of the same block too, up to the number of store ports. If the block
        # was evicted after the store executed, it is requested again (a new write miss).
        if not self.sb_senior:
            return
        d_idx, address = self.sb_senior[0]
        block = address // self.blkSize
        if self.cache.write_store(address):
            self.sb_senior.pop(0)
            written = 1
            while self.sb_senior and written < self._store_width() and \
                    self.sb_senior[0][1] // self.blkSize == block:
                self.cache.write_store(self.sb_senior[0][1])
                self.sb_senior.pop(0)
                written += 1
        elif not self.cache.block_requested(block):
            self.cache.request_access(3, address, self.cycles, d_idx)
            WriteMisses.append(d_idx)

    def _note_dispatch_stall(self, stop, dw, last_d):
        # (timeline, the critical path) the next instruction is not dispatched in this cycle: why, and
        # the instruction that holds it back. width: the dispatch width is used (last_d, the last one
        # dispatched); rob: the ROB is full (the oldest one, that must retire); sb: the store buffer is
        # full (its oldest store); branch: the penalty of a mispredicted branch; branch-wait: a
        # mispredicted branch not resolved yet (option stall)
        window = self.window.ordered()
        if dw == 0:
            reason, blocker = "width", last_d
        elif self.window.is_full():
            reason, blocker = "rob", window[0].d_idx if window else None
        elif stop == "sb":
            stores = [i.d_idx for i in window if i.memory == 2]
            reason, blocker = "sb", self.sb_senior[0][0] if self.sb_senior else (stores[0] if stores else None)
        elif stop == "branch":
            reason, blocker = "branch", self.stall_branch
        elif stop == "branch-wait":
            reason, blocker = "branch-wait", self.blocked_by
        else:
            reason, blocker = stop or "other", None
        self.dispatch_stalls.append({"cycle": int(self.cycles), "reason": reason, "blocker": blocker})

    def _sb_full(self, instr):
        # a store needs a free entry of the store buffer to be dispatched
        if self.cache is None or not (instr.type in ("MEM", "VMEM") and instr.oper == "STORE"):
            return False
        return self.sb_stores + len(self.sb_senior) >= self.nStoreBuffers

    def _sb_snapshot(self):
        # head_state: what the oldest retired store waits for (None: nothing, its block is in the
        # cache): the state of its request for ownership (queued_fill: no free fill buffer, queued_line,
        # queued_write, waiting_mm, waiting_writeback, reading: the block is coming)
        if self.cache is not None:
            state = None
            if self.sb_senior:
                head, address = self.sb_senior[0]
                state = self.cache.get_request_state(head)
                block = address // self.blkSize
                if state is None and self.cache.block_requested(block):
                    # its block is brought by the miss of another instruction
                    state = "reading" if block in self.cache.mshrs else "queued_fill"
            self.sb_snapshots.append({
                "cycle": self.cycles,
                "stores": self.sb_stores,
                "retired": [d for d, _ in self.sb_senior],
                "head_state": state,
            })

    def _start_progress(self):
        self.progress_fn = _progress_function()
        self.last_report = time.monotonic()

    def _report(self, fraction):
        # called every cycle: reports at most every REPORT_EVERY seconds (the clock is read every 256 cycles)
        if self.progress_fn is None or self.cycles & 255:
            return
        now = time.monotonic()
        if now - self.last_report >= REPORT_EVERY:
            self.last_report = now
            self.progress_fn(min(1.0, max(0.0, fraction)))

    def _wake(self, instr):
        # instr has its result: the instructions waiting for it check their producers again
        if instr.waiters:
            for waiter in instr.waiters:
                waiter.recheck = True

    def dispatch(self):
        if self.dynamic:
            return self._dispatch_dynamic()
        dw = self.dispWidth
        stop = None
        while self.dispatched < self.n and dw and not self.window.is_full():
            static_idx = self.pc % self.num_instr
            instr_mem  = 0
            addr       = -1
            instr      = _program[static_idx]
            if self._sb_full(instr):
                self.sb_full_cycles += 1
                stop = "sb"
                break
            if instr.type in ("MEM", "VMEM") and instr.oper == "STORE" and self.cache is not None:
                self.sb_stores += 1      # the store takes an entry of the store buffer
            if instr.type == "MEM" or instr.type == "VMEM":
                instr_mem  = MEMORY_KIND.get(instr.oper, 2)
                addr       = instr.addr
                instr.addr = addr + instr.byte_stride
                if instr.access == "search":   # (no repetitions here: the first call)
                    addr = _program.search_address(instr, self.pc // self.num_instr, 0)
    
            self.window.push(self.cycles, self.pc, static_idx, instr_mem, addr)
            self.pc += 1
            dw      -= 1
            self.dispatched +=1

        if self.dispatch_stalls is not None and self.dispatched < self.n:
            self._note_dispatch_stall(stop, dw, self.pc - 1)
        self.cycles += 1

    def generate_timeline_state ( self, dynamic_idx, stages, critical_path):
        
        criticalList = []

        # Decode Stage
        decode_stage = "D"
        stages.pop(0)

        if len(critical_path) > 0:
          node = critical_path[-1]
          idx  = node[0] // 3
          stage= node[0] % 3
          if idx == dynamic_idx and stage == 0:
            if node[1] == 1:
                criticalList.append(0)  # Decode stage is in critical path
            critical_path.pop(-1)

        cycle = 1
        while stages[0] == InstrState.WAIT_DATA:
            decode_stage += timeline_char(stages[0])
            stages.pop(0)
            cycle = cycle+1
        
        # Execute Stage
        execute_stage = ""
        count = 0

        if len(critical_path) > 0:
          node = critical_path[-1]
          idx  = node[0] // 3
          stage= node[0] % 3
          if idx == dynamic_idx and stage == 1:
            count = node[1]-1
            criticalList.append(cycle)  # Execute stage is in critical path
            critical_path.pop(-1)
        
        while stages[0] != InstrState.RETIRE:
            execute_stage += timeline_char(stages[0])
            stages.pop(0)
            cycle = cycle+1
            if count > 0:
                count = count-1
                criticalList.append(cycle)  # Execute stage is in critical path
        
        # Retire Stage
        retire_stage = "R"
        if len(critical_path) > 0:
          node = critical_path[-1]
          idx  = node[0] // 3
          stage= node[0] % 3
          if idx == dynamic_idx and stage == 2:
              critical_path.pop(-1)
              if node[1] == 1:
                criticalList.append(cycle)  # Execute stage is in critical path

        return (decode_stage + execute_stage + retire_stage, criticalList)

    def generate_timeline(self, ports):
        rw              = self.retrWidth
        retired         = 0
        self.dispatched = 0
        self.cycles     = 0
        last_ret_cycle  = 0
        last_disp_cycle = 0

        timeline      = {i:[] for i in range(self.n + self.window.size + rw)}
        port_timeline = {port:[] for port in ports}
        cache_states = []
        self.fill_buffer_snapshots = []
        self.write_buffer_snapshots = []
        last_cache_state = None
        INSTR_Info    = []
        self.wait_details = []

        ExecGraph     = ex.generate_execution_graph( self.num_instr, self.n, self.window_size, self.DepEdges )

        while retired < self.n or self.sb_senior:
            retires, used_ports, _,_,_,_ = self.next_cycle()
            self._sb_snapshot()

            if self.cache is not None:
                cache_cycle = self.cycles
                if self.timeline_cache_lines:
                    cache_state = self.cache.get_state(cache_cycle)
                    cache_signature = tuple(
                        (line["valid"], line["address"], line["dirty"], line["lru"],
                         line["ready_cycle"], line["loading"])
                        for line in cache_state
                    )
                    if cache_signature != last_cache_state:
                        cache_states.append({
                            "cycle": cache_cycle,
                            "lines": cache_state,
                        })
                        last_cache_state = cache_signature
                buffer_state = self.cache.get_buffer_state()
                self.fill_buffer_snapshots.append({
                    "cycle": cache_cycle,
                    "slots": buffer_state["fill"],
                })
                self.write_buffer_snapshots.append({
                    "cycle": cache_cycle,
                    "slots": buffer_state["write"],
                })

            for port, used in used_ports.items():
                port_timeline[port].append(used)

            for i in range(retires):
                r_instr     = self.window[i]
                dynamic_idx = r_instr.d_idx
                if dynamic_idx != retired:
                    print("ERROR\n")

                disp_latency    = r_instr.disp_cycle - last_disp_cycle
                last_disp_cycle = r_instr.disp_cycle
                ret_latency     = self.cycles - last_ret_cycle
                last_ret_cycle  = self.cycles
                exec_latency    = r_instr.exec_lat

                INSTR_Info.append([
                    r_instr.exec_cycle,
                    r_instr.port_used,
                    r_instr.memAddr,
                    r_instr.port_uses,
                ])

                timeline[ dynamic_idx ].append((self.cycles, r_instr.state))

                ex.exec_graph_update ( ExecGraph, dynamic_idx, disp_latency, exec_latency, ret_latency ) 

                retired += 1
                if retired >= self.n:
                    break

            self.window.pop(retires)
            self.dispatch()

            for instr in self.window:
                if instr.substate != InstrState.NONE:
                    timeline[instr.d_idx].append((self.cycles, instr.substate))
                    if instr.substate == InstrState.WAIT_DATA:
                        self.wait_details.append({
                            "cycle": self.cycles - 1,
                            "instruction_index": instr.d_idx,
                            "reason": "data",
                            "dependencies": instr.waiting_for,
                        })
                    elif instr.substate == InstrState.WAIT_RESOURCE:
                        self.wait_details.append({
                            "cycle": self.cycles - 1,
                            "instruction_index": instr.d_idx,
                            "reason": "ports",
                            "ports": instr.waiting_ports,
                            "blockers": instr.port_blockers,
                        })
                    elif instr.substate == InstrState.WAIT_BANDWIDTH:
                        self.wait_details.append({
                            "cycle": self.cycles - 1,
                            "instruction_index": instr.d_idx,
                            "reason": "issue-bandwidth",
                        })
                    elif instr.state in (InstrState.LOAD, InstrState.STORE) and \
                            instr.substate in (
                                InstrState.WAIT_MM_REQUEST,
                                InstrState.WAIT_MM_READY,
                                InstrState.WAIT_DATA_READY,
                                InstrState.WAIT_CACHE_2ND,
                            ):
                        self.wait_details.append({
                            "cycle": self.cycles - 1,
                            "instruction_index": instr.d_idx,
                            "reason": "cache",
                            "block_address": (
                                instr.memAddr // self.blkSize
                            ) * self.blkSize,
                            "buffer_state": self.cache.get_request_state(instr.d_idx),
                        })
                    elif instr.pf_cancelled is True:
                        instr.pf_cancelled = "recorded"
                        self.wait_details.append({
                            "cycle": self.cycles - 1,
                            "instruction_index": instr.d_idx,
                            "reason": "prefetch-cancelled",
                        })
                    elif instr.substate == InstrState.WAIT_RETURN_QUEUE:
                        self.wait_details.append({
                            "cycle": self.cycles - 1,
                            "instruction_index": instr.d_idx,
                            "reason": "cache-return",
                            "block_address": (
                                instr.memAddr // self.blkSize
                            ) * self.blkSize,
                        })
                else:
                    timeline[instr.d_idx].append((self.cycles, instr.state))

        critical_path = ex.longest_path(ExecGraph)

        return timeline, port_timeline, INSTR_Info, critical_path, ExecGraph, cache_states

    def get_timeline(self, processJSON, niters: int = 3, nret=None, cache_lines: bool = True) -> str:
        # cache_lines=False: no snapshots of the lines of the cache (resource_usage.cache_state has
        # its line_count and no snapshots). They grow with cycles x lines, and a compact view of a
        # long timeline does not show them; the MM transfers and the buffers are kept

        if nret is not None and (isinstance(nret, bool) or not isinstance(nret, int) or nret < 1):
            raise ValueError("nret must be a positive integer.")
        self.timeline_cache_lines = bool(cache_lines)
        self.dispatch_stalls = []          # recorded only for the timeline
        self.stall_branch    = None

        process = Process.from_json(processJSON)
        _program.load_instruction_list(process.instruction_list)

        self.iterations = niters
        self.window_size= process.ROBsize
        self.window     = Window(process.ROBsize)
        self.DepEdges   = _program.dependence_edges
        self.dispWidth  = process.dispatch
        self.retrWidth  = process.retire
        self.mPenalty   = process.mPenalty
        self.mIssueTime = process.mIssueTime
        self.nFillBuffers = process.nFillBuffers
        self.nWriteBuffers = process.nWriteBuffers
        self.rThru = process.rThru
        self.prefetchDistance = process.prefetchDistance
        self.nStoreBuffers = process.nStoreBuffers
        self.sb_stores, self.sb_senior, self.sb_full_cycles, self.sb_snapshots = 0, [], 0, []
        self.sb_width = None
        self.sched      = process.sched
        self.blkSize    = process.blkSize
        self.nBlocks    = process.nBlocks

        _program.load_epilogue(process.epilogue)
        _program.assign_memory_addresses(process.Nloop, process.rep, process.repStrides)
        self._setup_dynamic(process)
        
        # Always creat a new cache object to reset cache state, even if nBlocks is 0 (no cache)
        if self.nBlocks > 0:
            self.cache  = Cache(
                self.nBlocks, self.blkSize, self.mPenalty, self.mIssueTime,
                record_requests=True,
                fill_buffer_count=self.nFillBuffers,
                write_buffer_count=self.nWriteBuffers,
                return_throughput=self.rThru,
                prefetch_distance=self.prefetchDistance,
            )
        else:
            self.cache = None
            
        self.num_instr  = _program.n
        # the timeline is not longer than the program: N/S iterations (with repetitions, all the calls);
        # nret only cuts a longer one
        self.timeline_iterations = max(1, process.Nloop // max(1, _program.loop_stride))
        if nret is None:
            self.n = niters*self.num_instr
        else:
            self.n = min(nret, self.timeline_iterations*self.num_instr)
        self.pc         = 0
        self.cycles     = 0
        self.dispatched = 0

        all_ports = 0
        for instr in _program.instruction_list + _program.epilogue:
            all_ports |= instr.ports
        self.port_mask = all_ports

        # list of used ports and number of used ports
        ports        = [i for i in range(32) if (all_ports >> i) & 1]
        self.n_ports = len(ports)

        if self.dynamic:
            return self._timeline_dynamic(ports, nret)

        timeline, port_timeline, INSTR_Info, critical_path, ExecGraph, cache_states = self.generate_timeline(ports)

        instructions = []    # List of timeline.instructions

        for i, cycles in timeline.items():

            if not cycles or i >= self.n:
                break

            stages, criticalList = self.generate_timeline_state( i, [s for _,s in cycles], critical_path)

            instr = [
                i // self.num_instr,   # loop iteration
                i % self.num_instr,    # instruction Index
                cycles[0][0]-1,        # starting cycle
                INSTR_Info[i][1],      # port
                stages,                # states
                criticalList,          # critical states
                INSTR_Info[i][2]       # memory address
            ]
            instructions.append(instr)   # insert new instruction in timeline structure

        timelineJson                 = {}
        timelineJson["cycles"]       = self.cycles
        timelineJson["instructions"] = instructions
        timelineJson["arrays"]       = _program.arrays
        timelineJson["critical_path_graph"] = ex.serialize_execution_graph(ExecGraph, self.n)
        timelineJson["wait_details"] = self.wait_details
        # the instructions (rows) whose results each instruction reads: fixed distances in the stream
        timelineJson["producers"] = [
            sorted({i - off for off in self.DepEdges[i % self.num_instr] if i - off >= 0})
            for i in range(len(instructions))
        ]
        timelineJson["resource_usage"] = {
            "ports": port_timeline,
            "port_owners": {
                str(port): [[] for _ in range(self.cycles)]
                for port in ports
            },
        }
        for instruction_index, info in enumerate(INSTR_Info):
            for cycle, port in info[3]:
                timelineJson["resource_usage"]["port_owners"][str(port)][cycle].append(
                    instruction_index
                )
        if self.cache is not None:
            mm_usage = [False] * self.cycles
            for request in self.cache.MEM_requests:
                request_start = request["cycle"]
                for cycle in range(request_start, request_start + self.mIssueTime):
                    if 0 <= cycle < self.cycles:
                        mm_usage[cycle] = True
            timelineJson["resource_usage"]["mm"] = mm_usage
            timelineJson["resource_usage"]["mm_requests"] = self.cache.MEM_requests
            timelineJson["resource_usage"]["cache_state"] = {
                "line_count": self.cache.CACHE_SIZE,
                "snapshots": cache_states,
            }
            timelineJson["resource_usage"]["fill_buffers"] = {
                "capacity": self.cache.FILL_BUFFER_COUNT,
                "snapshots": self.fill_buffer_snapshots,
            }
            timelineJson["resource_usage"]["write_buffers"] = {
                "capacity": self.cache.WRITE_BUFFER_COUNT,
                "snapshots": self.write_buffer_snapshots,
            }
            timelineJson["resource_usage"]["store_buffer"] = {
                "capacity": self.nStoreBuffers,
                "snapshots": self.sb_snapshots,
            }

        # the PREFETCH instructions: how each one ended, and the LOAD that used its block
        if self.cache is not None and self.cache.sw_prefetch_record:
            timelineJson["sw_prefetch"] = self.cache.sw_prefetch_timeline()
        timelineJson["dispatch_stalls"] = self.dispatch_stalls or []
        self.dispatch_stalls = None
        return json.dumps(timelineJson)

    def get_results(self, processJSON, niters: int = 3) -> str:
        self.dispatch_stalls = None        # (only the timeline records them)

        process = Process.from_json(processJSON)
        _program.load_instruction_list(process.instruction_list)

        self.iterations = niters
        self.window_size= process.ROBsize
        self.window     = Window(process.ROBsize)
        self.DepEdges   = _program.dependence_edges
        self.dispWidth  = process.dispatch
        self.retrWidth  = process.retire
        self.mPenalty   = process.mPenalty
        self.mIssueTime = process.mIssueTime
        self.nFillBuffers = process.nFillBuffers
        self.nWriteBuffers = process.nWriteBuffers
        self.rThru = process.rThru
        self.prefetchDistance = process.prefetchDistance
        self.nStoreBuffers = process.nStoreBuffers
        self.sb_stores, self.sb_senior, self.sb_full_cycles, self.sb_snapshots = 0, [], 0, []
        self.sb_width = None
        self.sched      = process.sched
        self.blkSize    = process.blkSize
        self.nBlocks    = process.nBlocks

        _program.load_epilogue(process.epilogue)
        _program.assign_memory_addresses(process.Nloop, process.rep, process.repStrides)
        self._setup_dynamic(process)
        
        if self.nBlocks > 0:
            self.cache  = Cache(
                self.nBlocks,
                self.blkSize,
                self.mPenalty,
                self.mIssueTime,
                record_requests=True,
                fill_buffer_count=self.nFillBuffers,
                write_buffer_count=self.nWriteBuffers,
                return_throughput=self.rThru,
                prefetch_distance=self.prefetchDistance,
            )
        else:
            self.cache = None

        self.num_instr  = _program.n
        self.n          = niters*self.num_instr
        self.pc         = 0
        self.cycles     = 0
        self.dispatched = 0

        retired         = 0
        last_ret_cycle  = 0
        last_disp_cycle = 0
        Reads, Writes = 0, 0
        RdMisses, WrMisses, S2Misses = 0, 0, 0
        RdPrimaryMisses, RdSecondaryMisses = 0, 0
        WrPrimaryMisses, WrSecondaryMisses = 0, 0

        all_ports = 0
        for instr in _program.instruction_list + _program.epilogue:
            all_ports |= instr.ports
        self.port_mask = all_ports

        # list of used ports and number of used ports
        ports        = [i for i in range(32) if (all_ports >> i) & 1]
        self.n_ports = len(ports)
        port_usage   = {port:0 for port in ports}

        if self.dynamic:
            return self._results_dynamic(ports)

        ExecGraph  = ex.generate_execution_graph( self.num_instr, self.n, self.window_size, self.DepEdges )

        self._start_progress()
        while retired < self.n or self.sb_senior:
            self._report(retired / self.n)
            retires, used_ports, ReadMisses, SecondMisses, WriteMisses, MMupdates = self.next_cycle()
            secondary_misses = set(SecondMisses)

            for idx in ReadMisses:
                if idx < self.n:
                    RdMisses += 1
                    if idx in secondary_misses:
                        RdSecondaryMisses += 1
                    else:
                        RdPrimaryMisses += 1

            for idx in WriteMisses:
                if idx < self.n:
                    WrMisses += 1
                    if idx in secondary_misses:
                        WrSecondaryMisses += 1
                    else:
                        WrPrimaryMisses += 1

            for idx in SecondMisses:
                if idx < self.n:
                    S2Misses += 1

            for port in ports:
                if used_ports[port]:
                   port_usage[port] += 1

            for i in range(retires):
                r_instr     = self.window[i]
                dynamic_idx = r_instr.d_idx
                if dynamic_idx != retired:
                    print("ERROR\n")

                disp_latency    = r_instr.disp_cycle - last_disp_cycle
                last_disp_cycle = r_instr.disp_cycle
                ret_latency     = self.cycles - last_ret_cycle
                last_ret_cycle  = self.cycles
                exec_latency    = r_instr.exec_lat
                ex.exec_graph_update ( ExecGraph, dynamic_idx, disp_latency, exec_latency, ret_latency )

                if r_instr.memory != 0:  # LOAD or STORE
                    if r_instr.memory == 1:  # LOAD
                        Reads += 1
                    elif r_instr.memory == 2:  # STORE
                        Writes += 1

                retired += 1
                if retired >= self.n:
                    break

            self.window.pop(retires)
            self.dispatch()

        critical_path   = ex.longest_path(ExecGraph)
        cycles_per_iter = self.cycles / self.iterations
        IPC             = self.n      / self.cycles

        out = {}
        out["total_iterations"]     = self.iterations
        out["total_instructions"]   = self.n
        out["total_cycles"]         = self.cycles
        out["ipc"]                  = IPC
        out["cycles_per_iteration"] = cycles_per_iter
        out["ports"] = {}
        for port in ports:
           usage = port_usage[port]/self.cycles
           out["ports"][str(port)] = usage*100

        mm_requests = self.cache.MEM_requests if self.cache is not None else []
        mm_reads = sum(request["operation"] != "write" for request in mm_requests)
        mm_writes = sum(request["operation"] == "write" for request in mm_requests)
        mm_busy_cycles = {
            cycle
            for request in mm_requests
            for cycle in range(request["cycle"], request["cycle"] + request["duration"])
            if 0 <= cycle < self.cycles
        }

        out["reads"]          = Reads
        out["read_misses"]    = RdMisses
        out["read_primary_misses"] = RdPrimaryMisses
        out["read_secondary_misses"] = RdSecondaryMisses
        out["writes"]         = Writes
        out["write_misses"]   = WrMisses
        out["write_primary_misses"] = WrPrimaryMisses
        out["write_secondary_misses"] = WrSecondaryMisses
        out["second_misses"]  = S2Misses
        out["MM_Reads"]       = mm_reads
        out["MM_Writes"]      = mm_writes
        out["MM_usage_percent"] = 100 * len(mm_busy_cycles) / self.cycles
        out["store_buffer_full_cycles"] = self.sb_full_cycles if self.cache is not None else 0
        if self.cache is not None and self.cache.PREFETCH_DISTANCE > 0:
            stats = dict(self.cache.prefetch_stats)
            stats["unused"] = max(0, stats["issued"] - stats["useful"] - stats["late"])
            stats["distance"] = self.cache.PREFETCH_DISTANCE
            out["prefetch"] = stats
        if self.cache is not None and self.cache.sw_prefetch_stats["executed"]:
            stats = dict(self.cache.sw_prefetch_stats)
            stats["unused"] = max(0, stats["issued"] - stats["useful"] - stats["late"])
            out["sw_prefetch"] = stats

        out["critical_path"]   = ex.critical_path_statistics_json(
            self.num_instr, _program.instruction_list, critical_path, self.iterations
        )
        return json.dumps(out)

    # ==============================================================================================
    # Programs with conditional branches ("if c skip k" inside the loop body)
    #   - the dynamic instruction stream depends on the outcome of each branch, generated with a
    #     fixed seed from its probability of being taken (reproducible);
    #   - a branch is mispredicted with its given rate, or else by a 2-bit saturating counter;
    #   - producers are found by renaming at dispatch (table variable -> last producer);
    #   - a register copy "x = y" (operation MOVE) is eliminated there: x gets the producer of y, so the
    #     copy has no latency and takes no port; it is dispatched, takes an entry of the ROB and retires;
    #   - memory addresses are computed from the iteration of each instruction;
    #   - after a misprediction, the simulation option "speculation" chooses:
    #       stall:      dispatch stops until the branch resolves, plus bPenalty cycles;
    #       wrong-path: dispatch follows the wrong path (its later branches follow their actual
    #                   direction, without nested mispredictions) until the branch resolves or
    #                   the ROB is full; then the wrong-path instructions are squashed (their
    #                   cache accesses in flight finish), and dispatch resumes after bPenalty.
    # ==============================================================================================
    # Repetitions of the loop (process.rep > 1, calls of the function): they are simulated with the
    # dynamic dispatch, one after another. Each call runs N/S iterations. If the repetitions are
    # independent (process.repIndependent), the renaming table is emptied at the start of each one:
    # every recurrence (sum, i...) starts again, so a call can overlap with the previous one; if not,
    # the chains go on across the calls. The accesses to each array advance rep_byte_stride bytes
    # in each repetition.
    def _setup_dynamic(self, process):
        self.exec = None
        branches = _program.conditional_branches()
        self.reps = process.rep
        self.rep_independent = process.repIndependent
        self.iters_rep = self.iterations
        self.rep_misses = []
        self.n_epi = len(_program.epilogue)
        self.exit_mispredictions = 0
        self.dynamic = bool(branches) or self.reps > 1 or self.n_epi > 0 or process.forceDynamic \
                       or process.data is not None \
                       or any(i.oper == "MOVE" for i in _program.instruction_list)
        if not self.dynamic:
            return
        # the exit of each call is a mispredicted branch (with repetitions, or a block after the loop)
        self.exit_mispredict = self.reps > 1 or self.n_epi > 0
        if self.reps > 1 or self.n_epi > 0 or process.forceDynamic:
            self.iters_rep = max(1, process.Nloop // _program.loop_stride)   # iterations of one call
            self.iterations = self.iters_rep * self.reps
            simulated = self.reps * (self.iters_rep * _program.n + self.n_epi)
            if self.reps > 1 and simulated > MAX_REP_INSTRUCTIONS:
                raise ValueError(f"Repetitions × (iterations × instructions of the loop + instructions of the block) "
                                 f"must be at most {MAX_REP_INSTRUCTIONS:,} (it is {simulated:,}).")
        every             = _program.instruction_list + _program.epilogue
        self.rep_bytes    = [getattr(inst, "rep_byte_stride", 0) for inst in every]
        self.skips        = dict(branches)
        self.speculation  = process.speculation
        self.bPenalty     = process.bPenalty
        self.sources      = [_program.read_variables(i) for i in range(_program.n + self.n_epi)]
        self.addr0        = [inst.addr for inst in every]
        self.rename       = {}
        self.cursor       = (0, 0)
        self.wrong_cursor = None
        self.blocked_by   = None
        self.stall_until  = 0
        self.dispatch_done= False
        self.next_d       = 0
        self.rows         = []
        self.last_squashed= []
        self.outcomes     = {b: [] for b in self.skips}
        self.rngs         = {b: random.Random(1000 + 7919 * b) for b in self.skips}
        self.counters     = {b: 1 for b in self.skips}
        self.predictions  = {}      # branch -> [[counter before the prediction, taken], ...]
        self.mispredictions = 0
        self.branches_executed = 0
        self.wp = {"dispatched": 0, "executed": 0, "squashed": 0,
                   "reads": 0, "read_misses": 0, "writes": 0, "write_misses": 0}
        if process.data is not None:
            self._setup_executable(process)

    # ==============================================================================================
    # Executable programs (with initial data): the functional execution gives the correct path, with
    # the address of each access and the outcome of each branch; dispatch follows it. Every branch,
    # also the one of the loop, is predicted by a 2-bit saturating counter. After a misprediction, dispatch
    # stops until the branch resolves (stall), or goes on along the wrong path, executed with a copy of
    # the registers and the memory (functional.Speculation). The wrong path follows the predictions of its
    # branches, which neither change the counters nor are resolved before the first one.
    # ==============================================================================================
    def _setup_executable(self, process):
        self.exec = functional.execute(process.program_json(), process.Nloop)
        self.exec_trace = self.exec.trace
        self.tpos = 0
        self.dynamic = True
        self.reps = 1
        self.exit_mispredict = False
        self.iterations = self.iters_rep = max(1, self.exec.iterations)
        self.state = self.exec.speculation() if self.speculation == "wrong-path" else None
        # at the start, the branch of a loop (backward) is predicted taken, and the other ones not taken
        self.counters = {b: 3 if b in self.exec.backward else 1 for b in self.exec.branches}

        self._find_streams()

    def _find_streams(self):
        # the hardware prefetcher of an executable program learns the stride of each LOAD from its
        # addresses: a stream is a stride seen twice in a row (0: no stream, nothing is prefetched)
        self.stream = {}
        if self.prefetchDistance <= 0:
            return
        last = {}                                    # static LOAD: (last address, last stride)
        for d, (s, _, addr, _) in enumerate(self.exec_trace):
            if MEMORY_KIND.get(_program[s].oper) == 1:
                before, stride = last.get(s, (None, None))
                now = None if before is None else addr - before
                self.stream[d] = now if now is not None and now == stride else 0
                last[s] = (addr, now)

    def _stream_stride(self, instr, dynamic_idx):
        # the stride of the LOAD for the hardware prefetcher
        if not self.dynamic or self.exec is None:
            return _program.instruction_list[instr.s_idx].byte_stride
        return self.stream.get(instr.step, 0)

    def _outcome(self, b, k):
        # outcome (taken) of conditional branch b in iteration k
        seq = self.outcomes[b]
        while len(seq) <= k:
            seq.append(self.rngs[b].random() < _program.instruction_list[b].prob)
        return seq[k]

    def _mispredicted(self, b, taken, inst):
        counter = self.counters[b]                  # 2-bit saturating counter
        self.counters[b] = min(3, counter + 1) if taken else max(0, counter - 1)
        inst.prediction = [counter, taken]
        self.predictions.setdefault(b, []).append(inst.prediction)
        return (counter >= 2) != taken

    def _rename(self, inst, instr, s):
        # the producers of an instruction, and the new producer of its destination
        inst.deps = [self.rename[v] for v in self.sources[s] if v in self.rename]
        if instr.oper == "MOVE":                  # x = y: the producer of y is now the one of x
            inst.eliminated = True
            inst.copied, inst.deps = inst.deps, []
            inst.state = InstrState.WRITE_BACK    # (nothing to execute: it only waits to retire)
            producer = self.rename.get(instr.source1)
            if producer is None:
                self.rename.pop(instr.destin, None)
            else:
                self.rename[instr.destin] = producer
        elif instr.destin:
            self.rename[instr.destin] = inst.d_idx

    def _dispatch_executable(self):
        # dispatch along the trace of the functional execution (the correct path), or along the wrong one
        dw = self.dispWidth
        stop = None
        trace = self.exec_trace
        while dw and not self.window.is_full() and not self.dispatch_done:
            if self.cycles < self.stall_until or self.blocked_by is not None:
                stop = "branch" if self.blocked_by is None else "branch-wait"
                break
            wrong = self.wrong_cursor is not None
            if wrong:
                k, s = self.wrong_cursor
                if s >= self.num_instr:            # the wrong path leaves the program
                    stop = "other"
                    break
            else:
                s, k, addr, taken = trace[self.tpos]
            instr = _program[s]
            if self._sb_full(instr):
                self.sb_full_cycles += 1
                stop = "sb"
                break
            mem = 0
            if instr.type == "MEM" or instr.type == "VMEM":
                mem = MEMORY_KIND.get(instr.oper, 2)
                if mem == 2 and self.cache is not None:
                    self.sb_stores += 1
            if wrong:
                addr, taken, nxt, step = self.state.step(s, lambda b: self.counters.get(b, 1) >= 2)
                self.wrong_cursor = (k + (nxt <= s), nxt)
                self.wp["dispatched"] += 1
            else:
                step = self.tpos
                if self.state is not None:
                    self.state.advance(step)
            if not mem:
                addr = -1
            d = self.next_d
            self.next_d += 1
            self.window.push(self.cycles, d, s, mem, addr)
            inst = self.window.last_pushed()
            inst.iteration = k
            inst.wrong     = wrong
            inst.step      = step
            self._rename(inst, instr, s)
            self.rows.append(inst)
            dw -= 1
            if wrong:
                continue
            self.tpos += 1
            if self.tpos >= len(trace):
                self.dispatch_done = True
            if taken is not None and s not in self.exec.unconditional:
                self.branches_executed += 1
                if self._mispredicted(s, taken, inst):
                    inst.mispredicted = True
                    inst.checkpoint   = dict(self.rename)
                    self.mispredictions += 1
                    if s in self.exec.backward and not taken:
                        self.exit_mispredictions += 1
                    if not self.dispatch_done:
                        if self.state is not None:
                            self.state.start()
                            at = self.exec.mispredicted_path(s, taken)
                            self.wrong_cursor = (k + (at <= s), at)
                        else:
                            self.blocked_by = d
        if self.dispatch_stalls is not None and not self.dispatch_done:
            self._note_dispatch_stall(stop, dw, self.next_d - 1)
        self.cycles += 1

    def _dispatch_dynamic(self):
        if self.exec is not None:
            return self._dispatch_executable()
        dw = self.dispWidth
        stop = None
        while dw and not self.window.is_full():
            if self.cycles < self.stall_until or self.blocked_by is not None:
                stop = "branch" if self.blocked_by is None else "branch-wait"
                break
            wrong = self.wrong_cursor is not None
            if wrong:
                k, s = self.wrong_cursor
                if k >= self.iterations:          # the wrong path leaves the loop
                    stop = "other"
                    break
            else:
                if self.dispatch_done:
                    break
                k, s = self.cursor
            instr = _program[s]
            if self._sb_full(instr):
                self.sb_full_cycles += 1
                stop = "sb"
                break
            mem, addr = 0, -1
            if instr.type == "MEM" or instr.type == "VMEM":
                mem  = MEMORY_KIND.get(instr.oper, 2)
                if mem == 2 and self.cache is not None:
                    self.sb_stores += 1
                r, kk = divmod(k, self.iters_rep) if self.reps > 1 else (0, k)   # repetition, and iteration in it
                if s >= self.num_instr:                 # the block after the call: once per call
                    kk = 0
                if instr.access == "search":
                    addr = _program.search_address(instr, kk, r)
                else:
                    addr = self.addr0[s] + kk * instr.byte_stride + r * self.rep_bytes[s]
            d = self.next_d
            self.next_d += 1
            self.window.push(self.cycles, d, s, mem, addr)
            inst = self.window.last_pushed()
            inst.iteration = k
            inst.wrong     = wrong
            self._rename(inst, instr, s)
            self.rows.append(inst)
            if wrong:
                self.wp["dispatched"] += 1
            dw -= 1

            if s in self.skips:
                taken  = self._outcome(s, k)
                target = (k, s + 1 + self.skips[s])
                actual = target if taken else (k, s + 1)
                if not wrong:
                    self.branches_executed += 1
                    if self._mispredicted(s, taken, inst):
                        inst.mispredicted = True
                        inst.checkpoint   = dict(self.rename)
                        self.mispredictions += 1
                        self.cursor = actual
                        if self.speculation == "wrong-path":
                            self.wrong_cursor = (k, s + 1) if taken else target
                        else:
                            self.blocked_by = d
                        continue
                nxt = actual
            elif s == self.num_instr - 1:      # final branch of the loop
                nxt = (k + 1, 0)
                ends = (k + 1) % self.iters_rep == 0 if (self.reps > 1 or self.n_epi) else k == self.iterations - 1
                if not wrong and ends:
                    # the last iteration of a call: the block after it, or the next call
                    nxt = (k, self.num_instr) if self.n_epi else self._next_call(k)
                    if self.exit_mispredict and not self.dispatch_done:
                        # the exit of the loop is mispredicted: the front-end goes on with the loop
                        inst.mispredicted = True
                        inst.checkpoint   = dict(self.rename)
                        self.mispredictions += 1
                        self.exit_mispredictions += 1
                        self.cursor = nxt
                        if self.speculation == "wrong-path":
                            self.wrong_cursor = (k + 1, 0)
                        else:
                            self.blocked_by = d
                        continue
            elif s >= self.num_instr:          # the block after a call
                last = s + 1 >= self.num_instr + self.n_epi
                nxt = (k, s + 1) if not last else self._next_call(k)
                if last and not wrong and instr.type == "BRANCH" and k == self.iterations - 1:
                    # the block ends with the branch of an outer loop (one call per iteration of it):
                    # it jumps back after every call but the last one, where it is mispredicted
                    inst.mispredicted = True
                    inst.checkpoint   = dict(self.rename)
                    self.mispredictions += 1
                    self.exit_mispredictions += 1
                    self.cursor = nxt
                    if self.speculation == "wrong-path":
                        self.wrong_cursor = (k + 1, 0)
                    else:
                        self.blocked_by = d
                    continue
            else:
                nxt = (k, s + 1)
            if wrong:
                self.wrong_cursor = nxt
            else:
                self.cursor = nxt

        if self.dispatch_stalls is not None and not self.dispatch_done:
            self._note_dispatch_stall(stop, dw, self.next_d - 1)
        self.cycles += 1

    def _next_call(self, k):
        # the call that contains iteration k ends: the next one starts (or the simulation ends)
        if k == self.iterations - 1:
            self.dispatch_done = True
        elif self.rep_independent:
            self.rename = {}              # a new independent call: the recurrences start again
        return (k + 1, 0)

    def _resolve(self, branch):
        # a mispredicted branch finishes: squash the wrong path, restore renaming, refill the front-end
        removed = self.window.truncate_after(branch.d_idx)
        for r in removed:
            r.squashed_cycle = self.cycles
            if r.memory == 2 and self.cache is not None:
                self.sb_stores -= 1
            if r.state != InstrState.DISPATCH and not r.eliminated:
                self.wp["executed"] += 1
            if self.cache is not None:
                self.cache.cancel(r.d_idx)
        self.wp["squashed"] += len(removed)
        self.last_squashed.extend(removed)
        if branch.checkpoint is not None:
            self.rename = branch.checkpoint
        self.wrong_cursor = None
        self.blocked_by   = None
        self.stall_until  = self.cycles + self.bPenalty
        self.stall_branch = branch.d_idx

    def _branch_statistics(self):
        return {
            "speculation": self.speculation,
            "penalty": self.bPenalty,
            "branches": self.branches_executed,
            "mispredictions": self.mispredictions,
            "mispredictions_per_iteration": self.mispredictions / self.iterations,
            "exit_mispredictions": self.exit_mispredictions,
            "wrong_path_dispatched": self.wp["dispatched"],
            "wrong_path_executed": self.wp["executed"],
            "wrong_path_reads": self.wp["reads"],
            "wrong_path_read_misses": self.wp["read_misses"],
            "wrong_path_writes": self.wp["writes"],
            "wrong_path_write_misses": self.wp["write_misses"],
        }

    def _predictor_json(self, b):
        # the 2-bit counter of a branch: its mispredictions, and its history in program order, a digit
        # for each execution: 2 x counter before the prediction + (1 if the branch was taken)
        history = self.predictions.get(b, [])
        return {"mispredicted": sum((c >= 2) != taken for c, taken in history),
                "history": "".join(str(2 * c + taken) for c, taken in history[:MAX_HISTORY])}

    def _graph_rows(self, rows):
        # rows (dispatched instructions, in order) -> input of ex.build_rows_graph
        position = {r.d_idx: i for i, r in enumerate(rows)}
        return [{"correct": not r.wrong,
                 "deps": [position[d] for d in (r.deps or []) if d in position],
                 "disp": getattr(r, "disp_lat", 0), "exec": -1 if r.eliminated else r.exec_lat, "ret": getattr(r, "ret_lat", 0)}
                for r in rows]

    def _results_dynamic(self, ports):
        port_usage = {port: 0 for port in ports}
        retired = []
        last_ret_cycle = last_disp_cycle = 0
        Reads = Writes = 0
        RdMisses = WrMisses = S2Misses = 0
        RdPrimaryMisses = RdSecondaryMisses = WrPrimaryMisses = WrSecondaryMisses = 0
        wrong_ids = lambda idx: self.rows[idx].wrong if idx < len(self.rows) else False

        self._start_progress()
        while not (self.dispatch_done and self.window.count == 0) or self.sb_senior:
            if retired:
                self._report((retired[-1].iteration + 1) / self.iterations)
            retires, used_ports, ReadMisses, SecondMisses, WriteMisses, MMupdates = self.next_cycle()
            secondary = set(SecondMisses)
            for idx in ReadMisses + WriteMisses:      # the misses of each repetition
                if not wrong_ids(idx) and idx < len(self.rows):
                    r = self.rows[idx].iteration // self.iters_rep if self.reps > 1 else 0
                    while len(self.rep_misses) <= r:
                        self.rep_misses.append({"primary": 0, "secondary": 0})
                    self.rep_misses[r]["secondary" if idx in secondary else "primary"] += 1
            for idx in ReadMisses:
                if not wrong_ids(idx):
                    RdMisses += 1
                    if idx in secondary: RdSecondaryMisses += 1
                    else:                RdPrimaryMisses += 1
            for idx in WriteMisses:
                if not wrong_ids(idx):
                    WrMisses += 1
                    if idx in secondary: WrSecondaryMisses += 1
                    else:                WrPrimaryMisses += 1
            for idx in SecondMisses:
                if not wrong_ids(idx):
                    S2Misses += 1
            for port in ports:
                if used_ports[port]:
                    port_usage[port] += 1
            for i in range(retires):
                r = self.window[i]
                r.disp_lat = r.disp_cycle - last_disp_cycle
                last_disp_cycle = r.disp_cycle
                r.ret_lat = self.cycles - last_ret_cycle
                last_ret_cycle = self.cycles
                retired.append(r)
                if r.memory == 1:   Reads += 1
                elif r.memory == 2: Writes += 1
            self.last_squashed = []
            self.window.pop(retires)
            self.dispatch()
            if self.cycles > 10**7:
                raise RuntimeError("simulation does not finish")

        rows = self._graph_rows(retired)
        ExecGraph = ex.build_rows_graph(rows, self.window_size)
        critical_path = ex.longest_path(ExecGraph)
        locate = lambda node: (retired[node // 3].iteration, retired[node // 3].s_idx)

        n = len(retired)
        out = {}
        out["total_iterations"]     = self.iterations
        out["total_instructions"]   = n
        out["total_cycles"]         = self.cycles
        out["ipc"]                  = n / self.cycles
        out["cycles_per_iteration"] = self.cycles / self.iterations
        out["ports"] = {str(port): 100 * port_usage[port] / self.cycles for port in ports}
        mm_requests = self.cache.MEM_requests if self.cache is not None else []
        mm_busy_cycles = {
            cycle for request in mm_requests
            for cycle in range(request["cycle"], request["cycle"] + request["duration"])
            if 0 <= cycle < self.cycles
        }
        out["reads"]          = Reads
        out["read_misses"]    = RdMisses
        out["read_primary_misses"] = RdPrimaryMisses
        out["read_secondary_misses"] = RdSecondaryMisses
        out["writes"]         = Writes
        out["write_misses"]   = WrMisses
        out["write_primary_misses"] = WrPrimaryMisses
        out["write_secondary_misses"] = WrSecondaryMisses
        out["second_misses"]  = S2Misses
        out["MM_Reads"]       = sum(request["operation"] != "write" for request in mm_requests)
        out["MM_Writes"]      = sum(request["operation"] == "write" for request in mm_requests)
        out["MM_usage_percent"] = 100 * len(mm_busy_cycles) / self.cycles
        out["store_buffer_full_cycles"] = self.sb_full_cycles if self.cache is not None else 0
        if self.cache is not None and self.cache.PREFETCH_DISTANCE > 0:
            stats = dict(self.cache.prefetch_stats)
            stats["unused"] = max(0, stats["issued"] - stats["useful"] - stats["late"])
            stats["distance"] = self.cache.PREFETCH_DISTANCE
            out["prefetch"] = stats
        if self.cache is not None and self.cache.sw_prefetch_stats["executed"]:
            stats = dict(self.cache.sw_prefetch_stats)
            stats["unused"] = max(0, stats["issued"] - stats["useful"] - stats["late"])
            out["sw_prefetch"] = stats
        out["branch"]         = self._branch_statistics()
        if self.exec is not None:
            out["execution"] = self.exec.state_json()
            # the operations of the algorithm (S of each loop), for programs with several loops
            ops = self.exec.operations
            out["operations"], out["cycles_per_operation"] = ops, self.cycles / ops if ops > 0 else None
            for b, branch in out["execution"]["branches"].items():
                branch.update(self._predictor_json(int(b)))
        out["repetitions"]    = self.reps
        out["iterations_per_repetition"] = self.iters_rep
        out["rep_misses"]     = (self.rep_misses + [{"primary": 0, "secondary": 0}] * self.reps)[:self.reps]
        out["critical_path"]  = ex.critical_path_statistics_json(
            self.num_instr + self.n_epi, _program.instruction_list + _program.epilogue, critical_path,
            self.iterations, locate
        ) if critical_path else {"instructions": [], "dispatch": 0, "retire": 0}
        return json.dumps(out)

    def _row_values(self, rows):
        if self.exec is None or not rows:
            return {}
        steps = list(self.exec.steps(max((r.step for r in rows if not r.wrong), default=-1) + 1))
        # paths: the iteration of each loop around the instruction (the wrong path, from its branch on)
        paths, count, before, wrong = [], [0] * len(self.exec.loops), -1, None
        for r in rows:
            if r.wrong:
                wrong = wrong or (list(count), before)
                paths.append(self.exec.advance_path(wrong[0], wrong[1], r.s_idx))
                wrong = (wrong[0], r.s_idx)
            else:
                paths.append(self.exec.advance_path(count, before, r.s_idx))
                before, wrong = r.s_idx, None
        # initial: the registers and the arrays before the execution (the panel State of the web follows
        # them step by step; the values of an array with at most 1024 elements)
        js = functional.js
        initial = {"registers": {v: js(x) for v, x in sorted(self.exec.regs0.items())},
                   "arrays": [{"name": a.name, "type": repr(a.type), "dims": a.dims,
                               **({"values": [js(v) for v in self.exec.memory0[a.name]]}
                                  if len(self.exec.memory0[a.name]) <= 1024 else {})}
                              for a in self.exec.arrays.values()]}
        return {"paths": paths, "values": [r.step if r.wrong else steps[r.step] for r in rows], "value_types": self.exec.register_types(),
                "array_types": {a.name: repr(a.type) for a in self.exec.arrays.values()}, "initial": initial}

    def _timeline_dynamic(self, ports, nret):
        # the timeline simulates the iterations of the program (N/S; with repetitions or a block after
        # the loop, _setup_dynamic has set them for all the calls), cut at nret retired instructions
        if nret is not None and self.reps == 1 and not self.n_epi and self.exec is None:
            self.iterations = self.timeline_iterations
        states        = {}
        port_timeline = {port: [] for port in ports}
        cache_states  = []
        self.fill_buffer_snapshots = []
        self.write_buffer_snapshots = []
        self.wait_details = []
        last_cache_state = None
        retired = 0
        last_retired_d = -1
        last_ret_cycle = last_disp_cycle = 0

        def record(instr):
            states.setdefault(instr.d_idx, [])
            if instr.substate != InstrState.NONE:
                states[instr.d_idx].append((self.cycles, instr.substate))
                reason = {InstrState.WAIT_DATA: "data", InstrState.WAIT_RESOURCE: "ports",
                          InstrState.WAIT_BANDWIDTH: "issue-bandwidth"}.get(instr.substate)
                if reason == "data":
                    self.wait_details.append({"cycle": self.cycles - 1, "instruction_index": instr.d_idx,
                                              "reason": reason, "dependencies": instr.waiting_for})
                elif reason == "ports":
                    self.wait_details.append({"cycle": self.cycles - 1, "instruction_index": instr.d_idx,
                                              "reason": reason, "ports": instr.waiting_ports,
                                              "blockers": instr.port_blockers})
                elif reason is not None:
                    self.wait_details.append({"cycle": self.cycles - 1, "instruction_index": instr.d_idx,
                                              "reason": reason})
                elif instr.pf_cancelled is True:
                    instr.pf_cancelled = "recorded"
                    self.wait_details.append({"cycle": self.cycles - 1, "instruction_index": instr.d_idx,
                                              "reason": "prefetch-cancelled"})
                elif instr.state in (InstrState.LOAD, InstrState.STORE) and self.cache is not None:
                    self.wait_details.append({
                        "cycle": self.cycles - 1, "instruction_index": instr.d_idx,
                        "reason": "cache-return" if instr.substate == InstrState.WAIT_RETURN_QUEUE else "cache",
                        "block_address": (instr.memAddr // self.blkSize) * self.blkSize})
            else:
                states[instr.d_idx].append((self.cycles, instr.state))

        while not (self.dispatch_done and self.window.count == 0) and (nret is None or retired < nret):
            retires, used_ports, _, _, _, _ = self.next_cycle()
            self._sb_snapshot()
            if self.cache is not None:
                if self.timeline_cache_lines:
                    cache_state = self.cache.get_state(self.cycles)
                    signature = tuple((line["valid"], line["address"], line["dirty"], line["lru"],
                                       line["ready_cycle"], line["loading"]) for line in cache_state)
                    if signature != last_cache_state:
                        cache_states.append({"cycle": self.cycles, "lines": cache_state})
                        last_cache_state = signature
                buffer_state = self.cache.get_buffer_state()
                self.fill_buffer_snapshots.append({"cycle": self.cycles, "slots": buffer_state["fill"]})
                self.write_buffer_snapshots.append({"cycle": self.cycles, "slots": buffer_state["write"]})
            for port, used in used_ports.items():
                port_timeline[port].append(used)
            for i in range(retires):
                r = self.window[i]
                r.disp_lat = r.disp_cycle - last_disp_cycle
                last_disp_cycle = r.disp_cycle
                r.ret_lat = self.cycles - last_ret_cycle
                last_ret_cycle = self.cycles
                states.setdefault(r.d_idx, []).append((self.cycles, r.state))
                last_retired_d = r.d_idx
                retired += 1
                if nret is not None and retired >= nret:
                    break
            for r in self.last_squashed:
                states.setdefault(r.d_idx, []).append((self.cycles, InstrState.SQUASHED))
            self.last_squashed = []
            self.window.pop(retires)
            self.dispatch()
            for instr in self.window:
                record(instr)
            if self.cycles > 10**6:
                raise RuntimeError("simulation does not finish")

        # The retired stores are written from the store buffer. The instructions still in flight are
        # not simulated any more: their requests to the cache are cancelled (orphans: they finish and
        # free their fill buffers), or a LOAD waiting for its data would keep its fill buffer forever,
        # and a store that misses would never get one
        if self.cache is not None and self.sb_senior:
            for instr in self.window:
                self.cache.cancel(instr.d_idx)
        drain_limit = self.cycles + 100000
        while self.sb_senior and self.cache is not None:
            if self.cycles > drain_limit:
                raise RuntimeError("the store buffer is not written into the cache")
            self.cache.advance(self.cycles)
            self._drain_store_buffer([])
            self.cache.advance(self.cycles)
            self._sb_snapshot()
            if self.timeline_cache_lines:
                cache_state = self.cache.get_state(self.cycles)
                signature = tuple((line["valid"], line["address"], line["dirty"], line["lru"],
                                   line["ready_cycle"], line["loading"]) for line in cache_state)
                if signature != last_cache_state:
                    cache_states.append({"cycle": self.cycles, "lines": cache_state})
                    last_cache_state = signature
            buffer_state = self.cache.get_buffer_state()
            self.fill_buffer_snapshots.append({"cycle": self.cycles, "slots": buffer_state["fill"]})
            self.write_buffer_snapshots.append({"cycle": self.cycles, "slots": buffer_state["write"]})
            for port in port_timeline:
                port_timeline[port].append(False)
            self.cycles += 1

        rows = self.rows[:last_retired_d + 1]
        ExecGraph = ex.build_rows_graph(self._graph_rows(rows), self.window_size)
        critical_path = ex.longest_path(ExecGraph)

        instructions = []
        for i, r in enumerate(rows):
            cycles = states.get(r.d_idx, [])
            if not cycles:
                continue
            seq = [st for _, st in cycles]
            if r.wrong:
                text = "D" + "".join(timeline_char(st) for st in seq[1:] if st != InstrState.SQUASHED) + "x"
                critical = []
            else:
                text, critical = self.generate_timeline_state(i, seq, critical_path)
            instructions.append([r.iteration, r.s_idx, cycles[0][0] - 1, r.port_used, text, critical,
                                 r.memAddr, {"wrong": r.wrong, "mispredicted": r.mispredicted,
                                             "rep": r.iteration // self.iters_rep if self.reps > 1 else 0,
                                             **({"eliminated": True} if r.eliminated else {}),
                                             **({"prediction": r.prediction} if r.prediction else {})}])

        timelineJson = {
            "cycles": self.cycles,
            "instructions": instructions,
            "arrays": _program.arrays,
            "critical_path_graph": ex.serialize_execution_graph(ExecGraph, len(rows)),
            "wait_details": self.wait_details,
            # the instructions (rows) whose results each instruction reads: found by renaming at dispatch
            "producers": [sorted(set(r.copied or r.deps or [])) for r in rows if states.get(r.d_idx)],
            "branch": self._branch_statistics(),
            # an executable program: the values that each instruction (row) reads and gives
            **self._row_values([r for r in rows if states.get(r.d_idx)]),
            "repetitions": self.reps,
            "iterations_per_repetition": self.iters_rep,
            "resource_usage": {
                "ports": port_timeline,
                "port_owners": {str(port): [[] for _ in range(self.cycles)] for port in ports},
            },
        }
        for index, r in enumerate(rows):
            for cycle, port in r.port_uses:
                if cycle < self.cycles:
                    timelineJson["resource_usage"]["port_owners"][str(port)][cycle].append(index)
        if self.cache is not None:
            mm_usage = [False] * self.cycles
            for request in self.cache.MEM_requests:
                for cycle in range(request["cycle"], request["cycle"] + self.mIssueTime):
                    if 0 <= cycle < self.cycles:
                        mm_usage[cycle] = True
            timelineJson["resource_usage"]["mm"] = mm_usage
            timelineJson["resource_usage"]["mm_requests"] = self.cache.MEM_requests
            timelineJson["resource_usage"]["cache_state"] = {"line_count": self.cache.CACHE_SIZE,
                                                             "snapshots": cache_states}
            timelineJson["resource_usage"]["fill_buffers"] = {"capacity": self.cache.FILL_BUFFER_COUNT,
                                                              "snapshots": self.fill_buffer_snapshots}
            timelineJson["resource_usage"]["write_buffers"] = {"capacity": self.cache.WRITE_BUFFER_COUNT,
                                                               "snapshots": self.write_buffer_snapshots}
            timelineJson["resource_usage"]["store_buffer"] = {"capacity": self.nStoreBuffers,
                                                              "snapshots": self.sb_snapshots}
        # the PREFETCH instructions: how each one ended, and the LOAD that used its block
        if self.cache is not None and self.cache.sw_prefetch_record:
            timelineJson["sw_prefetch"] = self.cache.sw_prefetch_timeline()
        timelineJson["dispatch_stalls"] = self.dispatch_stalls or []
        self.dispatch_stalls = None
        return json.dumps(timelineJson)

_scheduler = Scheduler()
