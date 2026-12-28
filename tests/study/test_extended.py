"""Exercise complete Python solutions and mutations through the isolated scorer."""

from __future__ import annotations

from dataclasses import dataclass
from textwrap import dedent
from typing import Any

import pytest

from danus_ai.study.sandbox import score


@dataclass(frozen=True)
class Example:
    name: str
    source: str
    args: list[Any]
    expected: Any
    original: str
    mutation: str
    wrong: Any


EXAMPLES = [
    Example(
        "annotated-filter",
        """
        def solve(values: List[int]) -> List[int]:
            return [value * value for value in values if value % 2 == 0]
        """,
        [[1, 2, 3, 4]],
        [4, 16],
        "== 0",
        "== 1",
        [1, 9],
    ),
    Example(
        "optional-lookup",
        """
        from typing import Dict, Optional

        def solve(table: Dict[str, int], key: str) -> Optional[int]:
            return table.get(key)
        """,
        [{"a": 7}, "missing"],
        None,
        "table.get(key)",
        "table.get(key, 0)",
        0,
    ),
    Example(
        "auxiliary-recursion",
        """
        def factorial(number: int) -> int:
            if number <= 1:
                return 1
            return number * factorial(number - 1)

        def solve(number: int) -> int:
            return factorial(number)
        """,
        [5],
        120,
        "number * factorial",
        "number + factorial",
        15,
    ),
    Example(
        "closure",
        """
        def solve(values, offset):
            def adjust(value):
                return value + offset
            return list(map(adjust, values))
        """,
        [[2, 5], 3],
        [5, 8],
        "value + offset",
        "value - offset",
        [-1, 2],
    ),
    Example(
        "lambda-sort",
        """
        def solve(words):
            return sorted(words, key=lambda word: (len(word), word))
        """,
        [["pear", "kiwi", "a", "bee"]],
        ["a", "bee", "kiwi", "pear"],
        "len(word)",
        "-len(word)",
        ["kiwi", "pear", "bee", "a"],
    ),
    Example(
        "formatted-string",
        """
        def solve(name, number):
            return f'{name.strip().title()}: {number:04d}'
        """,
        ["  ada  ", 7],
        "Ada: 0007",
        "04d",
        "02d",
        "Ada: 07",
    ),
    Example(
        "exception-fallback",
        """
        def solve(text):
            try:
                number = int(text)
                if number < 0:
                    raise ValueError('negative')
                return number
            except ValueError:
                return 0
        """,
        ["-8"],
        0,
        "number < 0",
        "number > 0",
        -8,
    ),
    Example(
        "isinstance-filter",
        """
        def solve(items):
            return [item for item in items if isinstance(item, (int, float))
                    and not isinstance(item, bool)]
        """,
        [[True, 4, "5", 1.5]],
        [4, 1.5],
        "and not isinstance",
        "and isinstance",
        [True],
    ),
    Example(
        "extended-unpacking",
        """
        def solve(values):
            first, *middle, last = values
            return [last, *middle, first]
        """,
        [[1, 2, 3, 4]],
        [4, 2, 3, 1],
        "[last, *middle, first]",
        "[first, *middle, last]",
        [1, 2, 3, 4],
    ),
    Example(
        "dictionary-comprehension",
        """
        def solve(words):
            return {word: len(word) for word in words if word}
        """,
        [["", "cat", "doggy"]],
        {"cat": 3, "doggy": 5},
        "if word",
        "if not word",
        {"": 0},
    ),
    Example(
        "set-comprehension",
        """
        def solve(words):
            unique = {word.casefold() for word in words}
            return sorted(unique)
        """,
        [["Blue", "BLUE", "Red"]],
        ["blue", "red"],
        "word.casefold()",
        "word.upper()",
        ["BLUE", "RED"],
    ),
    Example(
        "regex-compiled-groups",
        r"""
        import re

        def solve(text):
            pattern = re.compile(r'(?P<key>[a-z]+)=(?P<value>\d+)', re.I)
            return {match.group('key'): int(match.group('value'))
                    for match in pattern.finditer(text)}
        """,
        ["Foo=12 bar=7"],
        {"Foo": 12, "bar": 7},
        "re.I",
        "re.NOFLAG",
        {"oo": 12, "bar": 7},
    ),
    Example(
        "regex-substitution",
        r"""
        from re import sub

        def solve(text):
            return sub(r'\s+', '-', text.strip().lower())
        """,
        ["  A   B C  "],
        "a-b-c",
        "'-'",
        "'_'",
        "a_b_c",
    ),
    Example(
        "math-distance",
        """
        import math as maths

        def solve(point):
            horizontal, vertical = point
            return maths.hypot(horizontal, vertical)
        """,
        [[3, 4]],
        5.0,
        "maths.hypot(horizontal, vertical)",
        "float(horizontal + vertical)",
        7.0,
    ),
    Example(
        "math-combinations",
        """
        def solve(total, chosen):
            from math import comb
            return comb(total, chosen)
        """,
        [6, 2],
        15,
        "comb(total, chosen)",
        "comb(total - 1, chosen)",
        10,
    ),
    Example(
        "counter-ranking",
        """
        from collections import Counter

        def solve(words):
            counts = Counter(words)
            return [word for word, _ in counts.most_common(2)]
        """,
        [["b", "a", "b", "c", "a", "b"]],
        ["b", "a"],
        "most_common(2)",
        "most_common(1)",
        ["b"],
    ),
    Example(
        "defaultdict-grouping",
        """
        import collections

        def solve(words):
            groups = collections.defaultdict(list)
            for word in words:
                groups[word[0]].append(word)
            return dict(groups)
        """,
        [["ant", "ape", "bee"]],
        {"a": ["ant", "ape"], "b": ["bee"]},
        "word[0]",
        "word[-1]",
        {"t": ["ant"], "e": ["ape", "bee"]},
    ),
    Example(
        "deque-rotation",
        """
        from collections import deque

        def solve(values, distance):
            queue = deque(values)
            queue.rotate(distance)
            return list(queue)
        """,
        [[1, 2, 3, 4], 1],
        [4, 1, 2, 3],
        "rotate(distance)",
        "rotate(-distance)",
        [2, 3, 4, 1],
    ),
    Example(
        "itertools-prefix-sums",
        """
        from itertools import accumulate

        def solve(numbers):
            return list(accumulate(numbers))
        """,
        [[2, -1, 5]],
        [2, 1, 6],
        "accumulate(numbers)",
        "accumulate(numbers, max)",
        [2, 2, 5],
    ),
    Example(
        "itertools-flatten",
        """
        import itertools as it

        def solve(rows):
            return list(it.chain.from_iterable(rows))
        """,
        [[[1, 2], [], [3, 4]]],
        [1, 2, 3, 4],
        "from_iterable(rows)",
        "from_iterable(reversed(rows))",
        [3, 4, 1, 2],
    ),
    Example(
        "itertools-pairs",
        """
        from itertools import combinations

        def solve(values):
            return [left + right for left, right in combinations(values, 2)]
        """,
        [[1, 2, 4]],
        [3, 5, 6],
        "left + right",
        "left * right",
        [2, 4, 8],
    ),
    Example(
        "functools-reduction",
        """
        import functools

        def solve(numbers):
            return functools.reduce(lambda left, right: left * right, numbers, 1)
        """,
        [[2, 3, 4]],
        24,
        "left * right",
        "left + right",
        10,
    ),
    Example(
        "memoized-recursion",
        """
        from functools import lru_cache

        @lru_cache(maxsize=None)
        def fib(number):
            if number < 2:
                return number
            return fib(number - 1) + fib(number - 2)

        def solve(number):
            return fib(number)
        """,
        [10],
        55,
        "return fib(number)\n",
        "return fib(number - 1)\n",
        34,
    ),
    Example(
        "date-arithmetic",
        """
        import datetime

        def solve(year, month, day):
            current = datetime.date(year, month, day)
            tomorrow = current + datetime.timedelta(days=1)
            return tomorrow.isoformat()
        """,
        [2024, 2, 28],
        "2024-02-29",
        "days=1",
        "days=2",
        "2024-03-01",
    ),
    Example(
        "iso-date-weekday",
        """
        from datetime import date

        def solve(text):
            parsed = date.fromisoformat(text)
            return parsed.weekday()
        """,
        ["2024-01-01"],
        0,
        "parsed.weekday()",
        "parsed.isoweekday()",
        1,
    ),
    Example(
        "datetime-parsing",
        """
        from datetime import datetime

        def solve(text):
            parsed = datetime.strptime(text, '%Y-%m-%d')
            return [parsed.year, parsed.month, parsed.day]
        """,
        ["2025-07-18"],
        [2025, 7, 18],
        "parsed.month, parsed.day",
        "parsed.day, parsed.month",
        [2025, 18, 7],
    ),
    Example(
        "decimal-rounding",
        """
        from decimal import Decimal, ROUND_HALF_UP, ROUND_HALF_EVEN

        def solve(text):
            amount = Decimal(text)
            return str(amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
        """,
        ["2.345"],
        "2.35",
        "rounding=ROUND_HALF_UP",
        "rounding=ROUND_HALF_EVEN",
        "2.34",
    ),
    Example(
        "decimal-exact-sum",
        """
        import decimal

        def solve(values):
            amounts = map(decimal.Decimal, values)
            return str(sum(amounts, decimal.Decimal('0.00')))
        """,
        [["0.10", "0.20", "1.05"]],
        "1.35",
        "Decimal('0.00')",
        "Decimal('1.00')",
        "2.35",
    ),
    Example(
        "heap-smallest",
        """
        import heapq

        def solve(numbers, amount):
            heapq.heapify(numbers)
            return [heapq.heappop(numbers) for _ in range(amount)]
        """,
        [[9, 4, 7, 1, 3], 3],
        [1, 3, 4],
        "range(amount)",
        "range(amount - 1)",
        [1, 3],
    ),
    Example(
        "heap-ranking",
        """
        from heapq import nlargest

        def solve(words):
            return nlargest(2, words, key=len)
        """,
        [["a", "pear", "banana", "fig"]],
        ["banana", "pear"],
        "key=len",
        "key=lambda word: -len(word)",
        ["a", "fig"],
    ),
    Example(
        "bisect-duplicates",
        """
        from bisect import bisect_left, bisect_right

        def solve(values, target):
            low = bisect_left(values, target)
            high = bisect_right(values, target)
            return high - low
        """,
        [[1, 2, 2, 2, 4], 2],
        3,
        "high - low",
        "high - low + 1",
        4,
    ),
    Example(
        "bisect-insertion",
        """
        import bisect

        def solve(values, target):
            bisect.insort(values, target)
            return values
        """,
        [[1, 3, 5], 4],
        [1, 3, 4, 5],
        "insort(values, target)",
        "insort(values, -target)",
        [-4, 1, 3, 5],
    ),
    Example(
        "generator-helper",
        """
        def positives(values):
            for value in values:
                if value > 0:
                    yield value

        def solve(values):
            return sum(positives(values))
        """,
        [[-4, 0, 2, 8]],
        10,
        "value > 0",
        "value < 0",
        -4,
    ),
    Example(
        "keyword-and-variadic-arguments",
        """
        def combine(*values, scale=1):
            return sum(values) * scale

        def solve(values, options):
            return combine(*values, **options)
        """,
        [[2, 3, 4], {"scale": 3}],
        27,
        "sum(values) * scale",
        "sum(values) + scale",
        12,
    ),
    Example(
        "future-annotations",
        """
        from __future__ import annotations
        import typing as t

        def solve(values: t.List[int]) -> t.Dict[str, int]:
            result: dict[str, int] = {'count': len(values)}
            return result
        """,
        [[10, 20, 30]],
        {"count": 3},
        "len(values)",
        "sum(values)",
        {"count": 60},
    ),
    Example(
        "running-total-nonlocal",
        """
        def solve(numbers):
            total = 0
            def add(value):
                nonlocal total
                total += value
                return total
            return [add(value) for value in numbers]
        """,
        [[3, 5, -2]],
        [3, 8, 6],
        "total += value",
        "total -= value",
        [-3, -8, -6],
    ),
    Example(
        "matrix-transpose",
        """
        def solve(rows):
            return [list(column) for column in zip(*rows)]
        """,
        [[[1, 2, 3], [4, 5, 6]]],
        [[1, 4], [2, 5], [3, 6]],
        "list(column)",
        "list(reversed(column))",
        [[4, 1], [5, 2], [6, 3]],
    ),
    Example(
        "walrus-expression",
        """
        def solve(words):
            return [clean for word in words if (clean := word.strip())]
        """,
        [["  cat ", "  ", "dog  "]],
        ["cat", "dog"],
        "word.strip()",
        "word.lstrip()",
        ["cat ", "dog  "],
    ),
    Example(
        "loop-else",
        """
        def solve(number):
            if number < 2:
                return False
            for divisor in range(2, number):
                if number % divisor == 0:
                    break
            else:
                return True
            return False
        """,
        [13],
        True,
        "number % divisor == 0",
        "number % divisor != 0",
        False,
    ),
    Example(
        "slice-palindrome",
        """
        def solve(text):
            letters = ''.join(char.lower() for char in text if char.isalnum())
            return letters == letters[::-1]
        """,
        ["A man, a plan, a canal: Panama!"],
        True,
        "letters[::-1]",
        "letters[:-1]",
        False,
    ),
]


