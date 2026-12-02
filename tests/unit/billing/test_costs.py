from __future__ import annotations

from moonmind.billing.costs import pricing_from_profile_metadata


def test_pricing_from_profile_metadata_accepts_operator_billing_shape() -> None:
    pricing = pricing_from_profile_metadata(
        {
            "billing": {
                "inputPerMillionUsd": 1.25,
                "outputPerMillionUsd": 5.0,
            }
        }
    )

    assert pricing is not None
    assert pricing.input_per_million_usd == 1.25
    assert pricing.output_per_million_usd == 5.0
    assert pricing.source == "profile.billing"


def test_pricing_from_profile_metadata_preserves_zero_prices() -> None:
    pricing = pricing_from_profile_metadata(
        {
            "billing": {
                "inputPerMillionUsd": 0,
                "outputPerMillionUsd": 0.0,
            }
        }
    )

    assert pricing is not None
    assert pricing.input_per_million_usd == 0
    assert pricing.output_per_million_usd == 0
