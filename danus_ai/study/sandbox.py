"""Score one isolated Python function invocation per hidden input."""

from __future__ import annotations

import json
import math
import re
import subprocess
import sysconfig
from pathlib import Path
from typing import Any

_READY = b"READY\n"
_TIMEOUT = 4.0
_MAX_RESULT = 1 << 20

# This program is constant. Guest text and the current arguments travel only on stdin.
_CHILD = r"""
import ast
import ctypes
import json
import math
import os
import resource
import sys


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
    ctx = lib.seccomp_init(0x80000000)  # SCMP_ACT_KILL_PROCESS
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
        # CPython may look up a source line when reporting a SyntaxError.
        # Refuse the lookup with EPERM; never grant access to a file.
        for name in (b'openat', b'newfstatat', b'statx'):
            number = lib.seccomp_syscall_resolve_name(name)
            if number >= 0 and lib.seccomp_rule_add(ctx, 0x00050001, number, 0) != 0:
                raise RuntimeError('seccomp deny')
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError('seccomp_load')
    finally:
        lib.seccomp_release(ctx)


SAFE = {
    f.__name__: f for f in (
        abs, all, any, bool, chr, dict, divmod, enumerate, filter, float, int,
        len, list, map, max, min, ord, pow, range, reversed, round, set,
        sorted, str, sum, tuple, zip,
    )
}
METHODS = frozenset((
    'append clear copy count extend index insert pop remove reverse sort '
    'get items keys popitem setdefault update values '
    'capitalize casefold center endswith expandtabs find isalnum isalpha '
    'isascii isdecimal isdigit isidentifier islower isnumeric isspace '
    'istitle isupper join lower lstrip partition removeprefix removesuffix '
    'replace rfind rindex rjust ljust rpartition rsplit rstrip split '
    'splitlines startswith strip swapcase title upper zfill '
    'add discard difference intersection union issubset issuperset '
    'isdisjoint symmetric_difference'
).split())
NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return,
    ast.Assign, ast.AugAssign, ast.Expr, ast.If, ast.For, ast.While,
    ast.Break, ast.Continue, ast.Pass, ast.Name, ast.Load, ast.Store,
    ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set, ast.Subscript,
    ast.Slice, ast.IfExp, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare,
    ast.Call, ast.keyword, ast.Attribute, ast.ListComp, ast.SetComp,
    ast.DictComp, ast.GeneratorExp, ast.comprehension, ast.And, ast.Or,
    ast.Not, ast.UAdd, ast.USub, ast.Invert, ast.Add, ast.Sub, ast.Mult,
    ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.LShift, ast.RShift,
    ast.BitAnd, ast.BitOr, ast.BitXor, ast.Eq, ast.NotEq, ast.Lt, ast.LtE,
    ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot,
)


def identifier(name):
    return not name.startswith('_') and '__' not in name


def validate(tree):
    if len(tree.body) != 1 or type(tree.body[0]) is not ast.FunctionDef:
        return False
    fn = tree.body[0]
    args = fn.args
    if (fn.name != 'solve' or fn.decorator_list or fn.returns is not None
            or getattr(fn, 'type_params', ()) or args.defaults or args.kw_defaults
            or args.kwonlyargs or args.kwarg or args.vararg):
        return False
    methods = set()
    for node in ast.walk(tree):
        if type(node) not in NODES:
            return False
        if isinstance(node, ast.FunctionDef) and node is not fn:
            return False
        if isinstance(node, ast.arg):
            if (not identifier(node.arg) or node.annotation is not None
                    or node.arg in SAFE or node.arg == 'solve'):
                return False
        if isinstance(node, ast.Name):
            if not identifier(node.id):
                return False
            if isinstance(node.ctx, ast.Store) and (node.id in SAFE or node.id == 'solve'):
                return False
        if isinstance(node, ast.Constant):
            if type(node.value) not in (str, int, float, bool, type(None)):
                return False
        if isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Name):
                if target.id not in SAFE and target.id != 'solve':
                    return False
            elif isinstance(target, ast.Attribute) and target.attr in METHODS:
                methods.add(target)
            else:
                return False
        if isinstance(node, ast.Attribute) and node not in methods:
            return False
        if isinstance(node, ast.keyword) and (not node.arg or not identifier(node.arg)):
            return False
        if isinstance(node, ast.comprehension) and node.is_async:
            return False
    return True


def json_value(value):
    kind = type(value)
    if kind is list:
        return all(json_value(item) for item in value)
    if kind is dict:
        return all(type(k) is str and json_value(v) for k, v in value.items())
    if kind is float:
        return math.isfinite(value)
    return kind in (str, int, bool, type(None))


def emit(data):
    view = memoryview(data)
    while view:
        view = view[os.write(1, view):]


def run(source, args):
    try:
        tree = ast.parse(source, filename='<solution>', mode='exec')
        if not validate(tree):
            return b'rejected'
        code = compile(tree, '<solution>', 'exec', dont_inherit=True)
    except (SyntaxError, ValueError, TypeError, OverflowError, RecursionError):
        return b'rejected'
    namespace = {'__builtins__': SAFE}
    exec(code, namespace)
    result = namespace['solve'](*args)
    if not json_value(result):
        return b'invalid-output'
    encoded = json.dumps(
        result, ensure_ascii=False, allow_nan=False, separators=(',', ':')
    ).encode('utf-8')
    if len(encoded) > 1048576:
        return b'output-limit'
    return b'ok\n' + encoded


resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_CPU, (1, 1))
resource.setrlimit(resource.RLIMIT_AS, (96 * 1024 * 1024,) * 2)
source, args = json.loads(sys.stdin.buffer.read().decode('utf-8'))
os.close(0)
# Initialize codecs and the parser before denying all filesystem access.
json.dumps({'ready': True}, ensure_ascii=False).encode('utf-8')
ast.parse('pass')
restrict()
emit(b'READY\n')
try:
    response = run(source, args)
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
    for optional in (f"lib{python.name}.so.1.0", "libzstd.so.1", "libgcc_s.so.1"):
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
    if process.returncode != 0:
        return "terminated", None
    response = process.stdout[len(_READY) :]
    if response in {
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
