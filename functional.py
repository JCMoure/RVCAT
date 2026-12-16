# Functional execution of an executable program: a program with initial data ("data"), whose
# instructions are run with real values (docs/functional-execution.md of rvcat-web-ui).
#
# The interpreter runs the loop in program order and gives the dynamic trace of the correct path:
# for each executed instruction, its static index, its iteration, its byte address (memory
# instructions) and its outcome (branches). The timing model (scheduler) follows that trace instead
# of the strides and probabilities of a non-executable program; the Cache panel uses its accesses.
#
# Scalar and vector instructions, 1D and 2D arrays (2D stored by rows), indexes in elements. A vector
# register is a tuple with the values of its lanes: "x[0:7] = y[0:7] + z[0:7]" (a scalar operand is the
# same value in all the lanes), "x[0:7] = A[i:i+7]", "x[0:3] = shuffle(y[0:3], z[0:3], [0, 4, 1, 5])",
# "C[i:i+7] = x[0:7] if m[0:7]". Its lane 0 can be used as a scalar, "s = x[0] + y[0]": there is no
# instruction that adds all the lanes, which are added with shuffles and additions. Two ways to write the control flow, which cannot be mixed in a program:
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
#     "registers": {"key": 37, "X": "N"},   (a vector register: one value for all the lanes, or a list)
#     "results":   ["s", "C"]               (what another version of the program must also give: see compare)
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
REDUCTIONS  = ("sum", "min", "max")             # they are not instructions (see Compiler.call)
MASK_TESTS  = {"any": any, "all": all, "none": lambda lanes: not any(lanes)}
LANES       = re.compile(r"^([A-Za-z_]\w*)\s*\[\s*(\d+)\s*:\s*(\d+)\s*\]$")     # x[0:7]
TOLERANCE   = {4: 1e-5, 8: 1e-10}               # relative, for the FLOAT results of two versions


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


def lanewise(fn, where, *values):
    # fn applied to each lane; a scalar operand is the same in all of them
    n = {len(v) for v in values if isinstance(v, tuple)}
    if not n:
        return fn(*values)
    if len(n) > 1:
        raise ExecError(f"{where}: operands with different numbers of lanes ({', '.join(map(str, sorted(n)))})")
    return tuple(fn(*(v[i] if isinstance(v, tuple) else v for v in values)) for i in range(n.pop()))


def is_float(value):
    return isinstance(value[0] if isinstance(value, tuple) else value, float)


def fit(value, t: VType, what: str):
    # the value written into a register or an element of type t (or each lane of a vector)
    if isinstance(value, tuple):
        return tuple(fit(v, t, what) for v in value)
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
_COMPARISON = re.compile(r"(==|!=|<=|>=|(?<![<>])[<>](?![<>]))")


