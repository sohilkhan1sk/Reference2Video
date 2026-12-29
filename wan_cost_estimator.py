"""Transparent, side-effect-free Wan 3.0 Video cost estimates.

Rates are USD per billable second from Alibaba Cloud Model Studio's
published list pricing. This module never contacts a provider or submits jobs.
"""
from decimal import Decimal, ROUND_HALF_UP
import math

# USD per second; verify the selected Model Studio region/account before approval.
RATES_USD_PER_SECOND = {
    "international": {
        "480p": Decimal("0.05"),
        "720p": Decimal("0.10"),
        "1080p": Decimal("0.20"),
    },
    "global": {
        "480p": Decimal("0.041256"),
        "720p": Decimal("0.082513"),
        "1080p": Decimal("0.165025"),
    },
}


def _seconds(value, field, *, allow_zero=False):
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number of seconds")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{field} must be a number of seconds") from None
    if not math.isfinite(number) or number < 0 or (not allow_zero and number == 0):
        raise ValueError(f"{field} must be {'zero or greater' if allow_zero else 'greater than zero'}")
    return Decimal(str(number))


def estimate_wan_cost(*, mode, resolution, output_seconds,
                      input_video_seconds=0, region="international"):
    """Return an auditable per-request estimate, rounded to USD cents.

    Text-to-video bills output seconds only. Reference-video mode bills the
    actual input-video seconds plus successful output-video seconds.
    """
    mode = str(mode).strip().lower()
    resolution = str(resolution).strip().lower()
    region = str(region).strip().lower()
    if mode not in {"text_to_video", "reference_to_video"}:
        raise ValueError("mode must be text_to_video or reference_to_video")
    if region not in RATES_USD_PER_SECOND:
        raise ValueError("unsupported pricing region")
    if resolution not in RATES_USD_PER_SECOND[region]:
        raise ValueError("unsupported resolution for pricing region")

    output = _seconds(output_seconds, "output_seconds")
    if output > 30:
        raise ValueError("Wan 3.0 output duration cannot exceed 30 seconds")
    input_duration = _seconds(
        input_video_seconds, "input_video_seconds",
        allow_zero=(mode == "text_to_video"),
    )
    if mode == "text_to_video" and input_duration:
        raise ValueError("text_to_video must not include input video duration")
    if mode == "reference_to_video" and input_duration + output > 30:
        raise ValueError("Wan 3.0 input plus output duration cannot exceed 30 seconds")

    rate = RATES_USD_PER_SECOND[region][resolution]
    billable_input = input_duration if mode == "reference_to_video" else Decimal("0")
    billable_seconds = billable_input + output
    total = (billable_seconds * rate).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return {
        "provider": "Alibaba Cloud Model Studio",
        "model": "wan3.0-video",
        "mode": mode,
        "region": region,
        "resolution": resolution,
        "input_video_seconds": float(billable_input),
        "output_video_seconds": float(output),
        "billable_seconds": float(billable_seconds),
        "rate_usd_per_second": str(rate),
        "estimated_cost_usd": str(total),
        "pricing_basis": "published list price; excludes account discounts, taxes, and gateway charges",
    }


def estimate_project_cost(scenes, *, region="international"):
    """Estimate a project from reviewed scene dictionaries; no generation occurs.

    Each scene requires mode, resolution, output_seconds and optionally
    input_video_seconds. Returns per-scene estimates and a rounded total.
    """
    if not isinstance(scenes, (list, tuple)) or not scenes:
        raise ValueError("scenes must be a non-empty list")
    items = []
    total = Decimal("0")
    for index, scene in enumerate(scenes, start=1):
        if not isinstance(scene, dict):
            raise ValueError(f"scene {index} must be an object")
        estimate = estimate_wan_cost(
            mode=scene.get("mode"),
            resolution=scene.get("resolution"),
            output_seconds=scene.get("output_seconds"),
            input_video_seconds=scene.get("input_video_seconds", 0),
            region=region,
        )
        items.append({"scene": index, **estimate})
        total += Decimal(estimate["estimated_cost_usd"])
    return {
        "currency": "USD",
        "scene_count": len(items),
        "scenes": items,
        "estimated_total_usd": str(total.quantize(Decimal("0.01"))),
        "requires_explicit_approval": True,
        "warning": "Estimate only. Confirm current account pricing and input durations before paid generation.",
    }
