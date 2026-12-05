from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

Regime = Literal['strong_bullish', 'bullish', 'sideways', 'bearish', 'strong_bearish']
REGIMES = ['strong_bullish', 'bullish', 'sideways', 'bearish', 'strong_bearish']


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Instrument(Model):
    symbol: str = Field(pattern=r'^[A-Z][A-Z0-9.]{0,9}$')
    indicator_version: str = Field(default='qe-regime-v1', min_length=1, max_length=64)
    timeframe: str = Field(default='5', min_length=1, max_length=10)
    max_age_seconds: int = Field(default=900, ge=60, le=1800)
    override: Regime | None = None
    override_until: datetime | None = None

    @field_validator('override_until')
    @classmethod
    def aware(cls, value):
        if value is not None and value.tzinfo is None:
            raise ValueError('Override expiration requires timezone')
        return value

    @model_validator(mode='after')
    def paired(self):
        if bool(self.override) != bool(self.override_until):
            raise ValueError('Manual override needs an expiration')
        return self


class Strategy(Model):
    id: str = Field(pattern=r'^[A-Za-z0-9_.:-]{1,64}$')
    name: str = Field(min_length=1, max_length=100)
    enabled: StrictBool = False
    instruments: list[str] = Field(default_factory=lambda:['SPY'], min_length=1, max_length=16)
    regimes: list[Regime] = Field(default_factory=lambda:['bullish','strong_bullish'], min_length=1, max_length=5)
    directions: list[Literal['long','short']] = Field(default_factory=lambda:['long'], min_length=1, max_length=2)
    allow_high_volatility: StrictBool = False
    max_contracts: int = Field(default=1, ge=1, le=5, strict=True)
    evidence: str = Field(default='', max_length=2000)
    held_out_trades: int = Field(default=0, ge=0, strict=True)
    costs_reviewed: StrictBool = False

    @model_validator(mode='after')
    def approved_evidence(self):
        if self.enabled and (self.held_out_trades < 30 or not self.costs_reviewed or len(self.evidence.strip()) < 10):
            raise ValueError('Enabling requires 30 held-out trades, reviewed costs and an evidence reference')
        return self


class Configuration(Model):
    paused: StrictBool = True
    instruments: list[Instrument] = Field(default_factory=lambda:[Instrument(symbol='SPY'),Instrument(symbol='QQQ')], min_length=1, max_length=16)
    strategies: list[Strategy] = Field(default_factory=list, max_length=100)

    @model_validator(mode='after')
    def unique(self):
        symbols = [i.symbol for i in self.instruments]
        ids = [s.id for s in self.strategies]
        if len(set(symbols)) != len(symbols) or len(set(ids)) != len(ids):
            raise ValueError('Duplicate instrument or strategy')
        if any(set(s.instruments)-set(symbols) for s in self.strategies):
            raise ValueError('Every strategy instrument must be configured')
        return self


class Change(Model):
    version: int = Field(ge=0, strict=True)
    configuration: Configuration
    reason: str = Field(min_length=3, max_length=500)


class Event(Model):
    event_id: str = Field(pattern=r'^[A-Za-z0-9_.:@/+-]{1,128}$')
    symbol: str = Field(pattern=r'^[A-Z][A-Z0-9.]{0,9}$')
    timestamp: datetime
    kind: Literal['regime','signal']
    indicator_version: str | None = Field(default=None, max_length=64)
    timeframe: str | None = Field(default=None, max_length=10)
    regime: Regime | None = None
    high_volatility: StrictBool | None = None
    strategy_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_.:-]{1,64}$')
    intent: Literal['entry','exit'] | None = None
    direction: Literal['long','short'] | None = None
    position_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_.:@/+-]{1,128}$')
    underlying_price: Decimal | None = Field(default=None, gt=0, le=1000000, allow_inf_nan=False)

    @field_validator('timestamp')
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None:
            raise ValueError('Timestamp requires timezone')
        return value.astimezone(timezone.utc)

    @model_validator(mode='after')
    def shape(self):
        if self.kind == 'regime':
            if self.regime is None or self.high_volatility is None or not self.indicator_version or not self.timeframe:
                raise ValueError('Regime, volatility, version and timeframe are required')
            if self.intent or self.strategy_id or self.position_id or self.direction:
                raise ValueError('Regime messages cannot contain trade instructions')
        else:
            if not self.strategy_id or not self.intent:
                raise ValueError('Strategy and explicit intent required')
            if self.intent == 'entry' and (not self.direction or self.position_id):
                raise ValueError('Entry requires direction; its event ID becomes the position ID')
            if self.intent == 'exit' and not self.position_id:
                raise ValueError('Exit must reference the original entry event ID')
        return self
