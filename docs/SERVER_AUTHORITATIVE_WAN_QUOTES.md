# Server-authoritative Wan pricing endpoint

The Flask application now uses `wan_cost_estimator.py` for the price persisted with each accepted generation request. The legacy `estimate_video_cost()` helper delegates to the shared estimator instead of maintaining a second rate calculation.

## Read-only quote endpoint

`GET /api/video-pricing?duration=5`

Returns the provider/model, configured pricing region, duration, per-resolution USD estimates, pricing caveat, paid-generation switch state, and the fact that explicit approval is still required. This endpoint does not create a job or contact a provider.

## Region configuration

Set `WAN_PRICING_REGION` to one of:

- `international` (default): Singapore international list rates.
- `global`: published Global deployment list rates.

The model, endpoint, and API key must belong to the same Alibaba Model Studio region. This setting controls estimates only; it does not change the configured AI Gateway route. Verify the actual account and gateway billing before approving a paid request.

## Current integration boundary

The existing generation route submits prompt-only Wan requests, so it is quoted as `text_to_video` and bills output duration only. Do not apply reference-video input-duration pricing unless the generation adapter is actually changed to send a reference video to the provider.

The quote endpoint is a read-only pricing preview. The existing paid-generation route still requires all current safeguards: `approved: true`, `ENABLE_PAID_VIDEO_GENERATION=true`, owner token, AI Gateway key, and request idempotency. No credentials are returned by the quote endpoint.

## Test

Run:

```bash
python -m unittest tests.test_video_pricing_api tests.test_wan_cost_estimator
```

These tests use Flask's test client and mocked environment variables; they do not make provider calls.
