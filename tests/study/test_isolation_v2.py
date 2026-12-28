"""Only current arguments enter the child. Exercise the OS boundary, not syntax."""

import pytest

from danus_ai.study.order import grade
from danus_ai.study.sandbox import score


def test_library_features() -> None:
    for source in [
        "from math import *\nfrom re import purge\ndef solve(): purge();return int(sqrt(9))",
        "import os, pathlib, socket\ndef solve(): return 3",
        "class State: pass\ndef solve():\n s=State();s._value=3;return getattr(s,'_value')",
        "def solve(): return eval('1+2')",
    ]:
        assert grade(source, [{"args": [], "expected": 3}])["score"] == 0
    assert (
        grade(
            "import no_such_sandbox_module_xyz\ndef solve(): return 3",
            [{"args": [], "expected": 3}],
        )["score"]
        is None
    )


@pytest.mark.parametrize(
    "op",
    [
        "open('/usr/bin/python3','rb')",
        "open('/test-file','wb')",
        "__import__('os').open('/usr/bin/python3',0)",
        "__import__('pathlib').Path('/usr/bin/python3').read_bytes()",
        "open('/proc/self/environ','rb')",
        "open('/private.json','rb')",
        "__import__('socket').socket()",
        "__import__('os').fork()",
        "__import__('subprocess').run(['/usr/bin/python3','-V'])",
        "__import__('os').execv('/usr/bin/python3',['python3','-V'])",
    ],
)
def test_os_boundary(op: str) -> None:
    result = score(f"def solve():\n {op}\n return True", [{"args": [], "expected": True}])
    assert result["status"] in {"guest-error", "terminated"}
    assert result["observed"] == []


def test_output_bound() -> None:
    assert (
        score(
            "import os\ndef solve():\n while True: os.write(1,b'x'*65536)",
            [{"args": [], "expected": 1}],
        )["status"]
        == "output-limit"
    )
