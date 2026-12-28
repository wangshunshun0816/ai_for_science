import pytest

from danus_ai.study.plan import digest, encode, make_plan


def test_default_and_locked_protocol() -> None:
    text = "比较先列验收要点和直接编码的首次失败率"
    plan = make_plan(text)
    assert plan == make_plan(text)
    assert plan["text"] == text
    assert plan["limit"] == 12000 and plan["model"] == "stub-v1"
    protocol = plan["protocol"]
    assert protocol["uncertainty"] == "paired95"
    assert protocol["direction"] == "min" and protocol["mid"] == "0.05"
    assert protocol["min_units"] == 4 and protocol["rule"] == "interval"
    assert digest(encode(plan)) == digest(encode(make_plan(text)))


@pytest.mark.parametrize("count", range(6, 11))
def test_units(count: int) -> None:
    plan = make_plan(f"比较先列验收要点和直接编码的首次失败率，{count}个任务")
    units = plan["units"]
    operations = "square double negate absolute increment decrement cube triple zero identity"
    assert [u["op"] for u in units] == operations.split()[:count]
    assert [u["id"] for u in units] == [f"u{i}" for i in range(count)]
    assert [u["split"] for u in units] == ["development"] * 2 + ["final"] * (count - 2)
    assert all("solve(x)" in u["spec"] and "整数" in u["spec"] for u in units)
    assert plan["limit"] == count * 2000


@pytest.mark.parametrize(
    "text",
    [
        "",
        "天气预报",
        "比较先列验收要点和直接编码的首次失败率，5个任务",
        "比较先列验收要点和直接编码的首次失败率，11个任务",
        "比较先列验收要点和直接编码的首次失败率，6个任务，8个任务",
        "比较先列验收要点和直接编码的首次失败率和耗时，6个任务",
        "比较先列验收要点和直接编码的首次失败率，6个任务，使用真实模型",
    ],
)
def test_reject_unsupported(text: str) -> None:
    with pytest.raises(ValueError):
        make_plan(text)
