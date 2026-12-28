"""Score Python solutions in fresh, resource-limited, isolated interpreters."""

from __future__ import annotations

import json
import math
import re
import signal
import subprocess
import sysconfig
from pathlib import Path
from typing import Any

_READY = b"READY\n"
_TIMEOUT = 4.0
_MAX_RESULT = 1 << 20

_CHILD = r"""
import _string
import ast
import bisect
import collections
import ctypes
import datetime
import decimal
import functools
import heapq
import itertools
import json
import math
import os
import re
import resource
import sys
import time
import types
import typing
import unicodedata
import _strptime


def restrict():
    lib = ctypes.CDLL('libseccomp.so.2')
    ptr = ctypes.c_void_p
    uint = ctypes.c_uint32
    cint = ctypes.c_int
    lib.seccomp_init.argtypes = [uint]
    lib.seccomp_init.restype = ptr
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_syscall_resolve_name.restype = cint
    lib.seccomp_rule_add.argtypes = [ptr, uint, cint, ctypes.c_uint]
    lib.seccomp_rule_add.restype = cint
    lib.seccomp_load.argtypes = [ptr]
    lib.seccomp_load.restype = cint
    lib.seccomp_release.argtypes = [ptr]
    lib.seccomp_release.restype = None
    ctx = lib.seccomp_init(0x80000000)
    if not ctx:
        raise RuntimeError('seccomp_init')
    try:
        for name in (
            b'write', b'exit', b'exit_group', b'brk', b'mmap', b'munmap',
            b'mremap', b'mprotect', b'madvise', b'futex', b'rt_sigaction',
            b'rt_sigprocmask', b'rt_sigreturn', b'sigaltstack',
            b'clock_gettime', b'getrandom',
        ):
            number = lib.seccomp_syscall_resolve_name(name)
            if number < 0 or lib.seccomp_rule_add(ctx, 0x7fff0000, number, 0) != 0:
                raise RuntimeError('seccomp_rule_add')
        for name in (b'openat', b'newfstatat', b'statx'):
            number = lib.seccomp_syscall_resolve_name(name)
            if number >= 0 and lib.seccomp_rule_add(ctx, 0x00050001, number, 0) != 0:
                raise RuntimeError('seccomp deny')
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError('seccomp_load')
    finally:
        lib.seccomp_release(ctx)


SAFE = {
    item.__name__: item for item in (
        abs, all, any, ascii, bin, bool, bytes, callable, chr, complex,
        dict, divmod, enumerate, filter, float, format, frozenset, hex,
        int, isinstance, issubclass, iter, len, list, map, max, min, next,
        oct, ord, pow, range, repr, reversed, round, set, slice, sorted,
        str, sum, tuple, zip,
        Exception, ArithmeticError, AssertionError, IndexError, KeyError,
        LookupError, NameError, NotImplementedError, OverflowError,
        RuntimeError, StopIteration, TypeError, ValueError, ZeroDivisionError,
        UnicodeError, UnicodeDecodeError, UnicodeEncodeError,
    )
}

EXPORTS = {
    'math': (
        'acos acosh asin asinh atan atan2 atanh ceil comb copysign cos cosh '
        'degrees dist e erf erfc exp exp2 expm1 fabs factorial floor fmod '
        'frexp fsum gamma gcd hypot inf isclose isfinite isinf isnan isqrt '
        'lcm ldexp lgamma log log10 log1p log2 modf nan nextafter perm pi '
        'pow prod radians remainder sin sinh sqrt sumprod tan tanh tau '
        'trunc ulp fma'
    ),
    're': (
        'compile escape findall finditer fullmatch match search split sub subn '
        'A ASCII I IGNORECASE M MULTILINE S DOTALL U UNICODE X VERBOSE '
        'NOFLAG RegexFlag Pattern Match error PatternError'
    ),
    'collections': 'Counter defaultdict deque OrderedDict ChainMap',
    'itertools': (
        'accumulate batched chain combinations combinations_with_replacement '
        'compress count cycle dropwhile filterfalse groupby islice pairwise '
        'permutations product repeat starmap takewhile tee zip_longest'
    ),
    'functools': 'cache lru_cache reduce partial cmp_to_key',
    'datetime': (
        'date datetime time timedelta timezone tzinfo UTC MINYEAR MAXYEAR'
    ),
    'decimal': (
        'Decimal Context DecimalException InvalidOperation DivisionByZero '
        'Overflow Underflow Inexact Rounded Subnormal Clamped FloatOperation '
        'ROUND_CEILING ROUND_DOWN ROUND_FLOOR ROUND_HALF_DOWN ROUND_HALF_EVEN '
        'ROUND_HALF_UP ROUND_UP ROUND_05UP getcontext localcontext'
    ),
    'heapq': (
        'heapify heappop heappush heappushpop heapreplace merge nlargest '
        'nsmallest heapify_max heappop_max heappush_max heappushpop_max '
        'heapreplace_max'
    ),
    'bisect': 'bisect bisect_left bisect_right insort insort_left insort_right',
    'typing': (
        'Any Callable Collection Container Counter DefaultDict Deque Dict '
        'FrozenSet Generator Hashable Iterable Iterator List Literal Mapping '
        'MutableMapping MutableSequence MutableSet Optional OrderedDict '
        'Sequence Set Tuple Union NoReturn Never Final Type TypeAlias '
        'TypeVar cast AbstractSet ChainMap Reversible Sized SupportsInt '
        'SupportsFloat Annotated'
    ),
}

MODULES = {}
MEMBERS = {}
for module_name, names in EXPORTS.items():
    module = sys.modules[module_name]
    members = {
        name: getattr(module, name) for name in names.split() if hasattr(module, name)
    }
    MEMBERS[module_name] = frozenset(members)
    MODULES[module_name] = types.SimpleNamespace(**members)


class GuardFormat(ast.NodeTransformer):
    def visit_Attribute(self, node):
        self.generic_visit(node)
        if node.attr != 'format':
            return node
        return ast.copy_location(ast.Call(
            func=ast.Name(id='__guard_format',ctx=ast.Load()),
            args=[node.value],keywords=[]),node)


def guard_format(receiver):
    def call(template, /, *args, **kwargs):
        if type(template) is not str:
            raise Rejected()
        def check(text, depth):
            if depth > 2:
                raise Rejected()
            for _, name, spec, _ in _string.formatter_parser(text):
                if name is not None and not (
                    not name or name.isdecimal() or name.isidentifier()
                ):
                    raise Rejected()
                if spec:
                    check(spec, depth+1)
        check(template, 0)
        return str.format(template, *args, **kwargs)
    if receiver is str:
        return call
    if type(receiver) is not str:
        raise Rejected()
    return lambda *a, **kw: call(receiver, *a, **kw)


class Rejected(BaseException):
    pass


def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name == "_strptime" and not level:
        return _strptime
    if level or name not in MODULES:
        raise Rejected()
    if fromlist and any(item not in MEMBERS[name] for item in fromlist):
        raise Rejected()
    return MODULES[name]


SAFE['__import__'] = safe_import

METHODS = frozenset((
    'append appendleft clear copy count extend extendleft index insert pop '
    'popleft remove reverse rotate sort maxlen '
    'get items keys popitem setdefault update values fromkeys move_to_end '
    'most_common elements subtract total new_child parents maps '
    'capitalize casefold center endswith expandtabs find isalnum isalpha '
    'isascii isdecimal isdigit isidentifier islower isnumeric isspace '
    'istitle isupper join lower lstrip partition removeprefix removesuffix '
    'replace rfind rindex rjust ljust rpartition rsplit rstrip split '
    'splitlines startswith strip swapcase title upper zfill maketrans translate '
    'add discard difference intersection union issubset issuperset '
    'isdisjoint symmetric_difference difference_update intersection_update '
    'symmetric_difference_update '
    'bit_count bit_length as_integer_ratio is_integer numerator denominator '
    'real imag conjugate hex fromhex to_bytes from_bytes '
    'start stop step indices '
    'findall finditer fullmatch match search sub subn group groups groupdict '
    'span end expand lastindex lastgroup pos endpos pattern flags groupindex '
    'string regs '
    'from_iterable cache_clear cache_info cache_parameters hits misses '
    'maxsize currsize '
    'year month day hour minute second microsecond fold tzinfo days seconds '
    'microseconds resolution min max isoformat fromisoformat fromordinal '
    'fromisocalendar toordinal weekday isoweekday isocalendar strftime '
    'strptime ctime timetuple utctimetuple date time timetz combine '
    'total_seconds utcoffset dst tzname utc '
    'quantize normalize adjusted as_tuple compare compare_signal compare_total '
    'compare_total_mag copy_abs copy_negate copy_sign exp fma is_canonical '
    'is_finite is_infinite is_nan is_normal is_qnan is_signed is_snan '
    'is_subnormal is_zero ln log10 logb logical_and logical_invert logical_or '
    'logical_xor max_mag min_mag next_minus next_plus next_toward number_class '
    'remainder_near same_quantum scaleb shift sqrt to_eng_string '
    'to_integral to_integral_exact to_integral_value from_float prec rounding '
    'Emin Emax capitals clamp clear_flags clear_traps create_decimal '
    'create_decimal_from_float sign digits exponent'
).split())

ATTRIBUTES = METHODS.union(*MEMBERS.values(), {'format'})
FORBIDDEN = frozenset((
    'open exec eval globals locals vars dir getattr setattr delattr '
    'hasattr input breakpoint help memoryview super object type classmethod '
    'staticmethod property print exit quit copyright credits license'
).split())

NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return,
    ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.Expr,
    ast.If, ast.For, ast.While, ast.Break, ast.Continue, ast.Pass,
    ast.Name, ast.Load, ast.Store, ast.Del, ast.Delete, ast.Constant,
    ast.List, ast.Tuple, ast.Dict, ast.Set, ast.Subscript, ast.Slice,
    ast.IfExp, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare,
    ast.Call, ast.keyword, ast.Attribute, ast.ListComp, ast.SetComp,
    ast.DictComp, ast.GeneratorExp, ast.comprehension, ast.And, ast.Or,
    ast.Not, ast.UAdd, ast.USub, ast.Invert, ast.Add, ast.Sub, ast.Mult,
    ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.LShift, ast.RShift,
    ast.BitAnd, ast.BitOr, ast.BitXor, ast.MatMult, ast.Eq, ast.NotEq,
    ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot,
    ast.Import, ast.ImportFrom, ast.alias, ast.Lambda, ast.Starred,
    ast.JoinedStr, ast.FormattedValue, ast.Raise, ast.Try, ast.ExceptHandler,
    ast.Assert, ast.Yield, ast.YieldFrom, ast.Nonlocal, ast.Global,
    ast.With, ast.withitem, ast.Match, ast.match_case, ast.MatchValue,
    ast.MatchSingleton, ast.MatchSequence, ast.MatchMapping, ast.MatchStar,
    ast.MatchAs, ast.MatchOr,
)


def identifier(name):
    return isinstance(name, str) and '__' not in name and name not in FORBIDDEN


def validate(tree):
    if not any(
        isinstance(node, ast.FunctionDef) and node.name == 'solve'
        for node in tree.body
    ):
        return False
    for node in ast.walk(tree):
        if type(node) not in NODES:
            return False
        if isinstance(node, ast.FunctionDef):
            if not identifier(node.name) or getattr(node, 'type_params', ()):
                return False
        if isinstance(node, ast.Name) and not identifier(node.id):
            return False
        if isinstance(node, ast.arg) and not identifier(node.arg):
            return False
        if isinstance(node, ast.keyword) and node.arg is not None:
            if not identifier(node.arg):
                return False
        if isinstance(node, ast.Attribute):
            if not isinstance(node.ctx, ast.Load) or node.attr not in ATTRIBUTES:
                return False
            if node.attr.startswith('_') or '__' in node.attr:
                return False
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in MODULES or not identifier(alias.asname or alias.name):
                    return False
        if isinstance(node, ast.ImportFrom):
            if node.level or node.module not in MODULES:
                return False
            for alias in node.names:
                if alias.name not in MEMBERS[node.module]:
                    return False
                if not identifier(alias.asname or alias.name):
                    return False
        if isinstance(node, ast.ExceptHandler) and node.name is not None:
            if not identifier(node.name):
                return False
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            if not all(identifier(name) for name in node.names):
                return False
        if isinstance(node, (ast.MatchAs, ast.MatchStar)):
            if node.name is not None and not identifier(node.name):
                return False
        if isinstance(node, ast.MatchMapping):
            if node.rest is not None and not identifier(node.rest):
                return False
        if isinstance(node, ast.comprehension) and node.is_async:
            return False
        if isinstance(node, ast.Constant):
            if node.value is not Ellipsis and type(node.value) not in (
                str, bytes, int, float, complex, bool, type(None),
            ):
                return False
    return True


def json_value(value):
    kind = type(value)
    if kind is list:
        return all(json_value(item) for item in value)
    if kind is dict:
        return all(type(key) is str and json_value(item) for key, item in value.items())
    if kind is float:
        return math.isfinite(value)
    return kind in (str, int, bool, type(None))


def emit(data):
    view = memoryview(data)
    while view:
        view = view[os.write(1, view):]


def library_body(tree):
    # Imported functions never run the script entry point. No sys/json object
    # is supplied. Only unused, unaliased driver imports can disappear.
    if not tree.body or not isinstance(tree.body[-1], ast.If) or tree.body[-1].orelse:
        return
    test = tree.body[-1].test
    if not (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
            and test.left.id == '__name__' and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Eq)
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == '__main__'):
        return
    tree.body.pop()
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.Import) and len(n.names) == 1 and not n.names[0].asname
        and n.names[0].name in {'sys', 'json'} - used)]


def run(source, args):
    try:
        tree = ast.parse(source, filename='<solution>', mode='exec')
        future = False
        for index, node in enumerate(tree.body):
            if isinstance(node, ast.ImportFrom) and node.module == '__future__':
                if node.level or any(
                    alias.name != 'annotations' or alias.asname for alias in node.names
                ):
                    return b'rejected'
                if index and not (
                    index == 1 and isinstance(tree.body[0], ast.Expr)
                    and isinstance(tree.body[0].value, ast.Constant)
                    and isinstance(tree.body[0].value.value, str)
                ):
                    return b'syntax-error'
                future = True
        if future:
            tree.body = [
                node for node in tree.body
                if not (isinstance(node, ast.ImportFrom) and node.module == '__future__')
            ]
        compile(tree, "<solution>", "exec", dont_inherit=True)
        library_body(tree)
        if not validate(tree):
            return b'rejected'
        tree = ast.fix_missing_locations(GuardFormat().visit(tree))
        code = compile(
            tree, '<solution>', 'exec', flags=0x1000000 if future else 0,
            dont_inherit=True,
        )
    except (SyntaxError, ValueError, TypeError, OverflowError):
        return b'syntax-error'
    except RecursionError:
        return b'rejected'
    namespace = {'__builtins__': SAFE, '__guard_format': guard_format}
    namespace.update(vars(MODULES['typing']))
    exec(code, namespace)
    result = namespace['solve'](*args)
    try:
        if not json_value(result):
            return b'invalid-output'
        encoded = json.dumps(
            result, ensure_ascii=False, allow_nan=False, separators=(',', ':')
        ).encode('utf-8')
    except (ValueError, UnicodeError, RecursionError):
        return b'invalid-output'
    if len(encoded) > 1048576:
        return b'output-limit'
    return b'ok\n' + encoded


resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_CPU, (1, 2))
resource.setrlimit(resource.RLIMIT_AS, (96 * 1024 * 1024,) * 2)
source, args = json.loads(sys.stdin.buffer.read().decode('utf-8'))
os.close(0)
json.dumps({'ready': True}, ensure_ascii=False).encode('utf-8')
ast.parse('pass')
compile('pass', '<solution>', 'exec')
re.compile(r'(?P<word>\w+)', re.IGNORECASE).search('ready')
re.compile(r'\N{SPACE}')
datetime.date(2000, 1, 1).isoformat()
datetime.datetime.strptime('2000-01-01', '%Y-%m-%d')
datetime.date(2000, 1, 1).strftime('%Y-%m-%d')
decimal.Decimal('1.25').quantize(decimal.Decimal('0.1'))
typing.Optional[typing.List[int]]
unicodedata.normalize('NFC', 'ready')
sys.stdout = None
sys.stderr = None
restrict()
emit(b'READY\n')
try:
    response = run(source, args)
except Rejected:
    response = b'rejected'
except MemoryError:
    response = b'memory-limit'
except BaseException:
    response = b'guest-error'
emit(response)
os._exit(0)
"""


