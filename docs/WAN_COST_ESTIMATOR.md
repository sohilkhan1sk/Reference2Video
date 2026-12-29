# Wan 3.0 approval-time cost estimator

The pure-Python estimator in `wan_cost_estimator.py` is intentionally
side-effect free. It does not read credentials, call AI Gateway, or launch
video generation. Call it before presenting an approval screen.

## Billing basis

Alibaba Model Studio's Wan 3.0 Video documentation says billable duration is
input-video duration plus successfully generated output-video duration for
reference-video requests. Text-to-video requests have no input-video duration.
The rate is selected by output resolution and service region.

Published USD list rates used here:

| Region | 480P | 720P | 1080P |
|---|---:|---:|---:|
| International | $0.05/s | $0.10/s | $0.20/s |
| Global | $0.041256/s | $0.082513/s | $0.165025/s |

Rates can change and account discounts/promotions, taxes, or gateway charges
may apply. Verify the user's actual Model Studio region and console price
before showing a final approval amount. This estimator currently supports the
standard `wan3.0-video` model, not `wan3.0-video-prime`.

## Example

```python
from wan_cost_estimator import estimate_project_cost

estimate = estimate_project_cost([
    {
        "mode": "reference_to_video",
        "resolution": "720p",
        "input_video_seconds": 20,
        "output_seconds": 10,
    },
    {
        "mode": "text_to_video",
        "resolution": "720p",
        "output_seconds": 5,
    },
])
print(estimate["estimated_total_usd"])
```

At International list rates this example is $3.50: (20 + 10 + 5) × $0.10.

The UI must display the per-scene breakdown, pricing region, resolution,
input/output durations, and the estimate before enabling a separate explicit
approval action. An estimate is not approval. Keep the existing owner-token,
server-side paid-generation switch, idempotency, and one-shot submission gates.

Run tests with:

```bash
python -m unittest tests.test_wan_cost_estimator -v
```
