import math
from typing import List, Tuple


def ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    result = [values[0]]
    for price in values[1:]:
        result.append(price * k + result[-1] * (1 - k))
    return result


def rsi(values: List[float], period: int = 14) -> List[float]:
    if len(values) < period + 1:
        return [50.0] * len(values)
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [abs(min(d, 0.0)) for d in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    out = [50.0] * (period + 1)

    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            out.append(100.0)
        else:
            rs = avg_gain / avg_loss
            out.append(100.0 - (100.0 / (1.0 + rs)))
    return out


def bollinger_bands(
    values: List[float],
    period: int = 20,
    num_std: float = 2.0,
) -> Tuple[List[float], List[float], List[float], List[float]]:
    """Returns (middle, upper, lower, bb_width_pct)."""
    mid, up, low, width = [], [], [], []
    for i in range(len(values)):
        if i + 1 < period:
            m = sum(values[: i + 1]) / (i + 1)
            mid.append(m)
            up.append(m)
            low.append(m)
            width.append(0.0)
            continue
        window = values[i + 1 - period : i + 1]
        m = sum(window) / period
        var = sum((x - m) ** 2 for x in window) / period
        sd = math.sqrt(var)
        u = m + num_std * sd
        l = m - num_std * sd
        w = ((u - l) / m) * 100.0 if m > 0 else 0.0
        mid.append(m)
        up.append(u)
        low.append(l)
        width.append(w)
    return mid, up, low, width
