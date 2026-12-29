import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from danus_ai.study.order import extract, grade, schedule


def test_formats() -> None:
    code = "def solve(x): return x"
    block = f"before\n```python\n{code}\n```\nafter"
    case = [{"args": [3], "expected": 3}]
    assert extract(code) == code
    assert grade(block, case)["score"] == 0
    assert grade(block + "\n" + block, case)["category"] == "format"
    assert grade("def solve(:", case)["category"] == "syntax"
    assert grade("def solve(x): return 1", case)["category"] == "logic"
    assert grade("import absent_test_module_xyz\ndef solve(x):return x", case)["score"] is None
    assert grade(code, case, "truncated")["score"] == 1
    assert grade(code, case, "provider_error")["score"] is None
    assert grade("", case)["category"] == "format"


def test_balance() -> None:
    ids = [str(i) for i in range(60)]
    a = schedule(ids, 19, "paired")["order"]
    assert sum(arm == "candidate" for _, arm in a[::2]) == 30
    assert a == schedule(ids[::-1], 19, "paired")["order"]
    assert a != schedule(ids, 20, "paired")["order"]
    with pytest.raises(ValueError):
        schedule(ids[:3], 19, "paired")


@pytest.mark.skipif(os.getenv("DANUS_P13_TEST") != "1", reason="WSL only")
@pytest.mark.parametrize(
    "stage,bad", [("paired", False), ("calibration", False), ("calibration", True)]
)
def test_cli(request: pytest.FixtureRequest, stage: str, bad: bool) -> None:
    temp = tempfile.TemporaryDirectory(dir=Path.home())
    request.addfinalizer(temp.cleanup)
    tmp_path = Path(temp.name)
    plan = json.loads(Path("examples/checklist/study.json").read_bytes())
    ids = ["u1", "u2"]
    plan["units"] = [{"id": u, "spec": "identity " + u, "split": "final"} for u in ids]
    plan["execution"] = schedule(ids, 41, stage)
    arms = ["baseline"] if stage == "calibration" else ["baseline", "candidate"]
    raw = "answer\n```python\ndef solve(x):return x\n```"
    if bad:
        raw = "import absent_test_module_xyz\ndef solve(x):return x"

    def write(name: str, data: object) -> str:
        b = json.dumps(data).encode()
        (tmp_path / name).write_bytes(b)
        return hashlib.sha256(b).hexdigest()

    plan["private_sha256"] = write("private.json", {u: [{"args": [2], "expected": 2}] for u in ids})
    plan["replies_sha256"] = write("replies.json", {u: dict.fromkeys(arms, raw) for u in ids})
    path = tmp_path / "manifest.json"

    def run(flag: bool) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "danus_ai.bootstrap",
                *(["--calibrate"] if flag else []),
                str(path),
                write(path.name, plan),
            ],
            env=dict(os.environ, HOME=str(tmp_path)),
            text=True,
            capture_output=True,
            timeout=25,
        )

    flag = stage == "calibration"
    assert run(not flag).returncode != 0
    first = run(flag)
    assert first.returncode == 0, first.stderr
    result = json.loads(first.stdout)
    assert result["status"] == ("paused" if bad else "calibration_only" if flag else "reported")
    assert ("report" in result) == (not flag)
    assert result["audit"]["order_verified"] == (not bad)
    assert result["audit"]["unsupported"] == int(bad)
    assert first.stderr.count("checkpoint=") == (1 if bad else len(arms) * 2)
    again = run(flag)
    assert again.stdout == first.stdout and "checkpoint=" not in again.stderr
    plan["execution"]["order"].reverse()
    assert run(flag).returncode != 0
