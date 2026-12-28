from pathlib import Path

import pytest

from danus_ai.study.manifest import load
from danus_ai.study.plan import digest, encode


@pytest.mark.parametrize("topic", ["checklist", "wording"])
def test_examples(topic: str) -> None:
    root = Path(__file__).resolve().parents[2] / "examples" / topic
    path = root / "study.json"
    sha = (root / "lock.sha256").read_text().strip()
    p, h, r = load(path, sha)
    assert p["scoring"] in ("exact-json-first-failure", "exact-json-failure-share")
    assert digest(encode(p)) == digest(encode(load(path, sha)[0]))
    assert set(h) == set(r) == {u["id"] for u in p["units"]}
    with pytest.raises(ValueError):
        load(path, "0" * 64)
