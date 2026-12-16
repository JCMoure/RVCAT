from typing  import Optional
from enum    import Enum

class InstrState(Enum):
    DISPATCH        = "D"
    EXECUTE         = "E"
    LOAD            = "L"
    STORE           = "S"
    WRITE_BACK      = "W"
    RETIRE          = "R"
    WAIT_RESOURCE   = "*"
    WAIT_RETURN_QUEUE = "@"
    WAIT_RETIRE     = "-"
    WAIT_DATA       = "."
    WAIT_BANDWIDTH  = "^"
    WAIT_MM_REQUEST = "!"
    WAIT_MM_REQ_UPDT= "!"
    WAIT_MM_READY   = "#"
    WAIT_MM_RDY_UPDT= "#"
    WAIT_DATA_READY = ":"
    WAIT_CACHE_2ND  = "2"
    MM_UPDATE       = "U"
    SQUASHED        = "x"   # wrong-path instruction removed when the mispredicted branch resolves
    UNKNOWN         = "?"
    NONE            = " "

# Character of a state in the timeline: loads and stores execute like any other instruction,
# so their execution is shown with E too (LOAD and STORE are kept as states: the cache needs them)
def timeline_char(state: InstrState) -> str:
    return 'E' if state in (InstrState.LOAD, InstrState.STORE) else state.value


class InstrInstance:
    def __init__(self, dispatch_cycle: int, dynamic_idx: int, static_idx: int, mType: int, addr: int) -> None:
        self.d_idx    = dynamic_idx
        self.s_idx    = static_idx
        self.state    = InstrState.DISPATCH
        self.substate = InstrState.NONE
        self.port_used= None
        self.disp_cycle= dispatch_cycle      # clock cycle when instruction is dispatched
        self.exec_cycle= dispatch_cycle      # clock cycle when instruction beggins execution
        self.latency  = 0       # counter of cycles remainining for finishing execution
        self.memory   = mType   # 0 for non-memory instruction, 1 for load, 2 for store
        self.memAddr  = addr
        self.exec_lat = 0       # statistic of total execution latency, including waiting for resources
        self.waiting_for = []
        self.waiting_ports = []
        self.port_blockers = []    # (the critical path) the instructions that had those ports in the cycle
        self.port_uses = []
        # programs with conditional branches (dynamic dispatch)
        self.iteration = None   # loop iteration of the instruction
        self.deps     = None    # dynamic indices of its producers (renaming at dispatch)
        self.wrong    = False   # dispatched on a wrong (speculative) path
        self.mispredicted = False   # conditional branch whose prediction fails
        self.prediction = None  # a branch predicted by its 2-bit counter: [counter before it, taken]
        self.checkpoint = None  # renaming table to restore when the misprediction resolves
        self.dep_refs = None    # producers not finished yet (found once, then only checked)
        self.waiters  = None    # instructions waiting for the result of this one (they are woken up)
        self.recheck  = True    # some producer finished: check the producers again
        self.squashed_cycle = None
        self.eliminated = False # a register copy (MOVE), done by the renaming at dispatch
        self.copied   = None    # (a copy) the producer of its value
        self.step     = None    # (executable programs) its position in the trace, or on the wrong path what it reads and gives
        self.miss2 = False          # a secondary miss (its block was already requested)
        self.shown2 = False         # (it has shown its 2: from then on, :)
        self.pf_cancelled = False   # a PREFETCH cancelled (True: in the cycle it happens, for the timeline)

def __repr__(self) -> str:
        return f"{self.d_idx}: <{self.s_idx}, {self.cycle}>"

class Window:
    def __init__(self, size: int) -> None:
        self.count = 0
        self.first = 0
        self.last  = 0
        self.size  = size
        self.buffer= [None] * size
        self.by_id = {}         # dynamic index -> instruction in the window

    def is_full(self) -> bool:
        return self.count == self.size

    def is_empty(self) -> bool:
        return self.count == 0

    def get_instr(self, idx: int) -> Optional[InstrInstance]:
        first_idx = self.buffer[self.first].d_idx
        last_idx  = self.buffer[self.last-1].d_idx

        if first_idx <= idx and idx <= last_idx:
            return self.buffer[(self.first+idx-first_idx) % self.size]
        else:
            return None

    def push(self, disp_cycle:int, idx: int, instr: int, mType: int, addr: int) -> bool:
        if self.is_full():
            return False
        self.buffer[self.last] = (InstrInstance(disp_cycle, idx, instr, mType, addr))
        self.by_id[idx] = self.buffer[self.last]
        self.last = (self.last+1) % self.size
        self.count += 1
        return True

    def last_pushed(self) -> InstrInstance:
        return self.buffer[(self.last - 1) % self.size]

    def find(self, idx: int) -> Optional[InstrInstance]:
        # instruction with dynamic index idx, if it is in the window
        return self.by_id.get(idx)

    def truncate_after(self, idx: int) -> list:
        # remove (squash) the instructions younger than the one with dynamic index idx
        removed = []
        while self.count and self.buffer[(self.last - 1) % self.size].d_idx > idx:
            self.last = (self.last - 1) % self.size
            instr = self.buffer[self.last]
            self.by_id.pop(instr.d_idx, None)
            removed.append(instr)
            self.count -= 1
        removed.reverse()
        return removed

    def pop(self, n: int=1) -> bool:
        for _ in range(n):
            if self.count:
                self.by_id.pop(self.buffer[self.first].d_idx, None)
                self.first = (self.first+1) % self.size
                self.count -= 1
            else:
                return False
        return True

    def __getitem__(self, i: int) -> InstrInstance:
        if 0 <= i < self.count:
            return self.buffer[(i+self.first) % self.size]
        else:
            raise IndexError

    def ordered(self) -> list:
        # the instructions of the window, from the oldest one
        end = self.first + self.count
        if end <= self.size:
            return self.buffer[self.first:end]
        return self.buffer[self.first:] + self.buffer[:end - self.size]

    def __repr__(self) -> str:
        out = ""
        for i in range(self.count):
            out += f"{self.buffer[(i+self.first) % self.size]}\n"
        return out
