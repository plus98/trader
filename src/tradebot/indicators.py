"""Technical indicators on plain float lists.

Every function returns a list aligned with its input; values that are not yet
defined (warm-up period) are ``None``.
"""
from __future__ import annotations

from typing import Sequence

from .models import Candle

Series = list[float | None]


def closes(c: Sequence[Candle]) -> list[float]:
    return [x.close for x in c]


def sma(values: Sequence[float], n: int) -> Series:
    out: Series = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(values: Sequence[float], n: int) -> Series:
    out: Series = [None] * len(values)
    if len(values) < n:
        return out
    k = 2 / (n + 1)
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def _ema_of_optional(values: Series, n: int) -> Series:
    """EMA over a series whose head may be None (e.g. MACD line)."""
    start = next((i for i, v in enumerate(values) if v is not None), None)
    out: Series = [None] * len(values)
    if start is None:
        return out
    tail = ema([v for v in values[start:]], n)  # type: ignore[misc]
    out[start:] = tail
    return out


def rsi(values: Sequence[float], n: int = 14) -> Series:
    """Wilder's RSI."""
    out: Series = [None] * len(values)
    if len(values) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    avg_g, avg_l = gains / n, losses / n
    out[n] = 100.0 if avg_l == 0 else 100 - 100 / (1 + avg_g / avg_l)
    for i in range(n + 1, len(values)):
        d = values[i] - values[i - 1]
        avg_g = (avg_g * (n - 1) + max(d, 0)) / n
        avg_l = (avg_l * (n - 1) + max(-d, 0)) / n
        out[i] = 100.0 if avg_l == 0 else 100 - 100 / (1 + avg_g / avg_l)
    return out


def macd(values: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9):
    """Returns (macd_line, signal_line, histogram)."""
    f, s = ema(values, fast), ema(values, slow)
    line: Series = [a - b if a is not None and b is not None else None for a, b in zip(f, s)]
    sig = _ema_of_optional(line, signal)
    hist: Series = [a - b if a is not None and b is not None else None for a, b in zip(line, sig)]
    return line, sig, hist


def true_range(c: Sequence[Candle]) -> list[float]:
    out = []
    for i, x in enumerate(c):
        if i == 0:
            out.append(x.high - x.low)
        else:
            pc = c[i - 1].close
            out.append(max(x.high - x.low, abs(x.high - pc), abs(x.low - pc)))
    return out


def atr(c: Sequence[Candle], n: int = 14) -> Series:
    """Wilder's ATR."""
    tr = true_range(c)
    out: Series = [None] * len(c)
    if len(c) < n:
        return out
    prev = sum(tr[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(c)):
        prev = (prev * (n - 1) + tr[i]) / n
        out[i] = prev
    return out


def bollinger(values: Sequence[float], n: int = 20, k: float = 2.0):
    """Returns (middle, upper, lower)."""
    mid = sma(values, n)
    up: Series = [None] * len(values)
    lo: Series = [None] * len(values)
    for i in range(n - 1, len(values)):
        window = values[i - n + 1 : i + 1]
        m = mid[i]
        sd = (sum((v - m) ** 2 for v in window) / n) ** 0.5  # type: ignore[operator]
        up[i] = m + k * sd  # type: ignore[operator]
        lo[i] = m - k * sd  # type: ignore[operator]
    return mid, up, lo


def donchian(c: Sequence[Candle], n: int):
    """Highest high / lowest low of the *previous* n bars (excludes current)."""
    hi: Series = [None] * len(c)
    lo: Series = [None] * len(c)
    for i in range(n, len(c)):
        window = c[i - n : i]
        hi[i] = max(x.high for x in window)
        lo[i] = min(x.low for x in window)
    return hi, lo


def adx(c: Sequence[Candle], n: int = 14) -> Series:
    """Wilder's ADX: trend strength (not direction), 0..100."""
    out: Series = [None] * len(c)
    if len(c) < 2 * n + 1:
        return out
    tr = true_range(c)
    pdm, ndm = [0.0], [0.0]
    for i in range(1, len(c)):
        up = c[i].high - c[i - 1].high
        dn = c[i - 1].low - c[i].low
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
    s_tr, s_p, s_n = sum(tr[1 : n + 1]), sum(pdm[1 : n + 1]), sum(ndm[1 : n + 1])
    dx: list[float] = []
    for i in range(n + 1, len(c) + 1):
        if i > n + 1:
            j = i - 1
            s_tr = s_tr - s_tr / n + tr[j]
            s_p = s_p - s_p / n + pdm[j]
            s_n = s_n - s_n / n + ndm[j]
        pdi = 100 * s_p / s_tr if s_tr else 0.0
        ndi = 100 * s_n / s_tr if s_tr else 0.0
        dx.append(100 * abs(pdi - ndi) / (pdi + ndi) if pdi + ndi else 0.0)
        if len(dx) == n:
            out[i - 1] = sum(dx) / n
        elif len(dx) > n:
            out[i - 1] = (out[i - 2] * (n - 1) + dx[-1]) / n  # type: ignore[operator]
    return out


def crossed_above(a: Series, b: Series, i: int) -> bool:
    if i < 1 or None in (a[i], b[i], a[i - 1], b[i - 1]):
        return False
    return a[i - 1] <= b[i - 1] and a[i] > b[i]  # type: ignore[operator]


def crossed_below(a: Series, b: Series, i: int) -> bool:
    if i < 1 or None in (a[i], b[i], a[i - 1], b[i - 1]):
        return False
    return a[i - 1] >= b[i - 1] and a[i] < b[i]  # type: ignore[operator]


def snapshot(c: Sequence[Candle]) -> dict:
    """Indicator values at the last candle, for logging / Claude review."""
    cl = closes(c)
    i = len(c) - 1
    m, s, h = macd(cl)
    mid, up, lo = bollinger(cl)

    def r(v, nd=6):
        return None if v is None else round(v, nd)

    return {
        "close": cl[i],
        "ema20": r(ema(cl, 20)[i]),
        "ema50": r(ema(cl, 50)[i]),
        "ema200": r(ema(cl, 200)[i]),
        "rsi14": r(rsi(cl)[i], 2),
        "macd": r(m[i]),
        "macd_signal": r(s[i]),
        "macd_hist": r(h[i]),
        "atr14": r(atr(c)[i]),
        "adx14": r(adx(c)[i], 2),
        "bb_upper": r(up[i]),
        "bb_lower": r(lo[i]),
        "change_24_bars_pct": r((cl[i] / cl[i - 24] - 1) * 100, 2) if i >= 24 else None,
    }
