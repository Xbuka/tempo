"""L2 logistic regression (Newton's method), Platt calibration and bootstrap intervals."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence


def sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting."""
    n = len(b)
    m = [[*a[i], b[i]] for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-12:
            raise ValueError("singular system")
        m[col], m[pivot] = m[pivot], m[col]
        for row in range(col + 1, n):
            f = m[row][col] / m[col][col]
            for k in range(col, n + 1):
                m[row][k] -= f * m[col][k]
    x = [0.0] * n
    for row in range(n - 1, -1, -1):
        x[row] = (m[row][n] - sum(m[row][k] * x[k] for k in range(row + 1, n))) / m[row][row]
    return x


def fit_logistic(
    xs: Sequence[Sequence[float]], ys: Sequence[int], l2: float = 1.0, iterations: int = 25
) -> list[float]:
    """Return ``[bias, w1..wn]``. The bias is not penalized."""
    rows = [[1.0, *x] for x in xs]
    n = len(rows[0])
    w = [0.0] * n
    for _ in range(iterations):
        grad = [0.0 if j == 0 else l2 * w[j] for j in range(n)]
        hess = [[(l2 if i == j and i else 0.0) for j in range(n)] for i in range(n)]
        hess[0][0] += 1e-9
        for row, y in zip(rows, ys, strict=True):
            p = sigmoid(sum(wj * xj for wj, xj in zip(w, row, strict=True)))
            r = p * (1.0 - p)
            for i in range(n):
                grad[i] += (p - y) * row[i]
                for j in range(i, n):
                    hess[i][j] += r * row[i] * row[j]
        for i in range(n):
            for j in range(i):
                hess[i][j] = hess[j][i]
        step = _solve(hess, grad)
        w = [wj - sj for wj, sj in zip(w, step, strict=True)]
        if max(abs(s) for s in step) < 1e-8:
            break
    return w


def logit(weights: Sequence[float], x: Sequence[float]) -> float:
    return weights[0] + sum(wj * xj for wj, xj in zip(weights[1:], x, strict=True))


def fit_platt(scores: Sequence[float], ys: Sequence[int]) -> list[float]:
    """Calibrate raw logits: ``p = sigmoid(a + b * score)``."""
    return fit_logistic([[s] for s in scores], ys, l2=1e-6)


def auc(probs: Sequence[float], ys: Sequence[int]) -> float | None:
    """Rank-based ROC AUC; ``None`` when one class is absent."""
    order = sorted(range(len(probs)), key=lambda i: probs[i])
    ranks = [0.0] * len(probs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and probs[order[j + 1]] == probs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    pos = sum(ys)
    neg = len(ys) - pos
    if not pos or not neg:
        return None
    return (sum(r for r, y in zip(ranks, ys, strict=True) if y) - pos * (pos + 1) / 2) / (pos * neg)


def brier(probs: Sequence[float], ys: Sequence[int]) -> float:
    return sum((p - y) ** 2 for p, y in zip(probs, ys, strict=True)) / len(ys)


def bootstrap_ci(
    n: int, metric: Callable[[list[int]], float | None], rounds: int = 500, seed: int = 7
) -> list[float] | None:
    """Percentile 95% interval over resampled indices."""
    if not n:
        return None
    rng = random.Random(seed)
    values = []
    for _ in range(rounds):
        value = metric([rng.randrange(n) for _ in range(n)])
        if value is not None:
            values.append(value)
    if not values:
        return None
    values.sort()
    return [values[int(0.025 * (len(values) - 1))], values[int(0.975 * (len(values) - 1))]]
