def _key(object_id: object, version: object) -> tuple[str, str]:
    if not isinstance(object_id, str) or not object_id.strip():
        raise ValueError("object_id must be a nonblank string")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("version must be a nonblank string")
    return object_id, version


def _validate_tuple(value: object, size: int) -> tuple[object, ...]:
    if not isinstance(value, tuple) or len(value) != size:
        raise ValueError(f"expected a tuple of length {size}")
    return value


def checkpoint(
    prefix: list[tuple[str, str, int]],
    last: tuple[str, str] | None,
) -> tuple[str, str] | None:
    """Return the contiguous acknowledged watermark after validating the page."""
    if last is not None:
        cursor = _validate_tuple(last, 2)
        _key(cursor[0], cursor[1])

    previous = last
    watermark = last
    gap = False

    for row in prefix:
        event = _validate_tuple(row, 3)
        key = _key(event[0], event[1])
        ack = event[2]

        if type(ack) is not int or ack not in (0, 1):
            raise ValueError("ack must be the integer 0 or 1")
        if previous is not None and key <= previous:
            raise ValueError("event keys must be strictly increasing after last")

        previous = key
        if ack == 0:
            gap = True
        elif not gap:
            watermark = key

    return watermark