@pytest.mark.parametrize("example", EXAMPLES, ids=[example.name for example in EXAMPLES])
def test_solution_and_mutation(example: Example) -> None:
    source = dedent(example.source)
    assert source.count(example.original) == 1
    mutation = source.replace(example.original, example.mutation, 1)
    cases = [{"args": example.args, "expected": example.expected}]
    assert score(source, cases) == {
        "status": "ok",
        "score": 0,
        "observed": [example.expected],
    }
    assert score(mutation, cases) == {
        "status": "mismatch",
        "score": 1,
        "observed": [example.wrong],
    }


@pytest.mark.parametrize(
    ("source", "status"),
    [
        ("def solve(value)\n    return value", "syntax-error"),
        ("def solve(value):\n    return (value + )", "syntax-error"),
        ("def other(value):\n    return value", "rejected"),
        ("import os\ndef solve(value):\n    return value", "rejected"),
        ("import socket\ndef solve(value):\n    return value", "rejected"),
        ("import pathlib\ndef solve(value):\n    return value", "rejected"),
        ("from math import *\ndef solve(value):\n    return value", "rejected"),
        ("from . import math\ndef solve(value):\n    return value", "rejected"),
        ("from re import purge\ndef solve(value):\n    return value", "rejected"),
        ("def solve(value):\n    return value.__class__", "rejected"),
        ("def solve(value):\n    return globals()", "rejected"),
        ("def solve(value):\n    return open(value)", "rejected"),
        ("def solve(value):\n    return eval(value)", "rejected"),
        ("def solve(value):\n    return getattr(value, 'name')", "rejected"),
        ("def solve(value):\n    return value.format()", "rejected"),
        ("def solve(value):\n    return value.unknown_method()", "rejected"),
        ("def solve(value):\n    return 1 // 0", "guest-error"),
        ("def solve(value):\n    raise ValueError('bad input')", "guest-error"),
        ("def solve(value):\n    return {value}", "invalid-output"),
        ("def solve(value):\n    return (value,)", "invalid-output"),
        ("def solve(value):\n    return float('nan')", "invalid-output"),
        ("def solve(value):\n    return {1: value}", "invalid-output"),
        ("def solve(value):\n    return 'x' * 1048577", "output-limit"),
    ],
)
def test_failure_classification(source: str, status: str) -> None:
    result = score(source, [{"args": [1], "expected": 1}])
    assert result == {"status": status, "score": 1, "observed": []}