def _python_source(text):
    text = text.strip()
    if "?" in text:                              # c ? x : y   (the ":" of "x[0:3]" are not the one looked for)
        cond, rest = text.split("?", 1)
        depth = 0
        for i, ch in enumerate(rest):
            depth += (ch in "([") - (ch in ")]")
            if ch == ":" and not depth:
                return f"({rest[:i]}) if ({cond}) else ({rest[i + 1:]})"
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
        self.alone = tree.body                   # "k = x[0]": a move from a vector register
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
            if name in m.lanes:
                raise ExecError(f"{where}: {name} is a vector register: write its lanes, {name}[0:{m.lanes[name] - 1}]")
            m.used_registers.add(name)
            return lambda regs: regs.get(name, 0)
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name):
            return self.lanes_of(n)
        if isinstance(n, ast.UnaryOp):
            a = self.node(n.operand)
            if isinstance(n.op, ast.USub):
                if hasattr(a, "literal"):
                    v = -a.literal
                    f = lambda regs: v
                    f.literal = v
                    return f
                return lambda regs: lanewise(lambda x: -x, where, a(regs))
            if isinstance(n.op, ast.Invert):
                return lambda regs: lanewise(lambda x: ~x, where, a(regs))
            if isinstance(n.op, ast.Not):
                return lambda regs: lanewise(lambda x: int(not x), where, a(regs))
        if isinstance(n, ast.BinOp):
            return self.binop(n)
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            a, b = self.node(n.left), self.node(n.comparators[0])
            a, b = self.promote(a, b)
            op = n.ops[0]
            cmp = {ast.Eq: lambda x, y: x == y, ast.NotEq: lambda x, y: x != y, ast.Lt: lambda x, y: x < y,
                   ast.LtE: lambda x, y: x <= y, ast.Gt: lambda x, y: x > y, ast.GtE: lambda x, y: x >= y}.get(type(op))
            if cmp:
                def one(x, y):
                    _check_kinds(x, y, "comparison", where)
                    return int(cmp(x, y))
                return lambda regs: lanewise(one, where, a(regs), b(regs))
        if isinstance(n, ast.IfExp):
            c, a, b = self.node(n.test), self.node(n.body), self.node(n.orelse)
            a, b = self.promote(a, b)
            return lambda regs: lanewise(lambda m_, x, y: x if m_ else y, where, c(regs), a(regs), b(regs))
        if isinstance(n, ast.BoolOp):
            parts = [self.node(v) for v in n.values]
            if isinstance(n.op, ast.And):
                return lambda regs: int(all(p(regs) for p in parts))
            return lambda regs: int(any(p(regs) for p in parts))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("shuffle", "permute"):
            return self.shuffle(n)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and len(n.args) == 1 and not n.keywords:
            return self.call(n.func.id, self.node(n.args[0]))
        raise ExecError(f"{where}: this expression cannot be executed")

    def lanes_of(self, n):
        # x[0:7]: lanes of a vector register; x[0]: its lane 0, a scalar
        m, where, name = self.m, self.where, n.value.id
        if name in m.arrays:
            raise ExecError(f"{where}: an element of an array is only read by a load, x = {name}[i]")
        if name in m.lanes and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, int):
            # a FLOAT scalar is the lane 0 of its register; the INT scalars are in other registers
            if n.slice.value != 0:
                raise ExecError(f"{where}: only the lane 0 of {name} can be used as a scalar: move the lane with a shuffle or a permute")
            t = m.types.get(name)
            if t is not None and t.kind == "INT" and n is not self.alone:
                raise ExecError(f"{where}: move first the lane to a scalar register: k = {name}[0]")
            m.used_registers.add(name)
            return lambda regs: regs[name][0]
        lo, hi = (getattr(x, "value", None) for x in (n.slice.lower, n.slice.upper)) if isinstance(n.slice, ast.Slice) else (None, None)
        if not isinstance(lo, int) or not isinstance(hi, int) or hi < lo:
            raise ExecError(f"{where}: the lanes of {name} are written as {name}[0:3]")
        if hi >= m.lanes[name]:
            raise ExecError(f"{where}: {name} has {m.lanes[name]} lanes, from 0 to {m.lanes[name] - 1}")
        m.used_registers.add(name)
        return lambda regs: regs[name][lo:hi + 1]

    def shuffle(self, n):
        # shuffle(y[0:3], z[0:3], [0, 4, 1, 5]): lanes of y (from 0) and then of z. shuffle and permute give
        # the same values: they are different operations for the processor
        where, name = self.where, n.func.id
        pattern = n.args[-1] if n.args else None
        if not isinstance(pattern, ast.List):
            raise ExecError(f"{where}: {name} needs the lanes of the result, e.g. {name}(y[0:3], z[0:3], [0, 4, 1, 5])")
        take = [getattr(x, "value", None) for x in pattern.elts]
        sources = [self.node(x) for x in n.args[:-1]]
        if not 1 <= len(sources) <= 2:
            raise ExecError(f"{where}: {name} combines one or two vector registers")
        def f(regs):
            values = [x(regs) for x in sources]
            if not all(isinstance(v, tuple) for v in values):
                raise ExecError(f"{where}: {name} combines the lanes of vector registers")
            lanes = [v for value in values for v in value]
            if not all(isinstance(t, int) and 0 <= t < len(lanes) for t in take):
                raise ExecError(f"{where}: the lanes of the sources go from 0 to {len(lanes) - 1}")
            return tuple(lanes[t] for t in take)
        return f

    def promote(self, a, b):
        # a number written in the text takes the kind of the other operand (x * 2 with x a float)
        if hasattr(a, "literal") and not hasattr(b, "literal"):
            v = a.literal
            a = lambda regs, b=b: float(v) if is_float(b(regs)) else v
        elif hasattr(b, "literal") and not hasattr(a, "literal"):
            v = b.literal
            b = lambda regs, a=a: float(v) if is_float(a(regs)) else v
        return a, b

    def binop(self, n):
        # a*b + c: computed exactly and rounded once (FMA)
        if isinstance(n.op, ast.Add) and any(isinstance(x, ast.BinOp) and isinstance(x.op, ast.Mult) for x in (n.left, n.right)):
            prod, other = (n.left, n.right) if isinstance(n.left, ast.BinOp) and isinstance(n.left.op, ast.Mult) else (n.right, n.left)
            p1, p2 = self.promote(self.node(prod.left), self.node(prod.right))
            c = self.promote(self.node(other), p1)[0]
            where = self.where
            def one(x, y, z):
                _check_kinds(x, y, "*", where)
                _check_kinds(x, z, "+", where)
                if isinstance(x, float) and all(math.isfinite(v) for v in (x, y, z)):
                    return float(Fraction(x) * Fraction(y) + Fraction(z))
                return x * y + z
            return lambda regs: lanewise(one, where, p1(regs), p2(regs), c(regs))
        a, b = self.promote(self.node(n.left), self.node(n.right))
        sym = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Mod: "%", ast.LShift: "<<",
               ast.RShift: ">>", ast.BitAnd: "&", ast.BitOr: "|", ast.BitXor: "^", ast.FloorDiv: "/"}.get(type(n.op))
        if sym is None:
            raise ExecError(f"{self.where}: this operation cannot be executed")
        return self.binop_fn(n.op, a, b, sym)

    def binop_fn(self, op, a, b, sym):
        where = self.where
        def one(x, y):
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
        return lambda regs: lanewise(one, where, a(regs), b(regs))

    def call(self, name, a):
        where = self.where
        if name in REDUCTIONS:
            raise ExecError(f"{where}: there is no instruction that combines all the lanes ({name}): write its steps, "
                            "e.g. h[0:1] = permute(x[0:3], [2, 3]), l[0:1] = x[0:1] + h[0:1], h[0:1] = shuffle(l[0:1], [1, 0]), s = l[0] + h[0]")
        if name in MASK_TESTS:
            def f(regs):
                v = a(regs)
                if not isinstance(v, tuple):
                    raise ExecError(f"{where}: {name} needs the lanes of a vector register, e.g. {name}(x[0:3])")
                return int(MASK_TESTS[name](v))
            return f
        if name in FLOAT_FUNCS:
            single = FLOAT_FUNCS[name] == 4
            def one(x):
                v = float(x)
                return to_single(v) if single else v
        elif name in INT_FUNCS:
            def one(v):
                if isinstance(v, float):
                    if not math.isfinite(v):
                        raise ExecError(f"{where}: the conversion of {v} to an integer is not possible")
                    v = int(v)                # truncation toward zero, as in C
                return v
        elif name == "sqrt":
            def one(v):
                if not isinstance(v, float):
                    raise ExecError(f"{where}: sqrt needs a FLOAT value")
                return math.sqrt(v) if v >= 0 else math.nan
        else:
            raise ExecError(f"{where}: the function '{name}' is not known")
        return lambda regs: lanewise(one, where, a(regs))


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
        self._find_lanes()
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
                zero = 0.0 if t is not None and t.kind == "FLOAT" else 0
                self.regs[name] = (zero,) * self.lanes[name] if name in self.lanes else zero
        self.regs0   = dict(self.regs)                                     # the state before the execution
        self.memory0 = {a.name: list(a.values) for a in self.arrays.values()}
        if self.old_style and self.code[-1][0] != "loop":
            raise ExecError("The last instruction must be the branch of the loop: 'if c go back'.")
        for name in self.labels:
            if name in self.used_registers or name in self.types or name in self.arrays:
                raise ExecError(f"The label {name} has the name of a variable or an array")
        self._find_loops()

    def _find_lanes(self):
        # the vector registers: {name: lanes}, from the lanes named in the texts ("x[0:7]") and the declarations
        self.lanes = {}
        for ins in self.instrs:
            for name, hi in re.findall(r"([A-Za-z_]\w*)\s*\[\s*\d+\s*:\s*(\d+)\s*\]", ins.get("text") or ""):
                if name not in self.arrays:
                    self.lanes[name] = max(self.lanes.get(name, 0), int(hi) + 1)
        for name in self.lanes:
            try:
                self.lanes[name] = max(self.lanes[name], int(self.decl.get(name, {}).get("lanes") or 0))
            except (TypeError, ValueError):
                pass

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
            yield self.advance_path(count, before, s)
            before = s

    def advance_path(self, count, before, s):
        # count: the iteration of every loop, updated when instruction s is executed after `before`
        again = self.backward.get(before) if s <= before else None
        for l in self.inside[s]:
            first, last = self.loops[l]
            if not first <= before <= last:
                count[l] = 0
            elif again == first:
                count[l] += 1
        return [count[l] for l in self.inside[s]]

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
                if ins.get("type") in ("MEM", "VMEM") and ins.get("source2") == name and ins.get("oper") == "LOAD":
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
                if ins.get("type") in ("MEM", "VMEM"):
                    acc = _split_index(ins.get("text", "").split("=", 1)[-1].strip())
                    if acc and acc[0] in self.arrays:
                        types[dest] = self.arrays[acc[0]].type
                        continue
                size = ins.get("size")
                rhs = _split_assign(ins.get("text", ""))[1]
                if ins.get("oper") == "CMP" or _COMPARISON.search(rhs) or re.match(r"\s*(any|all|none)\s*\(", rhs):
                    types[dest] = vtype("INT", "word")       # a condition: 1 or 0
                    continue
                if ins.get("type") in ("FLOAT", "VFLOAT"):
                    size = "double" if size in ("double", "long") else "single"
                    types[dest] = vtype("FLOAT", size)
                elif ins.get("type") in ("INT", "VINT"):
                    types[dest] = vtype("INT", size)
        return types

    def _init_registers(self, specs):
        for name, v in specs.items():
            t = self.types.get(name)
            if t is None:
                t = vtype("FLOAT" if isinstance(v, float) else "INT", "word")
                self.types[name] = t
            if name in self.lanes:
                lanes = v if isinstance(v, list) else [v] * self.lanes[name]
                if len(lanes) != self.lanes[name]:
                    raise ExecError(f"Register {name}: it has {self.lanes[name]} lanes, and {len(lanes)} values")
                lanes = [self._number(x, f"Register {name}") for x in lanes]
                self.regs[name] = fit(tuple(float(x) if t.kind == "FLOAT" else int(x) for x in lanes), t, f"Register {name}")
                continue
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
            return ("prefetch", self.arrays[acc[0]], [c.compile(x.split(":")[0]) for x in acc[1]], where)
        if "=" not in text or re.match(r"^[^=]*[<>!]=", text.split("=", 1)[0] + "="):
            raise ExecError(f"{where}: this instruction cannot be executed (no assignment)")
        left, right = [s.strip() for s in _split_assign(text)]
        acc, reg = _split_index(left), LANES.match(left)
        if acc and not (reg and acc[0] in self.lanes):   # a store
            if acc[0] not in self.arrays:
                raise ExecError(f"{where}: the array {acc[0]} has no data")
            mask = None
            m = re.match(r"^(.+?)\s+if\s+(.+)$", right)
            if m:                                         # masked: only the lanes where the mask is true
                right, mask = m.group(1), c.compile(m.group(2))
            return ("store", self.arrays[acc[0]], self._index(c, acc[1]), c.compile(right), mask, where)
        lanes = None
        if reg:
            left, lanes = reg.group(1), (int(reg.group(2)), int(reg.group(3)))
        if not NAME.match(left):
            raise ExecError(f"{where}: the destination '{left}' is not understood")
        if left in self.lanes and lanes is None:
            raise ExecError(f"{where}: {left} is a vector register: write its lanes, {left}[0:{self.lanes[left] - 1}]")
        if left not in self.types:
            self.types[left] = vtype(d.get("type", "INT"), d.get("size"))
        if lanes and lanes[0] > 0:
            self.used_registers.add(left)                 # (it keeps the lower lanes)
        acc = _split_index(right)
        if acc and acc[0] in self.arrays:                # a load
            return ("load", left, self.arrays[acc[0]], self._index(c, acc[1]), lanes, where)
        if acc and acc[0] not in self.lanes:
            raise ExecError(f"{where}: the array {acc[0]} has no data")
        return ("op", left, c.compile(right), lanes, where)

    def _index(self, c, texts):
        # the indexes of an access: [function...], and the one of its last element ("A[i:i+3]"), or None
        first, last = texts[-1].split(":") if ":" in texts[-1] else (texts[-1], None)
        return [c.compile(x) for x in (*texts[:-1], first)], None if last is None else c.compile(last)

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

    def elements(self, arr, index, where):
        # (first element, its address, number of elements or None: a scalar access)
        fns, last = index
        e, addr = self.address(arr, fns, where)
        if last is None:
            return e, addr, None
        end, _ = self.address(arr, [*fns[:-1], last], where)
        if end < e:
            raise ExecError(f"{where}: the elements of {arr.name} go from the lower to the higher one")
        return e, addr, end - e + 1

    def _write(self, dest, value, lanes, where):
        # a register; "x[0:3] = ..." leaves the lanes above at 0, and "x[4:7] = ..." keeps the other ones
        v = fit(value, self.types[dest], where)
        if lanes is None:
            if isinstance(v, tuple):
                raise ExecError(f"{where}: {len(v)} lanes written into {dest}, which is not a vector register")
        else:
            lo, hi = lanes
            n, old = hi - lo + 1, self.regs[dest]
            if not isinstance(v, tuple):
                v = (v,) * n                               # the same value in all the lanes
            if len(v) != n:
                raise ExecError(f"{where}: {len(v)} lanes written into {n}")
            zero = 0.0 if self.types[dest].kind == "FLOAT" else 0
            v = (old[:lo] if lo else ()) + v + (old[hi + 1:] if lo else (zero,) * (self.lanes[dest] - n))
        self.regs[dest] = v
        return v

    # ---- execution ----
    def run(self, max_steps=MAX_STEPS):
        # trace: [(s, k, addr, taken)] of the correct path; addr -1 (no memory), taken None (no branch)
        trace = []
        values = []                        # the value written by each executed instruction (or None)
        branches = {}                      # s -> [executed, taken]     (conditional branches)
        jumps = {}                         # s -> executed              (unconditional ones)
        regs, code, n = self.regs, self.code, len(self.code)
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
                    _, dest, fn, lanes, _ = op
                    v = self._write(dest, fn(regs), lanes, where)
                    trace.append((s, k, -1, None)); values.append(v)
                    s += 1
                elif kind == "load":
                    _, dest, arr, idx, lanes, _ = op
                    e, addr, n_ = self.elements(arr, idx, where)
                    v = self._write(dest, arr.values[e] if n_ is None else tuple(arr.values[e:e + n_]), lanes, where)
                    trace.append((s, k, addr, None)); values.append(v)
                    s += 1
                elif kind == "store":
                    _, arr, idx, fn, mask, _ = op
                    e, addr, n_ = self.elements(arr, idx, where)
                    v = fit(fn(regs), arr.type, where)
                    if n_ is None:
                        if isinstance(v, tuple):
                            raise ExecError(f"{where}: {len(v)} lanes written into one element")
                        arr.values[e] = v
                    else:
                        v = v if isinstance(v, tuple) else (v,) * n_
                        on = (1,) * n_ if mask is None else mask(regs)
                        if len(v) != n_ or not isinstance(on, tuple) or len(on) != n_:
                            raise ExecError(f"{where}: different numbers of lanes and elements")
                        v = tuple(x if m_ else None for x, m_ in zip(v, on))     # (None: not written)
                        arr.values[e:e + n_] = [old if x is None else x for x, old in zip(v, arr.values[e:e + n_])]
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
        # (the value of a vector: the list of its lanes; null: not written by a masked store; "e": "A[8:15]")
        # (w: not for stores, branches and prefetches; e: the element of a memory access)
        regs = dict(self.regs0)
        for (s, k, addr, taken), value in zip(self.trace[:n], self.values):
            yield self._step(regs, s, addr, taken, value)
            if self.code[s][0] in ("op", "load"):
                regs[self.code[s][1]] = value

    def _step(self, regs, s, addr, taken, value):
        # (regs: before the instruction)
        op = self.code[s]
        out = {"r": [[v, js(regs.get(v, 0))] for v in self.reads[s]]}
        if addr >= 0 or op[0] == "prefetch":
            arr = op[2] if op[0] == "load" else op[1]
            e = (addr - arr.base) // arr.type.size
            last = op[0] != "prefetch" and op[3 if op[0] == "load" else 2][1]
            n_ = (op[4][1] - op[4][0] + 1 if op[0] == "load" else len(value)) if last else 1
            row, e = ("", e) if len(arr.dims) == 1 else (f"[{e // arr.dims[1]}]", e % arr.dims[1])
            out["e"] = f"{arr.name}{row}[{e}:{e + n_ - 1}]" if n_ > 1 else f"{arr.name}{row}[{e}]"
        if op[0] in ("op", "load"):
            out["w"] = [op[1], js(value)]
        elif op[0] == "store":
            out["v"] = js(value)
        elif taken is not None:
            out["t"] = taken
        return out

    def mispredicted_path(self, s, taken):
        # the instruction that a mispredicted branch s leads to (taken: its real outcome)
        op = self.code[s]
        if taken:
            return s + 1
        return 0 if op[0] == "loop" else s + 1 + op[2] if op[0] == "skip" else op[2]

    def speculation(self):
        return Speculation(self)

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
    # a value for JSON (NaN and the infinities are not valid JSON: they are given as texts; a vector: a list)
    if isinstance(v, tuple):
        return [js(x) for x in v]
    return v if not isinstance(v, float) or math.isfinite(v) else ("NaN" if v != v else ("inf" if v > 0 else "-inf"))


