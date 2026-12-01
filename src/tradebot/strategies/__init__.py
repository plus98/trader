from __future__ import annotations

from .base import Strategy
from .library import ALL

REGISTRY: dict[str, type[Strategy]] = {cls.name: cls for cls in ALL}


def build(name: str, params: dict | None = None) -> Strategy:
    if name not in REGISTRY:
        raise ValueError(f"unknown strategy '{name}'. Available: {sorted(REGISTRY)}")
    return REGISTRY[name](**(params or {}))


__all__ = ["Strategy", "REGISTRY", "build"]