def test_fresh_interpreter_per_case() -> None:
    source = dedent(
        """
        history = []

        def solve(value):
            history.append(value)
            return history
        """
    )
    cases = [
        {"args": [3], "expected": [3]},
        {"args": [7], "expected": [7]},
    ]
    assert score(source, cases) == {
        "status": "ok",
        "score": 0,
        "observed": [[3], [7]],
    }


def test_mismatch_stops_before_later_cases() -> None:
    source = "def solve(value):\n    return 12 // value"
    cases = [
        {"args": [3], "expected": 4},
        {"args": [4], "expected": 9},
        {"args": [0], "expected": 0},
    ]
    assert score(source, cases) == {
        "status": "mismatch",
        "score": 1,
        "observed": [4, 3],
    }


def test_guest_error_preserves_previous_observations() -> None:
    source = "def solve(value):\n    return 12 // value"
    cases = [
        {"args": [3], "expected": 4},
        {"args": [0], "expected": 0},
    ]
    assert score(source, cases) == {
        "status": "guest-error",
        "score": 1,
        "observed": [4],
    }


def test_json_types_are_distinct() -> None:
    source = "def solve(value):\n    return value"
    result = score(source, [{"args": [[True]], "expected": [1]}])
    assert result["status"] == "mismatch"
    assert result["score"] == 1
    assert result["observed"][0][0] is True