class Speculation:
    # The wrong path of an executable program. The state (registers and memory) of the correct path
    # follows its trace, instruction by instruction as they are dispatched (advance); after a
    # mispredicted branch, start() makes a copy of it, and step() executes there the instructions of the
    # wrong path. It changes neither the results of the program nor the state of the correct path.
    # An access out of its array reads 0, and an impossible operation gives 0: a processor finds out that
    # the path was wrong before the error.
    def __init__(self, machine):
        self.m = machine
        self.regs = dict(machine.regs0)
        self.memory = {name: list(v) for name, v in machine.memory0.items()}
        self.wrong_regs, self.written = None, None

    def advance(self, t):
        s, _, addr, _ = self.m.trace[t]
        op, value = self.m.code[s], self.m.values[t]
        if op[0] in ("op", "load"):
            self.regs[op[1]] = value
        elif op[0] == "store":
            arr = op[1]
            e = (addr - arr.base) // arr.type.size
            for i, v in enumerate(value if isinstance(value, tuple) else (value,)):
                if v is not None:
                    self.memory[arr.name][e + i] = v

    def start(self):
        self.wrong_regs, self.written = dict(self.regs), {}      # written: (array, element) -> value

    def _read(self, arr, e):
        if not 0 <= e < len(arr.values):
            return 0.0 if arr.type.kind == "FLOAT" else 0
        return self.written.get((arr.name, e), self.memory[arr.name][e])

    def step(self, s, predict):
        # executes instruction s: (address or -1, taken or None, the next instruction, what it reads and
        # gives). predict(s): the direction of a conditional branch; the wrong path follows the prediction
        m, regs = self.m, self.wrong_regs
        op = m.code[s]
        kind, where = op[0], op[-1]
        before, final = dict(regs), m.regs
        addr, taken, value, nxt = -1, None, None, s + 1
        m.regs = regs                                            # (the methods of the machine use its registers)
        try:
            if kind in ("load", "store", "prefetch"):
                arr = op[2] if kind == "load" else op[1]
                index = op[3] if kind == "load" else op[2]
                fns, last = index if kind != "prefetch" else (index, None)
                try:
                    e, addr = m.address(arr, fns, where, check=False)
                    n_ = 1 if last is None else max(1, m.address(arr, [*fns[:-1], last], where, check=False)[0] - e + 1)
                except (ExecError, ArithmeticError, TypeError, ValueError):
                    e, addr, n_ = 0, arr.base, 1
                if addr < 0:                                     # (before the first array)
                    e, addr = 0, arr.base
            if kind == "op" or kind == "load":
                dest, lanes = op[1], op[3] if kind == "op" else op[4]
                try:
                    if kind == "op":
                        value = op[2](regs)
                    else:
                        value = self._read(arr, e) if last is None else tuple(self._read(arr, e + i) for i in range(n_))
                    value = m._write(dest, value, lanes, where)
                except (ExecError, ArithmeticError, TypeError, ValueError):
                    value = m._write(dest, 0.0 if m.types[dest].kind == "FLOAT" else 0, lanes, where)
            elif kind == "store":
                try:
                    value = fit(op[3](regs), arr.type, where)
                    if last is not None:
                        value = value if isinstance(value, tuple) else (value,) * n_
                        on = (1,) * n_ if op[4] is None else op[4](regs)
                        value = tuple(x if m_ else None for x, m_ in zip(value, on))
                except (ExecError, ArithmeticError, TypeError, ValueError):
                    zero = 0.0 if arr.type.kind == "FLOAT" else 0
                    value = zero if last is None else (zero,) * n_
                for i, v in enumerate(value if isinstance(value, tuple) else (value,)):
                    if v is not None:
                        self.written[arr.name, e + i] = v
            elif kind == "branch":
                taken = True if op[1] is None else predict(s)
                if taken:
                    nxt = op[2]
            elif kind == "skip":
                taken = predict(s)
                nxt = s + 1 + op[2] * taken
            elif kind == "loop":
                taken = predict(s)
                nxt = 0 if taken else len(m.code)
        finally:
            m.regs = final
        return addr, taken, nxt, m._step(before, s, addr, taken, value)


