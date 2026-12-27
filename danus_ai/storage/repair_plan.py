def _validate_field(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Fields must be nonblank strings")
    return value


def _index(rows: object) -> dict[str, str]:
    if not isinstance(rows, list):
        raise ValueError("Page must be a list")

    result: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 2:
            raise ValueError("Each row must be a two-element tuple")

        object_id = _validate_field(row[0])
        digest = _validate_field(row[1])
        if object_id in result:
            raise ValueError("Duplicate object ID")
        result[object_id] = digest

    return result


def compare(
    expected: list[tuple[str, str]],
    actual: list[tuple[str, str]],
) -> dict[str, list[str]]:
    expected_map = _index(expected)
    actual_map = _index(actual)

    return {
        "missing": sorted(expected_map.keys() - actual_map.keys()),
        "extra": sorted(actual_map.keys() - expected_map.keys()),
        "conflict": sorted(
            object_id
            for object_id in expected_map.keys() & actual_map.keys()
            if expected_map[object_id] != actual_map[object_id]
        ),
    }
