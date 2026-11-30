"""Canonical supported US equity and ETF symbol lists for paper/research workflows."""
from __future__ import annotations

import re

# Curated liquid US ETFs and large-cap equities for bounded IEX research workflows.
# Index ETFs appear first for UI selectors; every ticker is unambiguous in English text.
SUPPORTED_RESEARCH_SYMBOLS: tuple[str, ...] = (
    # Broad market index ETFs
    "SPY",
    "QQQ",
    "IWM",
    "DIA",
    # Major SPDR sector and macro ETFs
    "XLF",
    "XLK",
    "XLE",
    "XLV",
    "XLI",
    "XLP",
    "XLU",
    "XLY",
    "XLB",
    "XLRE",
    "XLC",
    "SMH",
    "TLT",
    "GLD",
    "SLV",
    "EEM",
    # Liquid large-cap US equities
    "AAPL",
    "MSFT",
    "NVDA",
    "AMZN",
    "GOOGL",
    "GOOG",
    "META",
    "TSLA",
    "AMD",
    "AVGO",
    "NFLX",
    "JPM",
    "BAC",
    "WMT",
    "XOM",
    "UNH",
    "PLTR",
    "MU",
    "INTC",
    "ORCL",
    "CRM",
)

SUPPORTED_RESEARCH_SYMBOL_SET: frozenset[str] = frozenset(SUPPORTED_RESEARCH_SYMBOLS)

# Default liquid ETF universe for Alpha Center multi-symbol daily research cycles.
DEFAULT_ALPHA_UNIVERSE: tuple[str, ...] = (
    "SPY",
    "QQQ",
    "IWM",
    "DIA",
    "XLF",
    "XLK",
    "XLE",
    "XLV",
)

TICKER_RE = re.compile(r"^[A-Z]{1,5}(?:\.[A-Z])?$")


def validate_research_symbol(symbol: str) -> str:
    """Normalize and validate a symbol against the supported US equity/ETF whitelist."""
    cleaned = str(symbol or "").strip().upper()
    if cleaned not in SUPPORTED_RESEARCH_SYMBOL_SET:
        sample = ", ".join(SUPPORTED_RESEARCH_SYMBOLS[:8])
        raise ValueError(
            f"Unsupported symbol {cleaned or symbol!r}. Supported US equities/ETFs include "
            f"{sample}, sector ETFs, and major large-cap stocks."
        )
    return cleaned


def validate_alpha_universe_symbol(symbol: str) -> str:
    """Normalize and validate a ticker symbol for Alpha Center multi-symbol daily data."""
    cleaned = str(symbol or "").strip().upper()
    if not TICKER_RE.match(cleaned):
        raise ValueError(f"Invalid ticker symbol {symbol!r}; expected 1-5 uppercase letters")
    return cleaned
