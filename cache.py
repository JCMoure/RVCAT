import numpy as np


class Cache:

  def __init__(self, cache_sz, block_sz, MissLatency=10, MissIssueTime=4,
               record_requests=False, fill_buffer_count=2, write_buffer_count=2,
               return_throughput=1, prefetch_distance=0):
    for name, count in (
      ("fill_buffer_count", fill_buffer_count),
      ("write_buffer_count", write_buffer_count),
      ("return_throughput", return_throughput),
    ):
      if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 32:
        raise ValueError(f"{name} must be an integer between 1 and 32.")

    self.CACHE_SIZE = cache_sz
    self.BLOCK_SIZE = block_sz
    self.MEM_latency = MissLatency
    self.MEM_issue_time = MissIssueTime
    self.record_requests = record_requests
    self.FILL_BUFFER_COUNT = fill_buffer_count
    self.WRITE_BUFFER_COUNT = write_buffer_count
    self.RETURN_THROUGHPUT = return_throughput
    # Prefetching (stream, per LOAD instruction): an access of a LOAD to block B requests block
    # B + D (B - D for a backward access); 0: no prefetching. A prefetch is admitted after the demand
    # misses, only if a fill buffer and a line are free (and no demand miss waits): otherwise it is
    # dropped
    if isinstance(prefetch_distance, bool) or not isinstance(prefetch_distance, int) or not 0 <= prefetch_distance <= 16:
      raise ValueError("prefetch_distance must be an integer between 0 and 16.")
    self.PREFETCH_DISTANCE = prefetch_distance

    self.TAGS = np.zeros(cache_sz, dtype=np.uint32)
    self.LRU = np.zeros(cache_sz, dtype=np.uint32)
    self.VALID = np.zeros(cache_sz, dtype=np.uint32)
    self.MODIFIED = np.zeros(cache_sz, dtype=np.uint32)
    self.LOADING = [False] * cache_sz
    self.READY_CYCLE = [None] * cache_sz
    self.PREFETCHED = [False] * cache_sz      # a block brought by a prefetch, not used yet
    self.PREFETCHED_BY = [None] * cache_sz    # (the timeline) the PREFETCH instruction that brought it
    self.reset()

  def reset(self):
    self.next_mm_issue_cycle = 0
    self.MEM_requests = []
    self.mshrs = {}
    self.pending_misses = []
    self.write_buffers = []
    self.mm_queue = []
    self.instruction_requests = {}
    self.fill_buffer_slots = {}
    self.write_buffer_slots = {}
    self.return_waiters = {}
    self.return_queue = []
    self.returned_instructions = []
    self.last_advance_cycle = None
    self.last_return_cycle = None
    self.protected_lines_this_cycle = set()
    # (the critical path) the last fill buffer freed: { cycle, block, instruction_index (the
    # instruction whose data freed it; None: nobody waited) }
    self.last_fill_release = None
    self.prefetch_queue = []
    # prefetches admitted, used in time (the LOAD hits), late (the LOAD waits for the block on the
    # way), dropped (no free fill buffer or line); not used = issued - useful - late
    self.prefetch_stats = {"issued": 0, "useful": 0, "late": 0, "dropped": 0}
    self.prefetch_dropped = set()           # blocks whose prefetch was dropped (and never issued later)
    # software prefetches (PREFETCH instructions): executed, requests sent to MM (issued), and of
    # those, used in time (useful) and late; not used = issued - useful - late
    self.sw_prefetch_stats = {"executed": 0, "issued": 0, "useful": 0, "late": 0, "cancelled": 0}
    # (the timeline) each PREFETCH instruction: how it ended (redundant: its block was in the cache or
    # on the way; cancelled; unused: its request went to MM and no LOAD used the block; useful: a LOAD
    # hit in it; late: a LOAD waited for its request) and the LOAD that used its block (the first one)
    self.sw_prefetch_record = {}

    for line in range(self.CACHE_SIZE):
      self.LRU[line] = line
      self.VALID[line] = 0
      self.MODIFIED[line] = 0
      self.LOADING[line] = False
      self.READY_CYCLE[line] = None
      self.PREFETCHED[line] = False
      self.PREFETCHED_BY[line] = None

  def search(self, block):
    for line in range(self.CACHE_SIZE):
      if self.VALID[line] == 1 and self.TAGS[line] == block:
        return line
    return -1

  def updateLRU(self, line):
    previous = self.LRU[line]
    for index in range(self.CACHE_SIZE):
      if self.LRU[index] > previous:
        self.LRU[index] -= 1
    self.LRU[line] = self.CACHE_SIZE - 1

  def _line_for_miss(self):
    reserved_lines = {entry["line"] for entry in self.mshrs.values()}
    candidates = [
      line for line in range(self.CACHE_SIZE)
      if line not in reserved_lines and line not in self.protected_lines_this_cycle
    ]
    if not candidates:
      return None
    return min(candidates, key=lambda line: self.LRU[line])

  def _enqueue_read(self, entry):
    entry["state"] = "queued"
    self.mm_queue.append({
      "operation": entry["operation"],
      "address": entry["address"],
      "duration": self.MEM_issue_time,
      "mshr_block": entry["block"],
      "instruction_indices": [waiter["instruction_index"] for waiter in entry["waiters"]],
      "prefetch": bool(entry.get("prefetch")),
      "prefetch_index": entry.get("prefetch_index"),
    })

  def request_access(self, access_type, address, current_cycle, instruction_index):
    block = address // self.BLOCK_SIZE
    block_address = block * self.BLOCK_SIZE
    line = self.search(block)

    # access_type: 0 load, 1 store that waits for its block and writes it, 2 store of a wrong
    # (speculative) path, 3 store of the store buffer: 2 and 3 request the block for ownership (RFO)
    # but nobody waits for it (they do not use the return throughput) and they do not write it: a
    # store of the store buffer writes its block later (write_store). 4: a software prefetch
    # (PREFETCH instruction): if the block is not in the cache nor on the way, it requests it like a
    # miss, and it is done when its request gets a fill buffer (_admit); nobody waits for the block
    if access_type == 4:
      self.sw_prefetch_stats["executed"] += 1
      if line >= 0 or self.block_requested(block):
        if line >= 0 and not self.LOADING[line]:
          self.updateLRU(line)
        self.instruction_requests.pop(instruction_index, None)
        self.sw_prefetch_record[instruction_index] = {"outcome": "redundant"}
        return "hit"
      self.pending_misses.append({
        "block": block,
        "address": block_address,
        "operation": "read",
        "waiters": [{"instruction_index": instruction_index, "access_type": 4}],
        "requested_cycle": current_cycle,
        "prefetch": "sw",
        "prefetch_index": instruction_index,    # the PREFETCH instruction (for the timeline)
      })
      self.instruction_requests[instruction_index] = {"state": "queued", "block": block, "access_type": 4}
      return "miss"

    if line >= 0 and not self.LOADING[line]:
      if access_type == 1:
        self.MODIFIED[line] = 1
      if self.PREFETCHED[line] and access_type == 0:   # a block brought in time by a prefetch
        self._prefetch_stats(self.PREFETCHED[line])["useful"] += 1
        self._prefetch_used(self.PREFETCHED_BY[line], instruction_index, "useful")
        self.PREFETCHED[line] = False
        self.PREFETCHED_BY[line] = None
      self.instruction_requests.pop(instruction_index, None)
      self.updateLRU(line)
      return "hit"

    waiter = {
      "instruction_index": instruction_index,
      "access_type": access_type,
    }

    if block in self.mshrs:
      entry = self.mshrs[block]
      if entry.get("prefetch") and not entry["waiters"] and access_type == 0:
        self._prefetch_stats(entry["prefetch"])["late"] += 1   # the block of a prefetch, still on the way
        self._prefetch_used(entry.get("prefetch_index"), instruction_index, "late")
      entry["waiters"].append(waiter)
      if "request_record" in entry:
        entry["request_record"]["instruction_indices"].append(instruction_index)
      self.instruction_requests[instruction_index] = {
        "state": entry["state"],
        "block": block,
        "access_type": access_type,
      }
      return "secondary"

    for entry in self.pending_misses:
      if entry["block"] == block:
        self.instruction_requests[instruction_index] = {
          "state": "queued",
          "block": block,
          "access_type": access_type,
        }
        if self._sw_prefetch_only(entry):
          # the block of software prefetches that wait for a fill buffer: the LOAD or the STORE takes
          # the request (a primary miss, with its priority), and the prefetches are cancelled
          self._cancel_prefetch_waiters(entry)
          for key in ("prefetch", "prefetch_index"):
            entry.pop(key, None)
          entry["operation"] = "read" if access_type == 0 else "read_for_write"
          entry["requested_cycle"] = current_cycle
          entry["waiters"].append(waiter)
          self._sort_pending()
          return "miss"
        entry["waiters"].append(waiter)
        # (a secondary miss to a block that waits to be admitted: it gets the fill buffer with it)
        self.instruction_requests[instruction_index]["merged"] = True
        self._sort_pending()
        return "merged"

    self.pending_misses.append({
      "block": block,
      "address": block_address,
      "operation": "read" if access_type == 0 else "read_for_write",
      "waiters": [waiter],
      "requested_cycle": current_cycle,
    })
    self._sort_pending()
    self.instruction_requests[instruction_index] = {
      "state": "queued",
      "block": block,
      "access_type": access_type,
    }
    return "miss"

  def get_request_state(self, instruction_index):
    request = self.instruction_requests.get(instruction_index)
    if request is None:
      return None
    if request["state"] in ("return_queue", "returned", "cancelled"):
      return request["state"]
    block = request["block"]
    if block in self.mshrs:
      state = self.mshrs[block]["state"]
      return "waiting_mm" if state == "queued" else state
    entry = next(
      (miss for miss in self.pending_misses if miss["block"] == block),
      None,
    )
    # (the misses are admitted in order: one behind another one that waits also waits for a fill
    # buffer, since a fill buffer that is freed goes to the oldest one)
    if entry is None or len(self.fill_buffer_slots) >= self.FILL_BUFFER_COUNT or             entry is not self.pending_misses[0]:
      return "queued_fill"
    line = self._line_for_miss()
    if line is None:
      return "queued_line"
    if self.VALID[line] and self.MODIFIED[line] and \
            len(self.write_buffers) >= self.WRITE_BUFFER_COUNT:
      return "queued_write"
    return "queued_fill"

  def cancel(self, instruction_index):
    # The instruction was squashed (wrong path): its access in flight finishes and installs the
    # block, but nobody waits for it, so its completion is consumed automatically.
    request = self.instruction_requests.get(instruction_index)
    if request is None:
      return
    if request["state"] in ("returned", "cancelled"):
      self.consume_completion(instruction_index)
    else:
      request["orphan"] = True

  def consume_completion(self, instruction_index):
    request = self.instruction_requests.get(instruction_index)
    if request is not None and request["state"] == "cancelled":     # a cancelled PREFETCH
      self.instruction_requests.pop(instruction_index)
      return True
    if request is None or request["state"] != "returned":
      return False
    self.instruction_requests.pop(instruction_index)
    line = self.search(request["block"])
    if line >= 0:
      if request["access_type"] == 1:
        self.MODIFIED[line] = 1
    return_fill = self.return_waiters.get(request["block"])
    if return_fill is not None:
      return_fill["instruction_indices"].discard(instruction_index)
      if not return_fill["instruction_indices"]:
        self.return_waiters.pop(request["block"])
        self.fill_buffer_slots.pop(request["block"])
        self._fill_released(request["block"], instruction_index)
    return True

  def _prefetch_used(self, prefetch_index, load_index, outcome):
    # (the timeline) the LOAD that used the block of a PREFETCH instruction
    record = self.sw_prefetch_record.get(prefetch_index)
    if record is not None:
      record.update({"outcome": outcome, "load": load_index})

  def _prefetch_stats(self, source):
    # the statistics of a prefetch: "sw" (a PREFETCH instruction) or the hardware prefetcher
    return self.sw_prefetch_stats if source == "sw" else self.prefetch_stats

  def prefetch(self, address, stride_bytes):
    # A LOAD accessed address: its stream goes on D blocks ahead (in the direction of its stride)
    if self.PREFETCH_DISTANCE <= 0 or stride_bytes == 0:
      return
    block = address // self.BLOCK_SIZE + (self.PREFETCH_DISTANCE if stride_bytes > 0 else -self.PREFETCH_DISTANCE)
    if block < 0 or self.search(block) >= 0 or self.block_requested(block) or \
            any(p["block"] == block for p in self.prefetch_queue):
      return
    self.prefetch_queue.append({
      "block": block,
      "address": block * self.BLOCK_SIZE,
      "operation": "read",
      "waiters": [],
      "prefetch": True,
    })

  def _admit_prefetches(self, cycle, writebacks):
    # after the demand misses: only with a free fill buffer and line, and no demand miss waiting
    queue, self.prefetch_queue = self.prefetch_queue, []
    for entry in queue:
      if self.search(entry["block"]) >= 0 or self.block_requested(entry["block"]):
        continue
      line = self._line_for_miss() if len(self.fill_buffer_slots) < self.FILL_BUFFER_COUNT and not self.pending_misses else None
      dirty_victim = line is not None and bool(self.VALID[line] and self.MODIFIED[line])
      if line is None or (dirty_victim and len(self.write_buffers) >= self.WRITE_BUFFER_COUNT):
        self.prefetch_dropped.add(entry["block"])
        self.prefetch_stats["dropped"] = len(self.prefetch_dropped)
        continue
      entry["requested_cycle"] = cycle
      self.prefetch_stats["issued"] += 1
      self.prefetch_dropped.discard(entry["block"])
      self.prefetch_stats["dropped"] = len(self.prefetch_dropped)
      self._admit(entry, line, cycle, writebacks)

  @staticmethod
  def _sw_prefetch_only(entry):
    # a miss of software prefetches only (no LOAD or STORE waits for its block)
    return entry.get("prefetch") == "sw" and all(w["access_type"] == 4 for w in entry["waiters"])

  def _sort_pending(self):
    # The order of admission of the misses: first the ones of the LOADs (and of the STOREs that
    # wait for their block, without a store buffer), by the age of their oldest instruction (not by
    # the order in which they were detected); then the ones of the stores of the store buffer (they
    # have retired: nothing waits for them), by age; then the software prefetches. (A real processor
    # keeps the LOADs that find no fill buffer in its load queue and issues them again: RVCAT
    # simplifies it with this queue.)
    def key(entry):
      loads = [w["instruction_index"] for w in entry["waiters"] if w["access_type"] in (0, 1, 2)]
      stores = [w["instruction_index"] for w in entry["waiters"] if w["access_type"] == 3]
      return (0, min(loads)) if loads else (1, min(stores)) if stores else (2, 0)
    self.pending_misses.sort(key=key)        # (stable: the prefetches in order of detection)

  def _cancel_prefetch_waiters(self, entry):
    for waiter in [w for w in entry["waiters"] if w["access_type"] == 4]:
      entry["waiters"].remove(waiter)
      index = waiter["instruction_index"]
      request = self.instruction_requests.get(index)
      if request is not None and request.get("orphan"):     # squashed: nobody consumes it
        self.instruction_requests.pop(index)
      elif request is not None:
        request["state"] = "cancelled"
      self.sw_prefetch_stats["cancelled"] += 1
      self.sw_prefetch_record[index] = {"outcome": "cancelled"}

  def _admit_pending_misses(self, cycle, writebacks):
    # The misses of the LOADs and STOREs have priority over the software prefetches: they are
    # admitted first, and a PREFETCH that cannot be admitted while a LOAD or a STORE waits to be
    # admitted is cancelled (it is done: it retires without requesting its block)
    self._sort_pending()
    self._admit_in_order(cycle, writebacks)
    if any(not self._sw_prefetch_only(e) for e in self.pending_misses):
      for entry in [e for e in self.pending_misses if self._sw_prefetch_only(e)]:
        self.pending_misses.remove(entry)
        self._cancel_prefetch_waiters(entry)

  def _admit_in_order(self, cycle, writebacks):
    while self.pending_misses and len(self.fill_buffer_slots) < self.FILL_BUFFER_COUNT:
      entry = self.pending_misses[0]
      line = self._line_for_miss()
      if line is None:
        break

      dirty_victim = bool(self.VALID[line] and self.MODIFIED[line])
      if dirty_victim and len(self.write_buffers) >= self.WRITE_BUFFER_COUNT:
        break

      self.pending_misses.pop(0)
      self._admit(entry, line, cycle, writebacks)

  def _admit(self, entry, line, cycle, writebacks):
      dirty_victim = bool(self.VALID[line] and self.MODIFIED[line])
      # (the critical path) a miss that waited to be admitted: what let it in, if a fill buffer was
      # freed in this cycle
      if cycle > entry["requested_cycle"]:
        freed = self.last_fill_release
        entry["admission"] = {"cycle": int(cycle), "requested": int(entry["requested_cycle"]),
                              "fill_freed": dict(freed) if freed and freed["cycle"] == cycle else None}
      entry["line"] = line
      entry["state"] = "waiting_writeback" if dirty_victim else "queued"
      self.mshrs[entry["block"]] = entry
      self.fill_buffer_slots[entry["block"]] = self._free_slot(
        self.fill_buffer_slots, self.FILL_BUFFER_COUNT
      )

      if dirty_victim:
        victim_address = int(self.TAGS[line]) * self.BLOCK_SIZE
        writeback = {
          "address": victim_address,
          "operation": "write",
          "duration": self.MEM_issue_time,
          "status": "queued",
          "complete_cycle": None,
          "mshr_block": entry["block"],
        }
        writeback["slot"] = self._free_slot(
          self.write_buffer_slots, self.WRITE_BUFFER_COUNT
        )
        self.write_buffer_slots[victim_address, entry["block"]] = writeback["slot"]
        self.write_buffers.append(writeback)
        self.mm_queue.append({
          "operation": "write",
          "address": victim_address,
          "duration": self.MEM_issue_time,
          "mshr_block": entry["block"],
          "instruction_indices": [],
          "writeback": writeback,
        })
        if entry["waiters"]:
          writebacks.append(entry["waiters"][0]["instruction_index"])

      self.TAGS[line] = entry["block"]
      self.VALID[line] = 1
      self.MODIFIED[line] = 0
      self.PREFETCHED[line] = False
      self.PREFETCHED_BY[line] = None
      self.LOADING[line] = True
      self.READY_CYCLE[line] = None
      self.updateLRU(line)
      if entry.get("prefetch") == "sw":
        # a software prefetch is done when its request gets a fill buffer: it does not wait for the block
        self.sw_prefetch_stats["issued"] += 1
        for waiter in [w for w in entry["waiters"] if w["access_type"] == 4]:
          entry["waiters"].remove(waiter)
          self.sw_prefetch_record[waiter["instruction_index"]] = {"outcome": "unused"}
          request = self.instruction_requests.get(waiter["instruction_index"])
          if request is not None and request.get("orphan"):     # squashed: nobody consumes it
            self.instruction_requests.pop(waiter["instruction_index"])
          elif request is not None:
            request["state"] = "returned"
      for waiter in entry["waiters"]:
        self.instruction_requests[waiter["instruction_index"]]["state"] = entry["state"]

      if not dirty_victim:
        self._enqueue_read(entry)

  def _fill_released(self, block, instruction_index):
    self.last_fill_release = {"cycle": self.last_advance_cycle, "block": int(block) * self.BLOCK_SIZE,
                              "instruction_index": instruction_index}

  @staticmethod
  def _free_slot(active_slots, count):
    used = set(active_slots.values())
    return next(slot for slot in range(count) if slot not in used)

  def advance(self, cycle):
    writebacks = []
    if cycle != self.last_advance_cycle:
      self.last_advance_cycle = cycle
      self.returned_instructions = []
      self.protected_lines_this_cycle = set()

    completed_writes = [
      writeback for writeback in self.write_buffers
      if writeback["status"] == "inflight"
      and writeback["complete_cycle"] <= cycle
    ]
    for writeback in completed_writes:
      self.write_buffers.remove(writeback)
      self.write_buffer_slots.pop(
        (writeback["address"], writeback["mshr_block"]), None
      )
      entry = self.mshrs.get(writeback["mshr_block"])
      if entry is not None:
        self._enqueue_read(entry)

    completed_fills = [
      entry for entry in self.mshrs.values()
      if entry["state"] == "reading" and entry["ready_cycle"] <= cycle
    ]
    for entry in completed_fills:
      line = entry["line"]
      self.protected_lines_this_cycle.add(line)
      self.LOADING[line] = False
      self.READY_CYCLE[line] = entry["ready_cycle"]
      if any(waiter["access_type"] == 1 for waiter in entry["waiters"]):
        self.MODIFIED[line] = 1
      waiting = [waiter for waiter in entry["waiters"] if waiter["access_type"] in (0, 1)]
      for waiter in entry["waiters"]:
        if waiter["access_type"] not in (0, 1):     # a request for ownership: done
          request = self.instruction_requests.get(waiter["instruction_index"])
          if request is not None and request.get("block") == entry["block"]:
            self.instruction_requests.pop(waiter["instruction_index"])
      for waiter in waiting:
        instruction_index = waiter["instruction_index"]
        self.instruction_requests[instruction_index]["state"] = "return_queue"
        self.return_queue.append({
          "instruction_index": instruction_index,
          "block": entry["block"],
          "access_type": waiter["access_type"],
        })
      if waiting:
        self.return_waiters[entry["block"]] = {
          "instruction_indices": {waiter["instruction_index"] for waiter in waiting},
        }
      else:                                         # nobody waits: the fill buffer is free
        self.fill_buffer_slots.pop(entry["block"])
        self._fill_released(entry["block"], None)
        if entry.get("prefetch"):                   # a prefetch: its block waits to be used
          self.PREFETCHED[line] = entry["prefetch"]   # True (hardware) or "sw"
          self.PREFETCHED_BY[line] = entry.get("prefetch_index")
      self.mshrs.pop(entry["block"])

    if cycle != self.last_return_cycle:
      self.last_return_cycle = cycle
      self.return_queue.sort(key=lambda waiter: waiter["instruction_index"])
      for waiter in self.return_queue[:self.RETURN_THROUGHPUT]:
        instruction_index = waiter["instruction_index"]
        self.instruction_requests[instruction_index]["state"] = "returned"
        self.returned_instructions.append(instruction_index)
      del self.return_queue[:self.RETURN_THROUGHPUT]
      orphans = [idx for idx in self.returned_instructions
                 if self.instruction_requests.get(idx, {}).get("orphan")]
      for idx in orphans:
        self.consume_completion(idx)

    self._admit_pending_misses(cycle, writebacks)
    self._admit_prefetches(cycle, writebacks)

    if self.mm_queue and cycle >= self.next_mm_issue_cycle:
      request = self.mm_queue.pop(0)
      request["cycle"] = cycle
      self.next_mm_issue_cycle = cycle + max(1, self.MEM_issue_time)
      if request["operation"] == "write":
        writeback = request["writeback"]
        writeback["status"] = "inflight"
        writeback["cycle"] = cycle
        writeback["complete_cycle"] = cycle + max(1, self.MEM_latency)
      else:
        entry = self.mshrs[request["mshr_block"]]
        entry["state"] = "reading"
        entry["ready_cycle"] = cycle + max(1, self.MEM_latency)
        self.READY_CYCLE[entry["line"]] = entry["ready_cycle"]
        for waiter in entry["waiters"]:
          self.instruction_requests[waiter["instruction_index"]]["state"] = "reading"

      if self.record_requests:
        instruction_indices = request["instruction_indices"]
        if request["operation"] != "write":
          entry = self.mshrs[request["mshr_block"]]
          instruction_indices = [
            waiter["instruction_index"] for waiter in entry["waiters"]
          ]
        request_record = {
          "cycle": int(cycle),
          "address": int(request["address"]),
          "operation": request["operation"],
          "instruction_index": instruction_indices[0] if instruction_indices else None,
          "instruction_indices": instruction_indices,
          "duration": int(request["duration"]),
        }
        if request.get("prefetch"):                 # (only the requests of a prefetch are marked)
          request_record["prefetch"] = True
          if request.get("prefetch_index") is not None:   # a PREFETCH instruction
            request_record["prefetch_index"] = request["prefetch_index"]
        if request["operation"] != "write" and entry.get("admission"):
          request_record["admission"] = entry["admission"]
        self.MEM_requests.append(request_record)
        if request["operation"] != "write":
          entry["request_record"] = request_record

    for entry in self.mshrs.values():
      for waiter in entry["waiters"]:
        request = self.instruction_requests.get(waiter["instruction_index"])
        if request is not None:
          request["state"] = entry["state"]

    return writebacks

  def sw_prefetch_timeline(self):
    # (the timeline) the PREFETCH instructions: [{ index, outcome, load (the LOAD that used the block) }]
    return [{"index": int(index), **{k: (int(v) if k == "load" else v) for k, v in record.items()}}
            for index, record in sorted(self.sw_prefetch_record.items())]

  def block_requested(self, block):
    # the block is being fetched (or waits for a fill buffer)
    return block in self.mshrs or any(miss["block"] == block for miss in self.pending_misses)

  def write_store(self, address):
    # A store of the store buffer writes its block: True when the block is in the cache (it becomes
    # dirty and the most recently used); False when it is not there yet
    line = self.search(address // self.BLOCK_SIZE)
    if line < 0 or self.LOADING[line]:
      return False
    self.MODIFIED[line] = 1
    self.updateLRU(line)
    return True

  def get_state(self, current_cycle):
    return [
      {
        "line": line,
        "valid": bool(self.VALID[line]),
        "address": int(self.TAGS[line]) * self.BLOCK_SIZE if self.VALID[line] else None,
        "dirty": bool(self.MODIFIED[line]) if self.VALID[line] else False,
        "lru": int(self.LRU[line]),
        "ready_cycle": self.READY_CYCLE[line] if self.VALID[line] else None,
        "loading": bool(self.VALID[line] and self.LOADING[line]),
        "prefetched": bool(self.VALID[line] and (self.PREFETCHED[line] or self._loading_prefetch(line))),
      }
      for line in range(self.CACHE_SIZE)
    ]

  def _loading_prefetch(self, line):
    # the line receives the block of a prefetch that no LOAD waits for yet
    return any(e["line"] == line and e.get("prefetch") and not e["waiters"] for e in self.mshrs.values())

  def get_buffer_state(self):
    fills = [{"slot": slot, "valid": False} for slot in range(self.FILL_BUFFER_COUNT)]
    for block, slot in self.fill_buffer_slots.items():
      entry = self.mshrs.get(block)
      return_fill = self.return_waiters.get(block)
      if entry is not None:
        state = entry["state"]
        address = int(entry["address"])
        ready_cycle = entry.get("ready_cycle")
        instruction_indices = [
          waiter["instruction_index"] for waiter in entry["waiters"]
        ]
      else:
        state = "returning"
        address = block * self.BLOCK_SIZE
        ready_cycle = None
        instruction_indices = sorted(return_fill["instruction_indices"])
      fills[slot] = {
        "slot": slot,
        "valid": True,
        "address": address,
        "state": state,
        "ready_cycle": ready_cycle,
        "instruction_indices": instruction_indices,
        "prefetch": bool(entry is not None and entry.get("prefetch") and not entry["waiters"]),
      }

    writes = [{"slot": slot, "valid": False} for slot in range(self.WRITE_BUFFER_COUNT)]
    for writeback in self.write_buffers:
      writes[writeback["slot"]] = {
        "slot": writeback["slot"],
        "valid": True,
        "address": int(writeback["address"]),
        "state": writeback["status"],
        "ready_cycle": writeback["complete_cycle"],
      }
    return {"fill": fills, "write": writes}
