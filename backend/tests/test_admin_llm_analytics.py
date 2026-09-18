import json
from datetime import datetime, timedelta, timezone

from subsystems.admin_system.llm_analytics import _aggregate


class _FakeRedis:
    def __init__(self, values):
        self._values = values

    def scan(self, cursor=0, match=None, count=None):
        return 0, list(self._values)

    def mget(self, keys):
        return [self._values[k] for k in keys]


def test_aggregate_llm_analytics_only_returns_numeric_rollups():
    now = datetime.now(timezone(timedelta(hours=8))).timestamp()
    record = {
        "created_at": now,
        "content": "this must never be returned",
        "metadata": {"llm": {
            "model": "owner:deepseek/example",
            "prompt_tokens": 1000,
            "cached_tokens": 100,
            "time_to_first_token_ms": 250,
            "context_token_estimate_v1": {
                "estimate_total": 900,
                "system": {"soul": 10, "memory": 20, "platform": 30, "runtime": 40, "skills": 50},
                "tools_schema": 60,
                "history": {"user": 70, "assistant_text": 80, "assistant_reasoning": 90, "tool_calls": 100, "tool_results": 110, "summary": 120, "images": 130},
                "wire_overhead_estimate": 140,
            },
        }},
    }
    result = _aggregate(_FakeRedis({b"message:test": json.dumps(record)}), 1, "")

    assert result["overview"]["requests"] == 1
    assert result["overview"]["telemetry_coverage"] == 1.0
    assert result["accuracy"]["provider_minus_estimate_p50"] == 100
    assert result["models"][0]["model"] == "deepseek/example"
    assert sum(row["tokens"] for row in result["budget"]) == 1050
    assert "this must never be returned" not in json.dumps(result)
