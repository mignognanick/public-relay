from datetime import date
from decimal import Decimal
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from quant_engine.backtesting.symbols import validate_research_symbol

ALLOWED_RESEARCH_LOOKBACK_DAYS: tuple[int, ...] = (30, 60, 90, 120, 180)
DEFAULT_RESEARCH_LOOKBACK_DAYS: int = 60
MAX_RESEARCH_LOOKBACK_DAYS: int = 180
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def parse_research_lookback_days(value: object) -> int:
    """Parse, clamp to the 180-day cap, and validate a research lookback window."""
    if value is None:
        return DEFAULT_RESEARCH_LOOKBACK_DAYS
    if isinstance(value, bool):
        raise ValueError(
            "lookback_days must be one of 30, 60, 90, 120, or 180 calendar days"
        )
    if isinstance(value, int):
        days = value
    elif isinstance(value, str):
        cleaned = value.strip()
        if not _INT_STR_RE.match(cleaned):
            raise ValueError(
                "lookback_days must be one of 30, 60, 90, 120, or 180 calendar days"
            )
        days = int(cleaned)
    else:
        raise ValueError(
            "lookback_days must be one of 30, 60, 90, 120, or 180 calendar days"
        )
    if days <= 0:
        raise ValueError(
            "lookback_days must be one of 30, 60, 90, 120, or 180 calendar days"
        )
    if days > MAX_RESEARCH_LOOKBACK_DAYS:
        days = MAX_RESEARCH_LOOKBACK_DAYS
    if days not in ALLOWED_RESEARCH_LOOKBACK_DAYS:
        raise ValueError(
            "lookback_days must be one of 30, 60, 90, 120, or 180 calendar days"
        )
    return days


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Parameters(Model):
    opening_minutes: Literal[5, 15, 30] = 15
    ema_period: int = Field(default=20, ge=5, le=50, strict=True)
    stop_pct: Decimal = Field(default=Decimal('0.30'), ge=Decimal('0.05'), le=Decimal('2'), decimal_places=2)
    target_r: Decimal = Field(default=Decimal('2'), ge=Decimal('.5'), le=Decimal('5'), decimal_places=2)
    max_entries: int = Field(default=3, ge=1, le=5, strict=True)
    # Each side pays half the spread plus slippage and a per-share commission.
    spread_bps: Decimal = Field(default=Decimal('1'), ge=0, le=100, decimal_places=2)
    slippage_bps: Decimal = Field(default=Decimal('1'), ge=0, le=100, decimal_places=2)
    commission_per_share: Decimal = Field(default=Decimal('.005'), ge=0, le=1, decimal_places=4)
    short_borrow_bps_annual: Decimal = Field(default=Decimal('100'), ge=0, le=10000, decimal_places=2)
    initial_equity: Decimal = Field(default=Decimal('100000'), ge=1000, le=10000000, decimal_places=2)


class RunRequest(Model):
    request_id: UUID
    dataset_id: str = Field(pattern=r'^[a-f0-9]{64}$')
    strategy_id: str = Field(min_length=1, max_length=100)
    template: Literal['orb_bull', 'orb_bear', 'vwap_bull', 'vwap_bear']
    split_date: date
    parameters: Parameters = Field(default_factory=Parameters)


class Upload(Model):
    symbol: str = Field(min_length=1, max_length=10)
    source: str = Field(min_length=3, max_length=300)
    kind: Literal['historical', 'synthetic'] = 'historical'
    csv: str = Field(min_length=1, max_length=3000000)

    @field_validator('symbol')
    @classmethod
    def check_symbol(cls, value: str) -> str:
        return validate_research_symbol(value)


class AlpacaImport(Model):
    symbol: str = Field(min_length=1, max_length=10)
    start: date | None = None
    end: date | None = None
    lookback_days: int | None = None

    @field_validator('symbol')
    @classmethod
    def check_symbol(cls, value: str) -> str:
        return validate_research_symbol(value)

    @field_validator('start', 'end', mode='before')
    @classmethod
    def empty_date_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator('lookback_days', mode='before')
    @classmethod
    def check_lookback_days(cls, value: object) -> int | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return parse_research_lookback_days(value)

    @model_validator(mode='after')
    def check_window(self) -> 'AlpacaImport':
        has_start = self.start is not None
        has_end = self.end is not None
        if has_start != has_end:
            raise ValueError('Provide both start and end dates, or omit both to use lookback_days')
        if has_start and self.lookback_days is not None:
            raise ValueError('Provide either start and end dates or lookback_days, not both')
        if not has_start and self.lookback_days is None:
            self.lookback_days = DEFAULT_RESEARCH_LOOKBACK_DAYS
        return self
