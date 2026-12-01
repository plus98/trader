from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Sequence

from ..models import Action, Candle, Signal


class Strategy(ABC):
    """A rule that looks at closed candles and says BUY / SELL / HOLD for the last one.

    Strategies are long-only (spot). ``param_space`` lists candidate values per
    parameter; the self-improvement optimizer searches it walk-forward.
    """

    name: str = "base"
    defaults: dict[str, Any] = {}
    param_space: dict[str, list] = {}

    def __init__(self, **params):
        unknown = set(params) - set(self.defaults)
        if unknown:
            raise ValueError(f"{self.name}: unknown params {sorted(unknown)}")
        self.params = {**self.defaults, **params}

    @property
    @abstractmethod
    def warmup(self) -> int:
        """Bars needed before signals are meaningful."""

    @abstractmethod
    def evaluate(self, c: Sequence[Candle]) -> Signal:
        """Signal for the last candle in ``c``."""

    def hold(self, why: str = "") -> Signal:
        return Signal(Action.HOLD, self.name, why, 0.0)

    def describe(self) -> str:
        return f"{self.name}({', '.join(f'{k}={v}' for k, v in self.params.items())})"
