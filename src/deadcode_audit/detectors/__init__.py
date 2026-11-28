"""Per-rule AI-slop / dead-code detector modules + the assembled registry.

Each submodule exposes ``rules: tuple[RuleSpec, ...]`` and ``detect(ctx: FileContext) -> list[Diagnostic]``
per the :mod:`deadcode_audit.framework` detector protocol — a module satisfies the protocol by
duck typing, so :data:`ALL_DETECTORS` is just the tuple of detector modules the scan runs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import (
    broken_import,
    comments,
    complexity,
    control_flow,
    exceptions,
    hardcoded,
    ml_results,
    naming,
    protected_surface,
    python_idioms,
    removed_test,
    security,
    test_weakening,
    thin_wrapper,
    vacuous_test,
)

if TYPE_CHECKING:
    from deadcode_audit.framework import Detector

ALL_DETECTORS: tuple[Detector, ...] = (
    exceptions,
    broken_import,
    thin_wrapper,
    naming,
    comments,
    control_flow,
    hardcoded,
    python_idioms,
    complexity,
    security,
    protected_surface,
    test_weakening,
    ml_results,
    vacuous_test,
    removed_test,
)

__all__ = ["ALL_DETECTORS"]
