# SPDX-License-Identifier: MIT
"""Request-local publication and fresh printer evidence types."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal


@dataclass(frozen=True)
class PublishReceipt:
    """QoS 0 local socket completion is not broker or printer acceptance."""

    status: Literal["not_sent", "locally_written", "unknown"]
    generation: int | None = None
    reload_required: bool = False


@dataclass(frozen=True)
class ProjectPreflight:
    generation: tuple[int, int]
    writer_generation: int | None
    requested_at: float
    received_at: float
    status_received_at: float
    version_received_at: float
    status_ingress_sequence: int
    serial: str
    model: str
    raw: Mapping[str, Any]
    modules: tuple


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(freeze(v) for v in value)
    return value
