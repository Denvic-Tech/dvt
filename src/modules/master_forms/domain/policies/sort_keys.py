class SortKeyPolicy:
    STEP: float = 1024.0
    MIN_GAP: float = 1e-6

    @classmethod
    def initial_keys(cls, count: int, *, start_after: float = 0.0) -> list[float]:
        return [start_after + cls.STEP * (index + 1) for index in range(count)]

    @classmethod
    def between(cls, prev_key: float | None, next_key: float | None) -> tuple[float, bool]:
        if next_key is None:
            return (0.0 if prev_key is None else prev_key) + cls.STEP, False
        if prev_key is None:
            if next_key <= 0:
                return next_key - cls.STEP, False
            midpoint = next_key / 2.0
            return midpoint, abs(midpoint) < cls.MIN_GAP or next_key - midpoint < cls.MIN_GAP
        midpoint = (prev_key + next_key) / 2.0
        needs_rebalance = (
            midpoint <= prev_key or midpoint >= next_key or next_key - prev_key < cls.MIN_GAP
        )
        return midpoint, needs_rebalance

    @classmethod
    def rebalance(cls, count: int) -> list[float]:
        return cls.initial_keys(count)