def _command() -> list[str]:
    python = Path("/usr/bin/python3").resolve(strict=True)
    if not re.fullmatch(r"python3\.\d+", python.name):
        raise RuntimeError("unsupported system Python layout")
    stdlib = Path("/usr/lib") / python.name
    arch = sysconfig.get_config_var("MULTIARCH")
    if not isinstance(arch, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", arch):
        raise RuntimeError("unsupported system library layout")
    libdir = Path("/usr/lib") / arch
    loaders = {
        "x86_64-linux-gnu": "/lib64/ld-linux-x86-64.so.2",
        "aarch64-linux-gnu": "/lib/ld-linux-aarch64.so.1",
    }
    if arch not in loaders:
        raise RuntimeError("unsupported sandbox architecture")
    loader = Path(loaders[arch])
    command = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--chdir",
        "/",
    ]
    mounts = [
        (python, Path("/usr/bin/python3")),
        (stdlib, stdlib),
        (loader.resolve(strict=True), loader),
    ]
    libraries = [
        "libc.so.6",
        "libm.so.6",
        "libz.so.1",
        "libexpat.so.1",
        "libffi.so.8",
        "libseccomp.so.2",
    ]
    for optional in (
        f"lib{python.name}.so.1.0",
        "libzstd.so.1",
        "libgcc_s.so.1",
        "libmpdec.so.3",
        "libmpdec.so.4",
    ):
        if (libdir / optional).is_file():
            libraries.append(optional)
    for name in libraries:
        mounts.append(((libdir / name).resolve(strict=True), Path("/lib") / arch / name))
    for source, destination in mounts:
        command.extend(("--ro-bind", str(source), str(destination)))
    command.extend(("--remount-ro", "/", "--", "/usr/bin/python3", "-I", "-S", "-c", _CHILD))
    return command


