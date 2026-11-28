"""Recommendation shares from a complete KataGo candidate set."""

import math


def recommendation_shares(moves: list[dict]) -> list[float | None]:
    for field in ("playSelectionValue", "visits"):
        weights = [
            value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else 0
            for value in (move.get(field) for move in moves)
        ]
        total = sum(weights)
        if total > 0 and math.isfinite(total):
            return [weight / total for weight in weights]
    return [None] * len(moves)