def test_cpu_limit() -> None:
    source = "def solve():\n    while True:\n        pass"
    from danus_ai.study.order import grade

    result = grade(source, [{"args": [], "expected": None}])
    assert result["category"] == "resource"
    assert result["status"] == "timeout"
    assert result["score"] == 1
    assert result["observed"] == []


def test_memory_limit() -> None:
    source = "def solve():\n    return len('x' * (256 * 1024 * 1024))"
    result = score(source, [{"args": [], "expected": 0}])
    assert result["status"] in {"memory-limit", "terminated"}
    assert result["score"] == 1
    assert result["observed"] == []


def test_empty_cases_are_invalid() -> None:
    with pytest.raises(ValueError, match="at least one case"):
        score("def solve():\n    return None", [])


def test_invalid_case_shape() -> None:
    with pytest.raises(ValueError, match="invalid case"):
        score("def solve():\n    return None", [{"args": 1, "expected": None}])


def test_guarded_format() -> None:
    src = "def solve(s): return s.format(7, width=3)"
    assert score(src, [{"args": ["{{{0:0{width}d}}}"], "expected": "{007}"}])["status"] == "ok"
    for fmt in ["{0.real}", "{0.__class__}", "{0:{width.real}}", "{0[0]}"]:
        for expr in [
            "s.format(7,width=3)",
            "str.format(s,7,width=3)",
            "(lambda f:f(7,width=3))(s.format)",
        ]:
            assert (
                score("def solve(s): return " + expr, [{"args": [fmt], "expected": None}])["status"]
                == "rejected"
            )
