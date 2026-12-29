"""Settings. Safety limits are module constants: environment variables can only tighten them."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# --- hard limits (not configurable upward) ---
MAX_CONTRIBUTED_CAD = 50.0
MAX_RISK_PER_TRADE = 0.01
MAX_DAILY_LOSS_CAD = 1.0
MAX_POSITIONS = 1
MAX_ENTRIES_PER_DAY = 2
MAX_DRAWDOWN_HALT = 0.20         # from the equity peak; needs a manual resume

BAR = 21600                      # 6-hour bars
FX_PRODUCT = "USDC-CAD"          # the only CAD market on Coinbase
PRODUCTS = ("BTC-USDC", "ETH-USDC", "SOL-USDC", "LINK-USDC", "LTC-USDC", "ADA-USDC")
WAIVER_PHRASE = "I ACCEPT THIS STRATEGY IS UNPROVEN AND MAY LOSE MY MONEY"
AUTH_PHRASE = "I AUTHORIZE LIVE TRADING WITH UP TO 50 CAD"


def _env(name: str, default: float, cap: float) -> float:
    v = float(os.getenv(name, default))
    if not 0 < v <= cap:
        raise ValueError(f"{name}={v} is outside the allowed range (0, {cap}]")
    return v


@dataclass(frozen=True)
class Settings:
    mode: str = field(default_factory=lambda: os.getenv("BOT_MODE", "paper"))
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("BOT_DATA_DIR", "data")))
    key_file: str = field(default_factory=lambda: os.getenv("COINBASE_KEY_FILE", ""))
    capital_cad: float = field(default_factory=lambda: _env("CAPITAL_CAD", 50.0, MAX_CONTRIBUTED_CAD))
    risk_pct: float = field(default_factory=lambda: _env("RISK_PER_TRADE", 0.01, MAX_RISK_PER_TRADE))
    daily_loss_cad: float = field(default_factory=lambda: _env("DAILY_LOSS_CAD", 1.0, MAX_DAILY_LOSS_CAD))
    enable_binance: bool = field(default_factory=lambda: os.getenv("ENABLE_BINANCE_DATA", "0") == "1")
    min_rr: float = 1.5
    min_notional: float = 1.5     # above Coinbase's 1 USDC minimum so exits stay sellable
    max_quote_age: float = 20.0   # seconds
    max_divergence: float = 0.01  # vs independent sources
    max_spread: float = 0.003
    min_depth: float = 5000.0     # USDC resting within 0.5% of mid, each side
    tick_seconds: float = 5.0

    def __post_init__(self):
        if self.mode not in ("paper", "live"):
            raise ValueError("BOT_MODE must be 'paper' or 'live'")
