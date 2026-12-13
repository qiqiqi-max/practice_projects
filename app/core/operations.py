"""Bounded, process-local counters without questions, SQL, row values or identities."""

import os
from collections import Counter, deque
from math import ceil, isfinite
from threading import Lock


def _price(name):
    try:
        value = float(os.getenv(name, ""))
        return value if value >= 0 and isfinite(value) else None
    except ValueError:
        return None


class Operations:
    def __init__(self, capacity=500):
        self.samples = deque(maxlen=capacity)
        self.lock = Lock()

    def record(self, report):
        keys = (
            "query_path",
            "outcome",
            "elapsed_ms",
            "model_calls",
            "model_errors",
            "model_http_attempts",
            "model_retries",
            "usage_reported_calls",
            "tokens",
            "sql_corrections",
            "example_count",
            "phase_ms",
        )
        sample = {key: report.get(key) for key in keys}
        sample["validated"] = bool((sample.pop("phase_ms") or {}).get("validate_sql"))
        with self.lock:
            self.samples.append(sample)

    def snapshot(self):
        with self.lock:
            samples = list(self.samples)

        def total(key):
            return sum(item[key] or 0 for item in samples)

        elapsed = sorted(item["elapsed_ms"] for item in samples)

        def percentile(q):
            return elapsed[ceil(len(elapsed) * q) - 1] if elapsed else None

        tokens = {
            key: sum((item["tokens"] or {}).get(key, 0) for item in samples)
            for key in ("input_tokens", "output_tokens")
        }
        price_in, price_out = (
            _price("SDQA_INPUT_CNY_PER_MILLION"),
            _price("SDQA_OUTPUT_CNY_PER_MILLION"),
        )
        cost = None
        if (
            price_in is not None
            and price_out is not None
            and total("usage_reported_calls")
        ):
            cost = round(
                (
                    price_in * tokens["input_tokens"]
                    + price_out * tokens["output_tokens"]
                )
                / 1_000_000,
                6,
            )
        validated = [s for s in samples if s["validated"]]
        corrected = [s for s in validated if s["sql_corrections"]]
        return dict(
            samples=len(samples),
            p50=percentile(0.5),
            p95=percentile(0.95),
            outcomes=dict(Counter(item["outcome"] for item in samples)),
            paths=dict(Counter(item["query_path"] for item in samples)),
            model_calls=total("model_calls"),
            model_errors=total("model_errors"),
            attempts=total("model_http_attempts"),
            retries=total("model_retries"),
            usage_calls=total("usage_reported_calls"),
            tokens=tokens,
            cost_cny=cost,
            examples=total("example_count"),
            validated=len(validated),
            corrected=len(corrected),
            first_pass=sum(
                not s["sql_corrections"] and s["outcome"] == "result" for s in validated
            ),
            recovered=sum(s["outcome"] == "result" for s in corrected),
        )


operations = Operations()
