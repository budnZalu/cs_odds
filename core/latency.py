def movement(old: float | None, new: float | None, elapsed_ms: int) -> tuple[int, float | None, float]:
    if not old or not new or elapsed_ms <= 0 or new == old:
        return 0, None, 0
    delta = new - old
    return (1 if delta > 0 else -1), delta * 1000 / elapsed_ms, 100 * abs(delta) / old
