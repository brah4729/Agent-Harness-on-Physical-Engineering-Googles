"""Zero-token qualitative physics gate.

Runs a ``pint`` dimensional check and an order-of-magnitude plausibility check
before a numeric value is committed. Inspired by de Kleer & Brown (1984) and
Forbus (1984): the check is deterministic, needs no model call, and returns an
exact unit diagnostic the agent can act on.

The gate is advisory in spirit (it can reject a value) but it must never write
a hard ``NOGOOD``: only deterministic verifier failures may do that.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import pint

ureg = pint.UnitRegistry()

# Plausible order-of-magnitude bounds in base SI units, keyed by pint
# dimensionality. These are deliberately generous: they catch silent mm/in,
# kPa/psi, kW/hp and similar scale errors without second-guessing design intent.
AUTO_BOUNDS: dict[str, tuple[float, float]] = {
    # pressure/stress in Pa; gauge pressure and compression may be negative
    "[mass] / [length] / [time] ** 2": (-1e11, 1e11),
    "[length]": (0.0, 1e7),  # m
    "[mass]": (0.0, 1e9),  # kg
    "[time]": (0.0, 1e9),  # s
    "[temperature]": (0.0, 5000.0),  # K
    "[current]": (0.0, 1e6),  # A
    "[mass] * [length] ** 2 / [time] ** 3 / [current]": (0.0, 1e7),  # V
    "[mass] * [length] ** 2 / [time] ** 3": (0.0, 1e10),  # W
    "[mass] * [length] / [time] ** 2": (-1e10, 1e10),  # N
    "[mass] * [length] ** 2 / [time] ** 2": (0.0, 1e13),  # J
    "[mass] / [time]": (0.0, 1e6),  # kg/s (mass flow)
    "[length] ** 3 / [time]": (0.0, 1e6),  # m3/s (volumetric flow)
    "[length] ** 2": (0.0, 1e9),  # m2 (area)
    "[length] / [time]": (0.0, 1e7),  # m/s (velocity)
}


@dataclass(frozen=True)
class GateResult:
    """Outcome of one qualitative check."""

    ok: bool
    normalized: str
    value: float | None = None
    unit: str | None = None
    message: str = "ok"

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly result dictionary."""
        return {
            "ok": self.ok,
            "normalized": self.normalized,
            "value": self.value,
            "unit": self.unit,
            "message": self.message,
        }


def _to_float(raw: Any) -> float | None:
    """Parse an optional numeric argument."""
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _parse(value: Any, expected_unit: str | None) -> pint.Quantity:
    """Parse ``value`` as a pint quantity, attaching ``expected_unit`` if bare."""
    if isinstance(value, bool):
        raise ValueError("a boolean is not a physical quantity")
    if isinstance(value, (int, float)):
        return ureg.Quantity(value, expected_unit) if expected_unit else ureg.Quantity(value)
    text = str(value).strip()
    if not text:
        raise ValueError("the value is empty")
    quantity = ureg.Quantity(text)
    if expected_unit and quantity.dimensionless:
        quantity = ureg.Quantity(float(quantity.magnitude), expected_unit)
    return quantity


def check_value(
    value: Any,
    expected_unit: str | None = None,
    *,
    min_value: Any = None,
    max_value: Any = None,
    name: str = "value",
) -> GateResult:
    """Check a value's dimensions and physical plausibility.

    Args:
        value: A quantity string such as ``"350 kPa"`` or a bare number.
        expected_unit: Unit the caller expects; bare numbers are interpreted in
            this unit and typed values are converted to it.
        min_value: Optional lower bound, in ``expected_unit`` (or the value's
            own unit when no expected unit is given).
        max_value: Optional upper bound, in the same unit as ``min_value``.
        name: Label used in diagnostics.

    Returns:
        A :class:`GateResult`; on failure ``ok`` is ``False`` and ``message``
        carries the exact pint diagnostic.
    """
    try:
        quantity = _parse(value, expected_unit)
        if expected_unit:
            try:
                quantity = quantity.to(expected_unit)
            except pint.DimensionalityError as exc:
                return GateResult(
                    False,
                    str(value),
                    message=(
                        f"{name}: expected {expected_unit}, got "
                        f"{quantity.units} ({exc})"
                    ),
                )
        display = float(quantity.magnitude)
        normalized = f"{display:g} {quantity.units}"
        if not math.isfinite(display):
            return GateResult(
                False, normalized, message=f"{name}: value is not finite"
            )

        low = _to_float(min_value)
        high = _to_float(max_value)
        checked, basis = display, normalized
        if low is None and high is None:
            base = quantity.to_base_units()
            bounds = AUTO_BOUNDS.get(str(base.dimensionality))
            if bounds is not None:
                low, high = bounds
                checked = float(base.magnitude)
                basis = f"{checked:g} {base.units}"
        if low is not None and checked < low:
            return GateResult(
                False,
                normalized,
                display,
                str(quantity.units),
                f"{name}: {basis} is below the plausible minimum {low:g}",
            )
        if high is not None and checked > high:
            return GateResult(
                False,
                normalized,
                display,
                str(quantity.units),
                f"{name}: {basis} is above the plausible maximum {high:g}",
            )
        return GateResult(True, normalized, display, str(quantity.units))
    except (
        pint.UndefinedUnitError,
        pint.DimensionalityError,
        ValueError,
        TypeError,
        ZeroDivisionError,
    ) as exc:
        return GateResult(
            False,
            str(value),
            message=f"{name}: could not check {value!r}: {exc}",
        )
