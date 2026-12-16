# Functional execution of an executable program: a program with initial data ("data"), whose
# instructions are run with real values (docs/functional-execution.md of rvcat-web-ui).
#
# The interpreter runs the loop in program order and gives the dynamic trace of the correct path:
# for each executed instruction, its static index, its iteration, its byte address (memory
# instructions) and its outcome (branches). The timing model (scheduler) follows that trace instead
# of the strides and probabilities of a non-executable program; the Cache panel uses its accesses.
#
# Scalar instructions, 1D and 2D arrays (2D stored by rows), indexes in elements. No vector
# instructions yet. Two ways to write the control flow, which cannot be mixed in a program:
#   - a list of instructions with labels: "go to L" (always) and "if c go to L" (c: a variable). It
#     starts at the first instruction and ends after the last one, or with a branch to "end". A loop
#     is a backward branch: each one counts S operations (its "stride") every time it is executed;
#     by default, 1 in the innermost loops and 0 in the other ones;
#   - one loop: the body, forward branches "if c skip k" and the final "if c go back".
# An outer repetition (Rep) and the code after a loop are instructions of the list.
#
# Program JSON:
#   "instruction_list": [{"label": "L1" (optional), "text": ...}, ...]
#   "declarations": [{"name", "type": INT|FLOAT, "size", "signed": true}]   (types of the variables)
#   "data": {
#     "seed": 1,
#     "arrays":    {"A": {"length": "N", "dims": [rows, cols], "init": {...}}},
#     "registers": {"key": 37, "X": "N"}
#   }
#   init: {"kind": "constant", "value"} | {"kind": "list", "values"} | {"kind": "range", "start", "step"}
#         | {"kind": "random", "min", "max"} | {"kind": "sorted", "min", "max"} | {"kind": "permutation"}
#         | {"kind": "indexes", "max"}      (random indexes in 0 ... max-1; max: default the length)
# A length, a dimension or a register value can be an expression of N (the field N), e.g. "N+1".

import ast
import math
import random
import re
import struct
import zlib
from fractions import Fraction

MAX_STEPS   = 200000        # dynamic instructions (the same limit as the repetitions of the loop)
END         = "end"         # reserved label: after the last instruction
GO_TO       = re.compile(r"^(?:if\s+(.+?)\s+)?go\s+to\s+(\S+)$")
OLD_BRANCH  = re.compile(r"^if\s+.+\s+(?:go\s+back|skip\s+\d+)$")
NAME        = re.compile(r"^[A-Za-z_]\w*$")
MAX_ELEMENTS = 1 << 20      # elements of all the arrays
ALIGN       = 64            # the base address of each array is a multiple of this
SIZES       = {"byte": 1, "half": 2, "word": 4, "long": 8, "single": 4, "double": 8}
INT_FUNCS   = {"byte": 1, "half": 2, "word": 4, "long": 8}
FLOAT_FUNCS = {"single": 4, "double": 8}


class ExecError(ValueError):
    pass


def is_executable(program_json) -> bool:
    return isinstance(program_json, dict) and isinstance(program_json.get("data"), dict)


def has_labels(instruction_list) -> bool:
    # the control flow is written with labels
    return any(d.get("label") or GO_TO.match((d.get("text") or "").strip()) for d in instruction_list)


# ---------------------------------------------------------------------------------------------
# Types and values
# ---------------------------------------------------------------------------------------------
class VType:
    __slots__ = ("kind", "size", "signed")

    def __init__(self, kind, size, signed=True):
        self.kind, self.size, self.signed = kind, size, signed

    def __repr__(self):
        if self.kind == "FLOAT":
            return "double" if self.size == 8 else "single"
        return ("" if self.signed else "unsigned ") + {1: "byte", 2: "half", 4: "word", 8: "long"}[self.size]


def vtype(type_, size, signed=True):
    kind = "FLOAT" if str(type_).upper() in ("FLOAT", "VFLOAT") else "INT"
    n = SIZES.get(str(size or "").lower())
    if kind == "FLOAT":
        n = 8 if n == 8 else 4
    else:
        n = n if n in (1, 2, 4, 8) else 4
    return VType(kind, n, signed is not False)


def to_single(x: float) -> float:
    if math.isnan(x) or math.isinf(x):
        return x
    try:
        return struct.unpack("f", struct.pack("f", x))[0]
    except OverflowError:
        return math.copysign(math.inf, x)


def fit(value, t: VType, what: str):
    # the value written into a register or an element of type t
    if t.kind == "FLOAT":
        if not isinstance(value, float):
            raise ExecError(f"{what}: an INT value written into a FLOAT ({t!r}): use a conversion, e.g. single(x)")
        return to_single(value) if t.size == 4 else value
    if isinstance(value, float):
        raise ExecError(f"{what}: a FLOAT value written into an INT ({t!r}): use a conversion, e.g. word(x)")
    bits = 8 * t.size
    value &= (1 << bits) - 1                 # it wraps around (two's complement)
    if t.signed and value >= 1 << (bits - 1):
        value -= 1 << bits
    return value


