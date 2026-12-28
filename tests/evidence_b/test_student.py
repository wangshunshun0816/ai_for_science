from fractions import Fraction
from random import Random

import pytest

from danus_ai.evidence.gate import _conclude, _critical


@pytest.mark.parametrize(
    ("df", "expected"),
    [
        (1, 12.7062047364),
        (3, 3.1824463053),
        (5, 2.5705818356),
        (9, 2.2621571629),
        (19, 2.0930240544),
        (30, 2.0422724563),
        (100, 1.9839715184),
        (1000, 1.9623390808),
    ],
)
def test_quantiles(df: int, expected: float) -> None:
    assert float(_critical(df)) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize("n", [2, 4, 6, 10])
def test_zero_mean_normal_pairs(n: int) -> None:
    rng = Random(17000 + n)
    count = 0
    trials = 20000
    for _ in range(trials):
        values = [Fraction(round(rng.gauss(0, 1) * 10**7), 10**7) for _ in range(n)]
        decision, _ = _conclude({"mid": "0", "min_units": n}, values, "candidate")
        count += decision == "effective"
    print(n, count, trials, count / trials)
    assert 0.020 <= count / trials <= 0.030