def _invoke(source: str, args: list[Any]) -> tuple[str, Any]:
    try:
        payload = json.dumps(
            [source, args], ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        process = subprocess.run(
            _command(),
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            cwd="/",
            close_fds=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        if (exc.stdout or b"").startswith(_READY):
            return "timeout", None
        raise RuntimeError("sandbox startup timed out") from exc
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, RecursionError) as exc:
        raise RuntimeError("sandbox invocation failed") from exc
    if not process.stdout.startswith(_READY):
        raise RuntimeError("sandbox failed before isolation was ready")
    if process.returncode in (-signal.SIGXCPU, 128 + signal.SIGXCPU):
        return "timeout", None
    if process.returncode != 0:
        return "terminated", None
    response = process.stdout[len(_READY) :]
    if response in {
        b"syntax-error",
        b"rejected",
        b"guest-error",
        b"memory-limit",
        b"invalid-output",
        b"output-limit",
    }:
        return response.decode("ascii"), None
    if not response.startswith(b"ok\n") or len(response) > _MAX_RESULT + 3:
        raise RuntimeError("invalid sandbox response")
    try:
        return "ok", json.loads(response[3:].decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise RuntimeError("invalid sandbox JSON") from exc


def _equal(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(
            _equal(left, right) for left, right in zip(actual, expected, strict=True)
        )
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            _equal(value, expected[key]) for key, value in actual.items()
        )
    if isinstance(actual, float) and not math.isfinite(actual):
        return False
    return bool(actual == expected)


def score(source: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Return binary loss, stopping at the first failure or unequal JSON value."""
    if not cases:
        raise ValueError("at least one case is required")
    observed: list[Any] = []
    for case in cases:
        if set(case) != {"args", "expected"} or not isinstance(case["args"], list):
            raise ValueError("invalid case")
        status, result = _invoke(source, case["args"])
        if status != "ok":
            return {"status": status, "score": 1, "observed": observed}
        observed.append(result)
        if not _equal(result, case["expected"]):
            return {"status": "mismatch", "score": 1, "observed": observed}
    return {"status": "ok", "score": 0, "observed": observed}