# ---------------------------------------------------------------------------------------------
# Expressions: the text of an instruction, compiled to a function of the registers
# ---------------------------------------------------------------------------------------------
_TERNARY = re.compile(r"^(.+?)\?(.+):(.+)$")
_COMPARISON = re.compile(r"(==|!=|<=|>=|(?<![<>])[<>](?![<>]))")


def _python_source(text):
    text = text.strip()
    m = _TERNARY.match(text)
    if m:
        return f"({m.group(2)}) if ({m.group(1)}) else ({m.group(3)})"
    return text


def _c_div(a, b):
    if b == 0:
        raise ZeroDivisionError
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def _c_mod(a, b):
    return a - _c_div(a, b) * b


def _float_div(a, b):
    if b == 0.0:
        if a == 0.0 or math.isnan(a):
            return math.nan
        return math.copysign(math.inf, a) * math.copysign(1.0, b)
    return a / b


def _check_kinds(a, b, op, where):
    if isinstance(a, float) != isinstance(b, float):
        raise ExecError(f"{where}: the operation '{op}' mixes INT and FLOAT values: use a conversion")


class Compiler:
    # Compiles an expression (Python syntax after _python_source) into a function regs -> value
    def __init__(self, machine, where):
        self.m, self.where = machine, where

    def compile(self, text):
        try:
            tree = ast.parse(_python_source(text), mode="eval")
        except SyntaxError:
            raise ExecError(f"{self.where}: the expression '{text}' is not understood")
        return self.node(tree.body)

    def node(self, n):
        m, where = self.m, self.where
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            v = n.value
            f = lambda regs: v
            f.literal = v
            return f
        if isinstance(n, ast.Name):
            name = n.id
            if name in m.arrays:
                base = m.arrays[name].base
                return lambda regs: base      # the address of an array
            m.used_registers.add(name)
            return lambda regs: regs.get(name, 0)
        if isinstance(n, ast.UnaryOp):
            a = self.node(n.operand)
            if isinstance(n.op, ast.USub):
                if hasattr(a, "literal"):
                    v = -a.literal
                    f = lambda regs: v
                    f.literal = v
                    return f
                return lambda regs: -a(regs)
            if isinstance(n.op, ast.Invert):
                return lambda regs: ~a(regs)
            if isinstance(n.op, ast.Not):
                return lambda regs: int(not a(regs))
        if isinstance(n, ast.BinOp):
            return self.binop(n)
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            a, b = self.node(n.left), self.node(n.comparators[0])
            a, b = self.promote(a, b)
            op = n.ops[0]
            cmp = {ast.Eq: lambda x, y: x == y, ast.NotEq: lambda x, y: x != y, ast.Lt: lambda x, y: x < y,
                   ast.LtE: lambda x, y: x <= y, ast.Gt: lambda x, y: x > y, ast.GtE: lambda x, y: x >= y}.get(type(op))
            if cmp:
                def f(regs):
                    x, y = a(regs), b(regs)
                    _check_kinds(x, y, "comparison", where)
                    return int(cmp(x, y))
                return f
        if isinstance(n, ast.IfExp):
            c, a, b = self.node(n.test), self.node(n.body), self.node(n.orelse)
            return lambda regs: a(regs) if c(regs) else b(regs)
        if isinstance(n, ast.BoolOp):
            parts = [self.node(v) for v in n.values]
            if isinstance(n.op, ast.And):
                return lambda regs: int(all(p(regs) for p in parts))
            return lambda regs: int(any(p(regs) for p in parts))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and len(n.args) == 1 and not n.keywords:
            return self.call(n.func.id, self.node(n.args[0]))
        raise ExecError(f"{where}: this expression cannot be executed")

    def promote(self, a, b):
        # a number written in the text takes the kind of the other operand (x * 2 with x a float)
        if hasattr(a, "literal") and not hasattr(b, "literal"):
            v = a.literal
            a = lambda regs, b=b: float(v) if isinstance(b(regs), float) else v
        elif hasattr(b, "literal") and not hasattr(a, "literal"):
            v = b.literal
            b = lambda regs, a=a: float(v) if isinstance(a(regs), float) else v
        return a, b

    def binop(self, n):
        # a*b + c: computed exactly and rounded once (FMA)
        if isinstance(n.op, ast.Add) and any(isinstance(x, ast.BinOp) and isinstance(x.op, ast.Mult) for x in (n.left, n.right)):
            prod, other = (n.left, n.right) if isinstance(n.left, ast.BinOp) and isinstance(n.left.op, ast.Mult) else (n.right, n.left)
            p1, p2, c = self.node(prod.left), self.node(prod.right), self.node(other)
            mul = self.binop_fn(ast.Mult(), p1, p2, "*")
            def fma(regs):
                x, y, z = p1(regs), p2(regs), c(regs)
                if isinstance(x, float) and isinstance(y, float) and isinstance(z, float):
                    if all(math.isfinite(v) for v in (x, y, z)):
                        return float(Fraction(x) * Fraction(y) + Fraction(z))
                    return x * y + z
                return self.binop_fn(ast.Add(), lambda r: mul(r), lambda r: z, "+")(regs)
            return fma
        a, b = self.promote(self.node(n.left), self.node(n.right))
        sym = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%", ast.LShift: "<<",
               ast.RShift: ">>", ast.BitAnd: "&", ast.BitOr: "|", ast.BitXor: "^", ast.FloorDiv: "/"}.get(type(n.op))
        if sym is None:
            raise ExecError(f"{self.where}: this operation cannot be executed")
        return self.binop_fn(n.op, a, b, sym)

    def binop_fn(self, op, a, b, sym):
        where = self.where
        def f(regs):
            x, y = a(regs), b(regs)
            _check_kinds(x, y, sym, where)
            if isinstance(x, float):
                if sym == "+": return x + y
                if sym == "-": return x - y
                if sym == "*": return x * y
                if sym == "/": return _float_div(x, y)
                raise ExecError(f"{where}: the operation '{sym}' needs INT values")
            if sym == "+": return x + y
            if sym == "-": return x - y
            if sym == "*": return x * y
            if sym == "/":
                if y == 0: raise ExecError(f"{where}: integer division by zero")
                return _c_div(x, y)
            if sym == "%":
                if y == 0: raise ExecError(f"{where}: integer division by zero")
                return _c_mod(x, y)
            if sym == "<<": return x << (y % 64)
            if sym == ">>": return x >> (y % 64)
            if sym == "&": return x & y
            if sym == "|": return x | y
            return x ^ y
        return f

    def call(self, name, a):
        where = self.where
        if name in FLOAT_FUNCS:
            single = FLOAT_FUNCS[name] == 4
            def f(regs):
                v = float(a(regs))
                return to_single(v) if single else v
            return f
        if name in INT_FUNCS:
            def f(regs):
                v = a(regs)
                if isinstance(v, float):
                    if not math.isfinite(v):
                        raise ExecError(f"{where}: the conversion of {v} to an integer is not possible")
                    v = int(v)                # truncation toward zero, as in C
                return v
            return f
        if name == "sqrt":
            def f(regs):
                v = a(regs)
                if not isinstance(v, float):
                    raise ExecError(f"{where}: sqrt needs a FLOAT value")
                return math.sqrt(v) if v >= 0 else math.nan
            return f
        raise ExecError(f"{where}: the function '{name}' is not known")


