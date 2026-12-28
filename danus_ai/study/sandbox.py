"""Score Python solutions in fresh, resource-limited, isolated interpreters."""

from __future__ import annotations

import json
import math
import os
import re
import selectors
import signal
import subprocess
import sysconfig
import time
from pathlib import Path
from typing import Any

_READY = b"READY\n"
_TIMEOUT = 4.0
_MAX_RESULT = 1 << 20

_CHILD = r"""
import __future__
import array, calendar, cmath, contextlib, difflib, graphlib, inspect, numbers
import queue, pprint, struct, base64, binascii, zlib, textwrap, traceback, weakref
import pathlib
import socket
import subprocess
import statistics
import dataclasses
import string
import operator
import fractions
import copy
import random
import io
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


def run(source, args):
    # Ordinary non-main module semantics. No filesystem import search after setup.
    try:
        code = compile(source, '<solution>', 'exec', dont_inherit=True)
    except (SyntaxError, ValueError, OverflowError):
        return b'syntax-error'
    module = types.ModuleType('solution')
    # Keep v1's typing prelude for bare annotations on pre-3.14 interpreters.
    # Preserve module identity; never copy typing's own module metadata.
    for name in typing.__all__:
        module.__dict__.setdefault(name, getattr(typing, name))
    module.__file__ = '<solution>'
    sys.modules[module.__name__] = module
    exec(code, module.__dict__)
    result = module.solve(*args)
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
sys.path.clear()
compile('pass', '<solution>', 'exec')
re.compile(r'(?P<word>\w+)', re.IGNORECASE).search('ready')
re.compile(r'\N{SPACE}')
datetime.date(2000, 1, 1).isoformat()
datetime.datetime.strptime('2000-01-01', '%Y-%m-%d')
datetime.date(2000, 1, 1).strftime('%Y-%m-%d')
decimal.Decimal('1.25').quantize(decimal.Decimal('0.1'))
typing.Optional[typing.List[int]]
unicodedata.normalize('NFC', 'ready')
sys.stdout = io.StringIO()
sys.stderr = None
restrict()
emit(b'READY\n')
try:
    response = run(source, args)
except ImportError:
    response = b'unsupported'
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


def _exchange(process: subprocess.Popen[bytes], data: bytes) -> bytes | None:
    """Bound host memory even when guest code writes directly to descriptor 1."""
    deadline = time.monotonic() + _TIMEOUT
    buf = bytearray()
    assert process.stdin and process.stdout
    with selectors.DefaultSelector() as sel:
        sel.register(process.stdin, selectors.EVENT_WRITE)
        sel.register(process.stdout, selectors.EVENT_READ)
        pos = 0
        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0 or not (ready := sel.select(left)):
                if buf.startswith(_READY):
                    return None
                raise RuntimeError("sandbox startup timed out")
            for key, _ in ready:
                if key.fileobj is process.stdin:
                    pos += os.write(key.fd, data[pos : pos + 4096])
                    if pos == len(data):
                        sel.unregister(process.stdin)
                        process.stdin.close()
                else:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(process.stdout)
                        continue
                    buf.extend(chunk)
                    if len(buf) > _MAX_RESULT + len(_READY) + 3:
                        if not buf.startswith(_READY):
                            raise RuntimeError("invalid sandbox startup")
                        process.kill()
                        process.wait()
                        return _READY + b"output-limit"
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            if buf.startswith(_READY):
                return None
            raise RuntimeError("sandbox startup timed out") from exc
    return bytes(buf)


def _invoke(source: str, args: list[Any]) -> tuple[str, Any]:
    try:
        payload = json.dumps(
            [source, args], ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        with subprocess.Popen(
            _command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            cwd="/",
            close_fds=True,
        ) as process:
            try:
                output = _exchange(process, payload)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            if output is None:
                return "timeout", None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, RecursionError) as exc:
        raise RuntimeError("sandbox invocation failed") from exc
    if not output.startswith(_READY):
        raise RuntimeError("sandbox failed before isolation was ready")
    if process.returncode in (-signal.SIGXCPU, 128 + signal.SIGXCPU):
        return "timeout", None
    if output == _READY + b"output-limit":
        return "output-limit", None
    if process.returncode != 0:
        return "terminated", None
    response = output[len(_READY) :]
    if response in {
        b"syntax-error",
        b"unsupported",
        b"guest-error",
        b"memory-limit",
        b"invalid-output",
        b"output-limit",
    }:
        return response.decode("ascii"), None
    if not response.startswith(b"ok\n") or len(response) > _MAX_RESULT + 3:
        return "terminated", None
    try:
        return "ok", json.loads(response[3:].decode("utf-8"))
    except (ValueError, RecursionError):
        return "terminated", None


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
