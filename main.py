import json
import logging
import math
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from eth_account import Account
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("BtcDCAGridBot")

HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"


def parse_float(env_name: str, default: float) -> float:
    raw = os.getenv(env_name)
    if raw is None:
        return float(default)
    cleaned = raw.strip().strip("'").strip('"').strip()
    if not cleaned:
        return float(default)
    try:
        return float(cleaned)
    except ValueError:
        match = re.search(r"[-+]?\d+(?:\.\d+)?", cleaned)
        if match:
            return float(match.group(0))
        return float(default)


def parse_int(env_name: str, default: int) -> int:
    return int(round(parse_float(env_name, float(default))))


def parse_bool(env_name: str, default: bool) -> bool:
    raw = os.getenv(env_name)
    if raw is None:
        return default
    cleaned = raw.strip().strip("'").strip('"').strip().lower()
    if cleaned in ("1", "true", "yes", "on", "sim"):
        return True
    if cleaned in ("0", "false", "no", "off", "nao", "não"):
        return False
    return default


def calc_valid_sz(price: float, notional_usd: float, min_notional: float) -> float:
    if price <= 0:
        return 0.0
    target_notional = max(notional_usd, min_notional)
    sz = math.ceil((target_notional / price) * 100000.0) / 100000.0
    while (sz * price) < min_notional:
        sz = round(sz + 0.00001, 5)
    return round(sz, 5)


@dataclass
class BotConfig:
    symbol: str = "BTC"
    dry_run: bool = False
    use_live_price_feed: bool = True
    bankroll_usd: float = 108.0
    max_leverage: float = 2.0
    min_order_notional: float = 10.0
    slice_notional: float = 10.0
    max_open_slices: int = 8

    # Parâmetros do grid e defesa
    grid_step_pct: float = 0.008
    take_profit_pct: float = 0.030
    early_exit_min_profit_pct: float = 0.015
    early_fade_min_profit_pct: float = 0.006
    early_fade_peak_drop_ratio: float = 0.35
    stop_loss_pct: float = 0.012
    max_open_loss_usd: float = 6.00
    require_bullish_trend_for_grid: bool = True
    trend_timeframe_min_samples: int = 21

    # Faixa do índice composto (0 a 100; entrada liberada de 80 a 100)
    entry_score_min: float = 80.0
    entry_score_max: float = 100.0
    require_score_for_entry: bool = True

    # Módulo Sniper isolado ($20 reservados, 1 posição por vez, alavancagem até 5x)
    sniper_enabled: bool = True
    sniper_budget_usd: float = 20.0
    sniper_max_leverage: float = 5.0
    sniper_max_open_slices: int = 1
    sniper_min_score: float = 90.0
    sniper_min_trend_eff: float = 32.0
    sniper_min_slope_pct: float = 0.05
    sniper_take_profit_pct: float = 0.012
    sniper_quick_exit_min_pct: float = 0.004
    sniper_peak_drawback_ratio: float = 0.35
    sniper_fast_drop_pct: float = 0.0035
    sniper_one_sample_drop_pct: float = 0.0018
    sniper_trend_break_exit: bool = True

    # Indicadores técnicos
    ema_fast_period: int = 9
    ema_mid_period: int = 21
    bb_period: int = 20
    bb_std_mult: float = 2.0
    atr_period: int = 14

    fee_rate_per_side: float = 0.00045
    min_net_profit_per_slice_usd: float = 0.02

    # Travas de proteção
    cooldown_seconds: int = 30
    max_cycle_drawdown_usd: float = 10.00
    min_free_margin_usd: float = 35.00
    loop_sleep_seconds: int = 10
    max_history_items: int = 200
    max_price_history: int = 250

    # Credenciais Hyperliquid
    hl_private_key: str = ""
    hl_account_address: str = ""
    hl_use_testnet: bool = False


@dataclass
class GridSlice:
    slice_id: int
    entry_price: float
    notional_usd: float
    size_coin: float
    opened_at: float
    peak_pnl_pct: float = 0.0
    strategy_tag: str = "GRID"
    leverage_used: float = 2.0


