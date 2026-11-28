from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Intent(Model):
    text: str = Field(min_length=3, max_length=12000)
    portfolio: Literal["day", "swing", "long_term"] = "day"


class Decision(Model):
    request_id: UUID
    revision: int = Field(ge=0, strict=True)
    action: Literal["approve", "adjust", "dismiss", "snooze"]
    reason: str = Field(min_length=3, max_length=500)
    confirmed: StrictBool = False
    snooze_until: datetime | None = None
    adjustments: dict = Field(default_factory=dict)

    @field_validator("snooze_until")
    @classmethod
    def aware(cls, value):
        if value is not None and value.tzinfo is None:
            raise ValueError("Include an explicit timezone")
        return value


class Point(Model):
    time: datetime
    available_at: datetime
    value: Decimal = Field(allow_inf_nan=False, max_digits=24, decimal_places=8)

    @model_validator(mode="after")
    def timing(self):
        if (
            self.time.tzinfo is None
            or self.available_at.tzinfo is None
            or self.available_at < self.time
        ):
            raise ValueError(
                "Points require aware timestamps and cannot be available before their time"
            )
        return self


class VisualEvent(Model):
    id: UUID
    source: Literal["native_python", "tradingview_webhook", "broker_adapter"]
    symbol: str = Field(pattern=r"^[A-Z0-9.\-]{1,16}$")
    strategy_id: str = Field(min_length=1, max_length=100)
    strategy_version: str = Field(min_length=1, max_length=100)
    timestamp: datetime
    available_at: datetime
    market_regime: str = Field(max_length=100)
    configuration_version: int = Field(ge=0, strict=True)
    data_as_of: datetime
    data_kind: Literal["actual", "historical", "delayed", "simulated"]
    kind: Literal[
        "entry_signal", "exit_signal", "fill", "rejected", "stop", "target", "indicator"
    ]
    reasoning: str = Field(min_length=1, max_length=2000)
    risk_decision: Literal["approved", "rejected", "not_evaluated"]
    indicators: dict[str, Decimal] = Field(default_factory=dict, max_length=40)
    levels: dict[str, Decimal] = Field(default_factory=dict, max_length=20)
    trendlines: dict[str, list[Point]] = Field(default_factory=dict, max_length=5)
    broker_result: dict = Field(default_factory=dict)
    price: Decimal | None = Field(
        default=None, gt=0, allow_inf_nan=False, max_digits=24, decimal_places=8
    )

    @model_validator(mode="after")
    def temporal(self):
        now = datetime.now(timezone.utc)
        for t in (self.timestamp, self.available_at, self.data_as_of):
            if t.tzinfo is None or t > now:
                raise ValueError(
                    "Event timestamps must be timezone-aware and not in the future"
                )
        if self.available_at < self.timestamp or self.data_as_of > self.available_at:
            raise ValueError("Event/data cannot be known before their timestamp")
        if self.source == "tradingview_webhook" and self.kind == "fill":
            raise ValueError("TradingView signals cannot attest broker fills")
        if self.kind == "fill" and (
            self.source != "broker_adapter" or not self.broker_result.get("order_id")
        ):
            raise ValueError("Broker fills require adapter provenance and an order ID")
        for value in [*self.indicators.values(), *self.levels.values()]:
            if not value.is_finite() or abs(value) > Decimal("1e12"):
                raise ValueError("Indicator/level values must be finite and bounded")
        if any(len(points) > 100 for points in self.trendlines.values()):
            raise ValueError("At most 100 points per trendline")
        return self


EvidenceText = Annotated[str, Field(min_length=1, max_length=4000)]


class AgentMemo(Model):
    agent: Literal["market", "research", "investment", "alpha", "tax", "risk"]
    title: str = Field(min_length=3, max_length=150)
    summary: str = Field(min_length=3, max_length=3000)
    evidence: list[EvidenceText] = Field(min_length=1, max_length=20)
    risks: list[EvidenceText] = Field(min_length=1, max_length=20)
    affected_strategies: list[str] = Field(default_factory=list, max_length=200)
    estimated_cost_usd: Decimal | None = Field(
        default=None, ge=0, le=10000, decimal_places=2
    )
    expires_at: datetime
    configuration_version: int = Field(ge=0, strict=True)
