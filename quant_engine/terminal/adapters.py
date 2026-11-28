"""Native Python / TradingView bridge contract. Records observations, never orders.

TradingView webhooks cannot carry the dashboard user's Authorization header directly.
Use an authenticated integration bridge to validate its own webhook secret, translate
only these explicit fields, and POST with an existing owner session. Never send a
broker key or expose the dashboard login token inside a Pine script.
"""

from quant_engine.terminal.models import VisualEvent


def native_event(**fields):
    return VisualEvent.model_validate({**fields, "source": "native_python"}).model_dump(
        mode="json"
    )


def tradingview_event(payload):
    allowed = set(VisualEvent.model_fields) - {"source", "broker_result"}
    if set(payload) - allowed:
        raise ValueError("Unsupported webhook fields; use the visualization schema")
    return VisualEvent.model_validate(
        {**payload, "source": "tradingview_webhook", "broker_result": {}}
    ).model_dump(mode="json")