@dataclass
class BotState:
    emergency_paused: bool = False
    sniper_paused: bool = False
    cash_pnl_usd: float = 0.0
    realized_fees_usd: float = 0.0
    total_buys: int = 0
    total_sells: int = 0
    last_entry_ts: float = 0.0
    last_anchor_price: Optional[float] = None
    last_spread_pct: Optional[float] = None
    last_block_reason: Optional[str] = None
    composite_score: float = 0.0
    score_breakdown: Dict[str, float] = field(
        default_factory=lambda: {
            "trend_35": 0.0,
            "momentum_25": 0.0,
            "flow_20": 0.0,
            "risk_20": 0.0,
        }
    )
    last_indicators: Dict[str, Optional[float]] = field(
        default_factory=lambda: {
            "ema_fast": None,
            "ema_mid": None,
            "bb_percent_b": None,
            "atr_pct": None,
            "spread_pct": None,
        }
    )
    slices: List[GridSlice] = field(default_factory=list)
    price_history: List[float] = field(default_factory=list)
    recent_events: List[str] = field(default_factory=list)

    # Estado isolado do Módulo Sniper
    sniper_status: str = "AGUARDANDO_TENDENCIA_FORTE"
    sniper_block_reason: Optional[str] = "Aguardando tendência forte"
    sniper_chosen_leverage: float = 1.0
    sniper_cash_pnl_usd: float = 0.0
    sniper_buys: int = 0
    sniper_sells: int = 0
    sniper_last_entry_ts: float = 0.0
    sniper_trend_score: float = 0.0
    sniper_trend_label: str = "NEUTRO"
    sniper_trend_eff: Optional[float] = None
    sniper_slope_pct: float = 0.0
    sniper_ema_aligned: bool = False

    def record_price(self, price: float, max_prices: int = 250) -> None:
        self.price_history.append(price)
        if len(self.price_history) > max_prices:
            del self.price_history[:-max_prices]

    def record_event(self, msg: str, max_items: int = 200) -> None:
        self.recent_events.append(msg)
        if len(self.recent_events) > max_items:
            del self.recent_events[:-max_items]


def calc_rsi(values: List[float], period: int = 14) -> Optional[float]:
    if len(values) < period + 1:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(-period, 0):
        diff = values[i] - values[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses += abs(diff)
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def calc_trend_strength(values: List[float], period: int = 14) -> Optional[float]:
    if len(values) < period + 1:
        return None
    window = values[-(period + 1):]
    net_move = abs(window[-1] - window[0])
    total_path = sum(abs(window[i] - window[i - 1]) for i in range(1, len(window)))
    if total_path == 0:
        return 0.0
    return round((net_move / total_path) * 100.0, 2)


def evaluate_anchor_signal(
    price: float,
    anchor: Optional[float],
    hist: List[float],
    ema_fast: Optional[float],
    ema_mid: Optional[float],
    bb_pct_b: Optional[float],
    atr_pct: Optional[float],
) -> Dict[str, Any]:
    rsi = calc_rsi(hist, 14)
    efficiency = calc_trend_strength(hist, 14)
    slope_pct = ((hist[-1] - hist[-5]) / hist[-5] * 100.0) if len(hist) >= 5 and hist[-5] > 0 else 0.0

    if anchor is None or anchor <= 0 or ema_fast is None or ema_mid is None:
        return {"action": "NEUTRO", "rsi": rsi, "trend_eff": efficiency, "slope_pct": round(slope_pct, 4)}

    is_exhausted_top = (rsi is not None and rsi >= 78.0) or (bb_pct_b is not None and bb_pct_b > 1.08)
    is_strong_up = (ema_fast >= ema_mid) and (slope_pct > 0.05) and (efficiency is not None and efficiency >= 28.0)
    is_strong_down = (ema_fast < ema_mid) and (slope_pct < -0.08) and (efficiency is not None and efficiency >= 35.0)
    is_sideways = (efficiency is not None and efficiency < 18.0) and (atr_pct is not None and atr_pct < 0.03)

    if is_exhausted_top:
        action = "SEGURA_ESTICADO"