# ---------------------------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------------------------
class Array:
    __slots__ = ("name", "type", "dims", "values", "base")

    def __init__(self, name, t, dims, values, base):
        self.name, self.type, self.dims, self.values, self.base = name, t, dims, values, base

    def element(self, idx, where):
        if not isinstance(idx, int):
            raise ExecError(f"{where}: the index of {self.name} is not an integer")
        if not 0 <= idx < len(self.values):
            raise ExecError(f"{where}: {self.name}[{idx}] is out of the array (it has {len(self.values)} elements)")
        return idx


_INDEX = re.compile(r"^([A-Za-z_]\w*)((?:\[[^\[\]]+\])+)$")


def _split_index(text):
    # "A[i][j]" -> ("A", ["i", "j"]); None if it is not an access
    m = _INDEX.match(text.replace(" ", ""))
    if not m:
        return None
    return m.group(1), re.findall(r"\[([^\[\]]+)\]", m.group(2))


# ---------------------------------------------------------------------------------------------
# The machine
# ---------------------------------------------------------------------------------------------
class Machine:

    def __init__(self, program_json, N):
        self.N = int(N)
        self.instrs = list(program_json.get("instruction_list", []))
        if program_json.get("epilogue"):
            raise ExecError("An executable program has no block after the loop: write those instructions after it, with labels.")
        if int(program_json.get("rep", 1) or 1) > 1:
            raise ExecError("An executable program has no repetitions (Rep > 1): write the outer loop, with labels.")
        if not self.instrs:
            raise ExecError("The program has no instructions.")
        data = program_json.get("data") or {}
        self.seed = int(data.get("seed", 1) or 0)
        self.decl = {}
        for d in program_json.get("declarations") or []:
            if isinstance(d, dict) and d.get("name"):
                self.decl[d["name"]] = d
        self.used_registers = set()
        self.arrays = {}
        self._make_arrays(data.get("arrays") or {})
        self.types = self._register_types()
        self.regs = {}
        self._init_registers(data.get("registers") or {})
        self._read_labels()
        self.code, self.reads = [], []       # reads: the registers that each instruction reads, in order
        every = set()
        for i, d in enumerate(self.instrs):
            self.used_registers = set()
            self.code.append(self._compile(i, d))
            names = re.findall(r"[A-Za-z_]\w*", _sources_of(d.get("text") or ""))
            self.reads.append([v for v in dict.fromkeys(names) if v in self.used_registers])
            every |= self.used_registers
        self.used_registers = every
        for name in self.used_registers | set(self.types):     # registers start at 0 (of their type)
            if name not in self.regs:
                t = self.types.get(name)
                self.regs[name] = 0.0 if t is not None and t.kind == "FLOAT" else 0
        self.regs0   = dict(self.regs)                                     # the state before the execution
        self.memory0 = {a.name: list(a.values) for a in self.arrays.values()}
        if self.old_style and self.code[-1][0] != "loop":
            raise ExecError("The last instruction must be the branch of the loop: 'if c go back'.")
        for name in self.labels:
            if name in self.used_registers or name in self.types or name in self.arrays:
                raise ExecError(f"The label {name} has the name of a variable or an array")
        self._find_loops()

    # ---- control flow ----
    def _read_labels(self):
        self.labels = {}                    # name -> index of its instruction
        for i, d in enumerate(self.instrs):
            name = (d.get("label") or "").strip()
            if not name:
                continue
            if not NAME.match(name):
                raise ExecError(f"Instruction {i}: '{name}' is not a valid label (letters, digits and _)")
            if name == END:
                raise ExecError(f"Instruction {i}: the label '{END}' is reserved: it is after the last instruction")
            if name in self.labels:
                raise ExecError(f"Instruction {i}: the label {name} is repeated (instruction {self.labels[name]})")
            self.labels[name] = i
        texts = [(d.get("text") or "").strip() for d in self.instrs]
        self.old_style = any(OLD_BRANCH.match(t) for t in texts)
        if self.old_style and has_labels(self.instrs):
            i = next(i for i, t in enumerate(texts) if OLD_BRANCH.match(t))
            raise ExecError(f"Instruction {i} ({texts[i]}): in a program with labels, use 'if c go to L'")

    def _find_loops(self):
        # loops: [(first, last)], the outer ones first: one for each target of backward branches.
        # inside[s]: the loops of instruction s, from the outermost to the innermost.
        # counted: backward branch -> operations each time it is executed.
        n = len(self.code)
        self.backward, ends = {}, {}
        for s, op in enumerate(self.code):
            target = 0 if op[0] == "loop" else op[2] if op[0] == "branch" else None
            if target is not None and target <= s:
                self.backward[s] = target
                ends[target] = max(s, ends.get(target, s))
        self.loops = sorted(ends.items(), key=lambda x: (x[0], -x[1]))
        self.inside = [[l for l, (a, b) in enumerate(self.loops) if a <= s <= b] for s in range(n)]
        self.unconditional = {s for s, op in enumerate(self.code) if op[0] == "branch" and op[1] is None}
        self.counted = {}
        for s, target in self.backward.items():
            a, b = target, ends[target]
            innermost = not any(a <= x and y <= b and (x, y) != (a, b) for x, y in self.loops)
            stride = self.instrs[s].get("stride")
            try:
                self.counted[s] = int(innermost) if stride in (None, "") else int(stride)
            except (TypeError, ValueError):
                raise ExecError(f"{self.code[s][-1]}: S is not an integer ({stride})")
        seen, todo = set(), [0]
        while todo:
            s = todo.pop()
            if s >= n or s in seen:
                continue
            seen.add(s)
            op = self.code[s]
            if op[0] == "branch":
                todo.append(op[2])
                if op[1] is None:
                    continue
            elif op[0] == "skip":
                todo.append(s + 1 + op[2])
            todo.append(s + 1)
        self.unreachable = [s for s in range(n) if s not in seen]       # (a warning of the web)

    def loop_name(self, l):
        first = self.loops[l][0]
        return next((name for name, i in self.labels.items() if i == first), f"of instruction {first}")

    def paths(self, n=None):
        # for each of the first n executed instructions, the iteration of each loop around it, from the
        # outermost to the innermost (from 0): [2, 5] is the iteration 5 of the inner loop, in the 2 of the outer
        count, before = [0] * len(self.loops), -1
        for s, *_ in self.trace[:n]:
            again = self.backward.get(before) if s <= before else None
            for l in self.inside[s]:
                first, last = self.loops[l]
                if not first <= before <= last:
                    count[l] = 0
                elif again == first:
                    count[l] += 1
            yield [count[l] for l in self.inside[s]]
            before = s

    # ---- the innermost loops, for the static analysis ----
    def innermost_loops(self):
        # Those that do some whole iteration: {"label", "first", "last", "iterations", "instructions"
        # (executed in the loop), "paths": {(executed instructions of a whole iteration): times}}.
        # An iteration is whole when it goes back to the first instruction, or leaves after the last one.
        out = []
        for l, (a, b) in enumerate(self.loops):
            if any(m != l and a <= x and y <= b for m, (x, y) in enumerate(self.loops)):
                continue
            paths, path, before, iterations, inside = {}, None, -1, 0, 0

            def whole():
                paths[tuple(path)] = paths.get(tuple(path), 0) + 1

            for s, *_ in self.trace:
                if s == a:
                    if path is not None and self.backward.get(before) == a:
                        whole()
                    path = [s]
                    iterations += 1
                elif a <= s <= b:
                    if path is not None:
                        path.append(s)
                else:
                    if path is not None and before == b:
                        whole()
                    path = None
                inside += a <= s <= b
                before = s
            if path is not None and before == b:
                whole()
            if paths:
                out.append({"label": self.loop_name(l), "first": a, "last": b, "iterations": iterations,
                            "instructions": inside, "paths": paths})
        return out

    def loop_branches(self, first, last):
        # the conditional branches between two instructions: times executed, taken and mispredicted by
        # the 2-bit counter of the simulator (at first, backward branches taken and forward ones not)
        counters = {s: 3 if s in self.backward else 1 for s in self.branches}
        missed = dict.fromkeys(self.branches, 0)
        for s, _, _, taken in self.trace:
            if taken is None or s not in counters:
                continue
            missed[s] += (counters[s] >= 2) != taken
            counters[s] = min(3, counters[s] + 1) if taken else max(0, counters[s] - 1)
        return [{"index": s, "executed": e, "taken": t, "missed": missed[s]}
                for s, (e, t) in sorted(self.branches.items()) if first <= s <= last]

    # ---- data ----
    def _number(self, v, what):
        if isinstance(v, bool):
            raise ExecError(f"{what}: a number is expected")
        if isinstance(v, (int, float)):
            return v
        if isinstance(v, str):
            try:
                tree = ast.parse(v.strip(), mode="eval")
            except SyntaxError:
                raise ExecError(f"{what}: '{v}' is not a number or an expression of N")
            env = {"N": self.N}
            def ev(n):
                if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
                    return n.value
                if isinstance(n, ast.Name) and n.id in env:
                    return env[n.id]
                if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
                    return -ev(n.operand)
                if isinstance(n, ast.BinOp):
                    a, b = ev(n.left), ev(n.right)
                    if isinstance(n.op, ast.Add): return a + b
                    if isinstance(n.op, ast.Sub): return a - b
                    if isinstance(n.op, ast.Mult): return a * b
                    if isinstance(n.op, (ast.Div, ast.FloorDiv)): return a // b if isinstance(a, int) and isinstance(b, int) else a / b
                    if isinstance(n.op, ast.LShift): return a << b
                    if isinstance(n.op, ast.RShift): return a >> b
                    if isinstance(n.op, ast.Pow): return a ** b
                raise ExecError(f"{what}: '{v}' is not a number or an expression of N")
            return ev(tree.body)
        raise ExecError(f"{what}: a number is expected")

    def _type_of_array(self, name, spec):
        d = self.decl.get(name, {})
        type_ = spec.get("type", d.get("type"))
        size = spec.get("size", d.get("size"))
        signed = spec.get("signed", d.get("signed", True))
        if type_ is None:
            for ins in self.instrs:     # from the loads and stores that use it
                if ins.get("source2") == name and ins.get("type") in ("MEM", "VMEM"):
                    size = size or ins.get("size")
            type_ = "INT"
            for ins in self.instrs:
                if ins.get("type") == "MEM" and ins.get("source2") == name and ins.get("oper") == "LOAD":
                    dest = self.decl.get(ins.get("destin"), {})
                    if dest.get("type"):
                        type_ = dest["type"]
                        size = dest.get("size", size)
        if str(type_).upper() == "FLOAT" and size in ("word", None):
            size = "single"
        if str(type_).upper() == "FLOAT" and size == "long":
            size = "double"
        return vtype(type_, size, signed)

    def _make_arrays(self, specs):
        order = []
        for ins in self.instrs:          # program order: the arrays of the loads, stores and prefetches
            acc = _split_index(_target_of(ins.get("text", "")) or "")
            if acc and acc[0] in specs and acc[0] not in order:
                order.append(acc[0])
        order += [a for a in specs if a not in order]
        addr, total = 0, 0
        for name in order:
            spec = specs[name] or {}
            what = f"Data of {name}"
            t = self._type_of_array(name, spec)
            if spec.get("dims") is not None:
                dims = [int(self._number(x, what)) for x in spec["dims"]]
                if len(dims) != 2:
                    raise ExecError(f"{what}: dims must be [rows, columns]")
            else:
                dims = [int(self._number(spec.get("length", "N"), what))]
            length = 1
            for x in dims:
                if x < 1:
                    raise ExecError(f"{what}: its size must be at least 1")
                length *= x
            total += length
            if total > MAX_ELEMENTS:
                raise ExecError(f"The arrays have more than {MAX_ELEMENTS:,} elements: reduce N or their sizes.")
            values = self._generate(name, t, length, spec.get("init") or {"kind": "constant", "value": 0}, what)
            addr = (addr + ALIGN - 1) // ALIGN * ALIGN
            self.arrays[name] = Array(name, t, dims, values, addr)
            addr += length * t.size

    def _generate(self, name, t, n, init, what):
        kind = init.get("kind", "constant")
        rng = random.Random(self.seed * 1000003 + zlib.crc32(name.encode()))
        isf = t.kind == "FLOAT"
        def num(key, default):
            v = self._number(init.get(key, default), f"{what} ({key})")
            return float(v) if isf else int(v)
        if kind == "constant":
            vals = [num("value", 0)] * n
        elif kind == "list":
            src = init.get("values") or []
            if len(src) > n:
                raise ExecError(f"{what}: the list has more values ({len(src)}) than elements ({n})")
            vals = [float(v) if isf else int(v) for v in src] + [0.0 if isf else 0] * (n - len(src))
        elif kind == "range":
            start, step = num("start", 0), num("step", 1)
            vals = [start + k * step for k in range(n)]
        elif kind in ("random", "sorted"):
            lo, hi = num("min", 0), num("max", 1 if isf else 100)
            vals = [rng.uniform(lo, hi) if isf else rng.randint(lo, hi) for _ in range(n)]
            if kind == "sorted":
                vals.sort()
        elif kind == "permutation":
            # a single cycle: following A[i] from any element visits all the elements (a linked list)
            order = list(range(n))
            rng.shuffle(order)
            vals = [0] * n
            for k in range(n):
                vals[order[k]] = order[(k + 1) % n]
            if isf:
                raise ExecError(f"{what}: a permutation needs an INT array")
        elif kind == "indexes":
            hi = int(self._number(init.get("max", n), f"{what} (max)"))
            if isf:
                raise ExecError(f"{what}: indexes need an INT array")
            vals = [rng.randrange(max(1, hi)) for _ in range(n)]
        else:
            raise ExecError(f"{what}: unknown kind of data '{kind}'")
        return [fit(v, t, what) for v in vals]

    def _register_types(self):
        types = {}
        for name, d in self.decl.items():
            if name not in self.arrays and d.get("type"):
                size = d.get("size")
                if str(d["type"]).upper() == "FLOAT":
                    size = "double" if size in ("double", "long") else "single"
                types[name] = vtype(d["type"], size, d.get("signed", True))
        for ins in self.instrs:          # the other ones, from the instructions that write them
            dest = ins.get("destin")
            if dest and dest not in types:
                if ins.get("type") == "MEM":
                    acc = _split_index(ins.get("text", "").split("=", 1)[-1].strip())
                    if acc and acc[0] in self.arrays:
                        types[dest] = self.arrays[acc[0]].type
                        continue
                size = ins.get("size")
                rhs = _split_assign(ins.get("text", ""))[1]
                if ins.get("oper") == "CMP" or _COMPARISON.search(rhs):
                    types[dest] = vtype("INT", "word")       # a condition: 1 or 0
                    continue
                if ins.get("type") == "FLOAT":
                    size = "double" if size in ("double", "long") else "single"
                    types[dest] = vtype("FLOAT", size)
                elif ins.get("type") == "INT":
                    types[dest] = vtype("INT", size)
        return types

    def _init_registers(self, specs):
        for name, v in specs.items():
            t = self.types.get(name)
            if t is None:
                t = vtype("FLOAT" if isinstance(v, float) else "INT", "word")
                self.types[name] = t
            val = self._number(v, f"Register {name}")
            if t.kind == "FLOAT":
                val = float(val)
            elif isinstance(val, float):
                val = int(val)
            self.regs[name] = fit(val, t, f"Register {name}")
        if "N" not in self.regs:
            self.regs["N"] = self.N
            self.types.setdefault("N", vtype("INT", "word"))

    # ---- instructions ----
    def _compile(self, i, d):
        text = (d.get("text") or "").strip()
        where = f"Instruction {i} ({text})"
        if "[" in text and re.search(r"\[\s*\d+\s*:\s*\d+\s*\]", text):
            raise ExecError(f"{where}: vector instructions cannot be executed yet (a later phase)")
        c = Compiler(self, where)
        m = re.match(r"^if\s+(.+?)\s+go\s+back$", text)
        if m:
            return ("loop", c.compile(m.group(1)), where)
        m = GO_TO.match(text)
        if m:
            cond, label = m.groups()
            if label != END and label not in self.labels:
                raise ExecError(f"{where}: there is no label {label}")
            if cond is not None and not NAME.match(cond):
                raise ExecError(f"{where}: the condition must be a variable: 'c = {cond}', and then 'if c go to {label}'")
            return ("branch", c.compile(cond) if cond else None, self.labels.get(label, len(self.instrs)), where)
        m = re.match(r"^if\s+(.+?)\s+skip\s+(\d+)$", text)
        if m:
            k = int(m.group(2))
            if i + 1 + k > len(self.instrs) - 1:
                raise ExecError(f"{where}: it cannot skip the branch of the loop")
            return ("skip", c.compile(m.group(1)), k, where)
        m = re.match(r"^prefetch\s+(.+)$", text)
        if m:
            acc = _split_index(m.group(1))
            if not acc or acc[0] not in self.arrays:
                raise ExecError(f"{where}: prefetch of an array without data")
            return ("prefetch", self.arrays[acc[0]], [c.compile(x) for x in acc[1]], where)
        if "=" not in text or re.match(r"^[^=]*[<>!]=", text.split("=", 1)[0] + "="):
            raise ExecError(f"{where}: this instruction cannot be executed (no assignment)")
        left, right = [s.strip() for s in _split_assign(text)]
        acc = _split_index(left)
        if acc:                                          # a store
            if acc[0] not in self.arrays:
                raise ExecError(f"{where}: the array {acc[0]} has no data")
            return ("store", self.arrays[acc[0]], [c.compile(x) for x in acc[1]], c.compile(right), where)
        if not re.match(r"^[A-Za-z_]\w*$", left):
            raise ExecError(f"{where}: the destination '{left}' is not understood")
        if left not in self.types:
            self.types[left] = vtype(d.get("type", "INT"), d.get("size"))
        acc = _split_index(right)
        if acc and acc[0] in self.arrays:                # a load
            return ("load", left, self.arrays[acc[0]], [c.compile(x) for x in acc[1]], where)
        if acc:
            raise ExecError(f"{where}: the array {acc[0]} has no data")
        return ("op", left, c.compile(right), where)

    def address(self, arr, idx_fns, where, check=True):
        idx = [f(self.regs) for f in idx_fns]
        if len(idx) != len(arr.dims):
            raise ExecError(f"{where}: {arr.name} has {len(arr.dims)} dimension(s)")
        if len(idx) == 2:
            i, j = idx
            if not isinstance(i, int) or not isinstance(j, int):
                raise ExecError(f"{where}: the index of {arr.name} is not an integer")
            if check and not (0 <= i < arr.dims[0] and 0 <= j < arr.dims[1]):
                raise ExecError(f"{where}: {arr.name}[{i}][{j}] is out of the array ({arr.dims[0]}×{arr.dims[1]})")
            e = i * arr.dims[1] + j
        else:
            e = idx[0]
            if check:
                arr.element(e, where)
            elif not isinstance(e, int):
                raise ExecError(f"{where}: the index of {arr.name} is not an integer")
        return e, arr.base + e * arr.type.size

    # ---- execution ----
    def run(self, max_steps=MAX_STEPS):
        # trace: [(s, k, addr, taken)] of the correct path; addr -1 (no memory), taken None (no branch)
        trace = []
        values = []                        # the value written by each executed instruction (or None)
        branches = {}                      # s -> [executed, taken]     (conditional branches)
        jumps = {}                         # s -> executed              (unconditional ones)
        regs, types, code, n = self.regs, self.types, self.code, len(self.code)
        k = s = 0
        # k: the iteration of the loop; in a program with labels, the backward branches taken before
        # (with the static index, it identifies each executed instruction)
        while s < n:
            if len(trace) >= max_steps:
                self.trace = trace
                raise ExecError(self._endless(max_steps, k))
            op = code[s]
            kind = op[0]
            where = op[-1]
            try:
                if kind == "op":
                    _, dest, fn, _ = op
                    v = fit(fn(regs), types[dest], where)
                    regs[dest] = v
                    trace.append((s, k, -1, None)); values.append(v)
                    s += 1
                elif kind == "load":
                    _, dest, arr, idx, _ = op
                    e, addr = self.address(arr, idx, where)
                    v = fit(arr.values[e], types[dest], where)
                    regs[dest] = v
                    trace.append((s, k, addr, None)); values.append(v)
                    s += 1
                elif kind == "store":
                    _, arr, idx, fn, _ = op
                    e, addr = self.address(arr, idx, where)
                    v = fit(fn(regs), arr.type, where)
                    arr.values[e] = v
                    trace.append((s, k, addr, None)); values.append(v)
                    s += 1
                elif kind == "prefetch":
                    _, arr, idx, _ = op
                    e, addr = self.address(arr, idx, where, check=False)
                    trace.append((s, k, addr, None)); values.append(None)
                    s += 1
                elif kind == "branch":
                    _, fn, target, _ = op
                    taken = True if fn is None else bool(fn(regs))
                    if fn is None:
                        jumps[s] = jumps.get(s, 0) + 1
                    else:
                        st = branches.setdefault(s, [0, 0]); st[0] += 1; st[1] += taken
                    trace.append((s, k, -1, taken)); values.append(None if fn is None else int(taken))
                    if taken:
                        k += target <= s
                        s = target
                    else:
                        s += 1
                elif kind == "skip":
                    _, fn, kk, _ = op
                    taken = bool(fn(regs))
                    st = branches.setdefault(s, [0, 0]); st[0] += 1; st[1] += taken
                    trace.append((s, k, -1, taken)); values.append(int(taken))
                    s += 1 + kk if taken else 1
                else:                       # the branch of the loop
                    _, fn, _ = op
                    taken = bool(fn(regs))
                    st = branches.setdefault(s, [0, 0]); st[0] += 1; st[1] += taken
                    trace.append((s, k, -1, taken)); values.append(int(taken))
                    k += 1
                    if not taken:
                        break
                    s = 0
            except ExecError:
                raise
            except (ZeroDivisionError, OverflowError, TypeError, ValueError) as e:
                raise ExecError(f"{where}: {e}")
        self.trace, self.values, self.branches = trace, values, branches
        self.iterations = k if self.old_style else k + 1
        executed = {**jumps, **{s: e for s, (e, _) in branches.items()}}
        self.operations = sum(executed.get(s, 0) * each for s, each in self.counted.items())
        return self

    def _endless(self, max_steps, k):
        # (the loop that does not end: of the ones being executed, the one with more iterations)
        if self.old_style or not self.loops:
            where = f"The loop did not end after {max_steps:,} instructions (iteration {k})"
        else:
            path, inside = [], []
            for path in self.paths():
                pass
            inside = self.inside[self.trace[-1][0]]
            count, l = max(zip(path, inside), default=(0, 0))
            where = f"The program did not end after {max_steps:,} instructions (loop {self.loop_name(l)}, iteration {count})"
        return where + ": check its condition, or reduce N."

    # ---- the values, step by step, for the web ----
    def register_types(self):
        return {name: repr(t) for name, t in self.types.items()}

    def steps(self, n=None):
        # What each of the first n executed instructions reads and gives, in program order:
        #   {"r": [[register, value]...], "w": [register, value], "e": "A[3]", "v": value stored, "t": taken}
        # (w: not for stores, branches and prefetches; e: the element of a memory access)
        regs = dict(self.regs0)
        for (s, k, addr, taken), value in zip(self.trace[:n], self.values):
            op = self.code[s]
            out = {"r": [[v, js(regs.get(v, 0))] for v in self.reads[s]]}
            if addr >= 0 or op[0] == "prefetch":
                arr = op[2] if op[0] == "load" else op[1]
                e = (addr - arr.base) // arr.type.size
                out["e"] = f"{arr.name}[{e}]" if len(arr.dims) == 1 else f"{arr.name}[{e // arr.dims[1]}][{e % arr.dims[1]}]"
            if op[0] in ("op", "load"):
                regs[op[1]] = value
                out["w"] = [op[1], js(value)]
            elif op[0] == "store":
                out["v"] = js(value)
            elif taken is not None:
                out["t"] = taken
            yield out

    # ---- the state, for the web ----
    def state_json(self, max_elements=64):
        regs = {}
        for name in sorted(self.regs):
            t = self.types.get(name)
            regs[name] = {"value": js(self.regs[name]), "type": repr(t) if t else ""}
        arrays = []
        for a in self.arrays.values():
            arrays.append({"name": a.name, "type": repr(a.type), "dims": a.dims, "base": a.base,
                           "elem_size": a.type.size, "values": [js(v) for v in a.values[:max_elements]],
                           "truncated": len(a.values) > max_elements})
        return {"instructions": len(self.trace), "iterations": self.iterations, "operations": self.operations,
                "loops": [{"first": a, "last": b} for a, b in self.loops], "unreachable": self.unreachable,
                "registers": regs,
                "arrays": arrays,
                "branches": {str(s): {"executed": e, "taken": t} for s, (e, t) in sorted(self.branches.items())}}


def js(v):
    # a value for JSON (NaN and the infinities are not valid JSON: they are given as texts)
    return v if not isinstance(v, float) or math.isfinite(v) else ("NaN" if v != v else ("inf" if v > 0 else "-inf"))


def _sources_of(text):
    # the part of a text that reads registers: for a store, its value first and then its index
    left, right = _split_assign(text)
    if not right:
        return text
    return right + " " + left if "[" in left else right


def _target_of(text):
    # the array access of an instruction text (load, store or prefetch), or None
    text = text.strip()
    if text.startswith("prefetch"):
        return text[len("prefetch"):].strip()
    if "=" in text:
        left, right = [s.strip() for s in _split_assign(text)]
        if _split_index(left):
            return left
        return right
    return None


def _split_assign(text):
    # "x = y == z" -> ["x", "y == z"]: the first "=" that is not part of ==, !=, <=, >=
    for i, ch in enumerate(text):
        if ch == "=" and (i + 1 >= len(text) or text[i + 1] != "=") and (i == 0 or text[i - 1] not in "=!<>"):
            return text[:i], text[i + 1:]
    return text, ""


def execute(program_json, N, max_steps=MAX_STEPS):
    return Machine(program_json, N).run(max_steps)
