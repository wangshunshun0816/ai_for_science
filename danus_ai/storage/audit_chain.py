def verify(pages: list[list[tuple[str, str, str]]]) -> int:
    if not isinstance(pages, list):
        raise ValueError("pages must be a list")

    previous: tuple[str, str] | None = None
    seen: set[str] = set()
    total = 0

    for index, page in enumerate(pages):
        if not isinstance(page, list):
            raise ValueError("each page must be a list")
        if not page and index != len(pages) - 1:
            raise ValueError("only the last page may be empty")

        for row in page:
            if not isinstance(row, tuple) or len(row) != 3:
                raise ValueError("each row must be a tuple of three fields")
            if any(not isinstance(field, str) or not field.strip() for field in row):
                raise ValueError("all fields must be nonblank strings")

            object_id, content_version, digest = row
            key = (object_id, content_version)

            if previous is not None and key <= previous:
                raise ValueError("row keys must be strictly increasing")
            if digest in seen:
                raise ValueError("duplicate digest")

            previous = key
            seen.add(digest)
            total += 1

    return total