def _sources_of(text):
    # the part of a text that reads registers: for a store, its value first and then its index
    # (a vector register that is written is also read when its lower lanes are kept: "x[4:7] = ...")
    left, right = _split_assign(text)
    if not right:
        return text
    lanes = LANES.match(left.strip())
    if lanes and lanes.group(2) == "0":
        return right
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


# ---------------------------------------------------------------------------------------------
# Two versions of a program: do they give the same results?
# ---------------------------------------------------------------------------------------------
def _compare_values(a, b, size):
    # ("equal" | "close" | "different", relative difference): "close", a FLOAT with another rounding
    if a == b or (a != a and b != b):
        return "equal", 0.0
    if isinstance(a, float) or isinstance(b, float):
        if math.isfinite(a) and math.isfinite(b):
            rel = abs(a - b) / max(abs(a), abs(b))
            return ("close" if rel <= TOLERANCE[size] else "different"), rel
        return "different", math.inf
    return "different", math.inf


def compare(json_a, json_b, N):
    # The final values of two programs, with the same N. What is compared: the registers and arrays of
    # "results" (data) of any of them; without it, the arrays that they write.
    #   {"results": [{"name", "kind": array|register, "type", "elements", "result": equal|close|different|missing,
    #                 "differ": elements that are not equal, "max_rel", "at": index, "a", "b": the first different values, or
    #                 the one of a register}],
    #    "result": the worst one (null: nothing to compare), "inputs": [arrays with other initial values],
    #    "tolerance", "a", "b": {"instructions", "operations"}}; or {"error", "program": "a"|"b"}
    machines = {}
    for which, program in (("a", json_a), ("b", json_b)):
        try:
            machines[which] = execute(program, N)
        except ExecError as e:
            return {"error": str(e), "program": which}
    a, b = machines["a"], machines["b"]
    names = []
    for program in (json_a, json_b):
        names += [n for n in (program.get("data") or {}).get("results") or [] if n not in names]
    if not names:
        names = list(dict.fromkeys(op[1].name for m in (a, b) for op in m.code if op[0] == "store"))
    out, order = [], ["equal", "close", "different", "missing"]
    for name in names:
        va, vb, kind, t = _final(a, name), _final(b, name), "array" if name in a.arrays or name in b.arrays else "register", None
        t = (a.arrays.get(name) or b.arrays.get(name)).type if kind == "array" else a.types.get(name) or b.types.get(name)
        item = {"name": name, "kind": kind, "type": repr(t) if t else "", "result": "missing"}
        if va is not None and vb is not None and len(va) == len(vb):
            each = [_compare_values(x, y, t.size if t and t.kind == "FLOAT" else 8) for x, y in zip(va, vb)]
            worst = max((r for r, _ in each), key=order.index)
            at = next((i for i, (r, _) in enumerate(each) if r == worst and r != "equal"), None)
            rel = max(r for _, r in each)
            item.update(result=worst, elements=len(va), differ=sum(r != "equal" for r, _ in each),
                        max_rel=rel if math.isfinite(rel) else None)
            if at is None and len(va) == 1:
                at = 0                                    # (a register: its value, also when it is the same)
            if at is not None:
                item.update(at=at, a=js(va[at]), b=js(vb[at]))
        out.append(item)
    return {"results": out, "result": max((x["result"] for x in out), key=order.index) if out else None,
            "inputs": [n for n in a.memory0 if n in b.memory0 and a.memory0[n] != b.memory0[n]],
            "tolerance": {"single": TOLERANCE[4], "double": TOLERANCE[8]}, "N": int(N),
            **{w: {"instructions": len(m.trace), "operations": m.operations} for w, m in machines.items()}}


def _final(m, name):
    # the final values of an array or a register, as a list (None: the program does not have it)
    if name in m.arrays:
        return m.arrays[name].values
    if name in m.used_registers or any(op[0] in ("op", "load") and op[1] == name for op in m.code):
        v = m.regs.get(name)
        return None if v is None else list(v) if isinstance(v, tuple) else [v]
    return None
