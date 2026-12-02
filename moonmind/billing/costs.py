"""Provider-profile token pricing metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class ModelTokenPricing:
    """Per-million-token price metadata for one model or profile."""

    input_per_million_usd: float
    output_per_million_usd: float
    source: str = "configured"

    @property
    def blended_per_million_usd(self) -> float:
        return self.input_per_million_usd + self.output_per_million_usd


def _coerce_non_negative_float(value: object) -> float | None:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if parsed < 0:
        return None
    return parsed


def _pricing_from_mapping(
    payload: Mapping[str, Any],
    *,
    source: str,
) -> ModelTokenPricing | None:
    input_price = _coerce_non_negative_float(
        _first_present(
            payload,
            (
                "inputPerMillionUsd",
                "input_per_million_usd",
                "promptPerMillionUsd",
                "prompt_per_million_usd",
            ),
        )
    )
    output_price = _coerce_non_negative_float(
        _first_present(
            payload,
            (
                "outputPerMillionUsd",
                "output_per_million_usd",
                "completionPerMillionUsd",
                "completion_per_million_usd",
            ),
        )
    )
    if input_price is None or output_price is None:
        return None
    return ModelTokenPricing(input_price, output_price, source)


def _first_present(payload: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in payload:
            return payload[key]
    return None


def pricing_from_profile_metadata(
    profile_metadata: Mapping[str, Any] | None,
) -> ModelTokenPricing | None:
    """Extract pricing from provider-profile metadata JSON fields."""

    if not isinstance(profile_metadata, Mapping):
        return None
    for key in ("billing", "pricing", "cost"):
        value = profile_metadata.get(key)
        if isinstance(value, Mapping):
            pricing = _pricing_from_mapping(value, source=f"profile.{key}")
            if pricing:
                return pricing
    return _pricing_from_mapping(profile_metadata, source="profile")


__all__ = [
    "ModelTokenPricing",
    "pricing_from_profile_metadata",
]
