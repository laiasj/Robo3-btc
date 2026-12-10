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
    elif is_strong_down:
        action = "TRAVA_QUEDA"
    elif is_strong_up:
        action = "ACOMPANHA_ALTA"
    elif is_sideways:
        action = "LATERAL_COMPRIMIDO"
    else:
        action = "NEUTRO"

    return {
        "action": action,
        "rsi": rsi,
        "trend_eff": efficiency,
        "slope_pct": round(slope_pct, 4),
    }


def calc_ema(values: List[float], period: int) -> Optional[float]:
    if not values or period <= 0:
        return None
    if len(values) < period:
        return round(sum(values) / len(values), 4)
    k = 2.0 / (period + 1.0)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return round(ema, 4)


def calc_bollinger_percent_b(values: List[float], period: int, std_mult: float) -> Optional[float]:
    if len(values) < period:
        return None
    window = values[-period:]
    mean = sum(window) / period
    variance = sum((x - mean) ** 2 for x in window) / period
    std = math.sqrt(variance)
    if std == 0:
        return 0.5
    upper = mean + std_mult * std
    lower = mean - std_mult * std
    band_width = upper - lower
    if band_width == 0:
        return 0.5
    return round((values[-1] - lower) / band_width, 4)


def calc_atr_pct(values: List[float], period: int) -> Optional[float]:
    if len(values) < 2:
        return None
    diffs = [abs(values[i] - values[i - 1]) for i in range(1, len(values))]
    window = diffs[-period:] if len(diffs) >= period else diffs
    atr = sum(window) / len(window)
    last_px = values[-1]
    if last_px <= 0:
        return None
    return round((atr / last_px) * 100.0, 4)


class BtcDCAGridEngine:
    def __init__(self, config: BotConfig):
        self.cfg = config
        self.state = BotState()
        self._next_slice_id = 1
        self._sim_step = 0
        self.exchange: Optional[Exchange] = None
        self._rate_limit_backoff: float = 5.0

    @property
    def max_notional_allowed(self) -> float:
        return self.cfg.bankroll_usd * self.cfg.max_leverage

    @property
    def grid_slices(self) -> List[GridSlice]:
        return [s for s in self.state.slices if s.strategy_tag != "SNIPER"]

    @property
    def sniper_slices(self) -> List[GridSlice]:
        return [s for s in self.state.slices if s.strategy_tag == "SNIPER"]

    @property
    def current_notional(self) -> float:
        return sum(s.notional_usd for s in self.state.slices)

    @property
    def sniper_notional(self) -> float:
        return sum(s.notional_usd for s in self.sniper_slices)

    @property
    def margin_used_est(self) -> float:
        grid_margin = sum(s.notional_usd / max(s.leverage_used or self.cfg.max_leverage, 1.0) for s in self.grid_slices)
        sniper_margin = sum(s.notional_usd / max(s.leverage_used or 1.0, 1.0) for s in self.sniper_slices)
        return grid_margin + sniper_margin

    @property
    def free_margin_est(self) -> float:
        return max(0.0, (self.cfg.bankroll_usd + self.state.cash_pnl_usd) - self.margin_used_est)

    def round_trip_fee_usd(self, notional_usd: float) -> float:
        return notional_usd * self.cfg.fee_rate_per_side * 2.0

    def _open_unrealized_net_usd(self) -> float:
        if not self.state.price_history:
            return 0.0
        price = self.state.price_history[-1]
        total = 0.0
        for s in self.state.slices:
            gross_pct = (price - s.entry_price) / s.entry_price
            total += s.notional_usd * gross_pct - self.round_trip_fee_usd(s.notional_usd)
        return total

    def score_in_entry_band(self) -> bool:
        return self.cfg.entry_score_min <= self.state.composite_score <= self.cfg.entry_score_max

    def set_emergency_pause(self, paused: bool) -> None:
        self.state.emergency_paused = paused
        if paused:
            self.state.last_block_reason = "PAUSA DE EMERGÊNCIA ATIVA"
            self.state.sniper_status = "PAUSADO_EMERGENCIA"
            self.state.record_event("EMERGÊNCIA: Novas compras travadas pelo botão do painel.", self.cfg.max_history_items)
        else:
            self.state.last_block_reason = None
            if not self.state.sniper_paused:
                self.state.sniper_status = "AGUARDANDO_TENDENCIA_FORTE"
            self.state.record_event("RETOMADA: Pausa de emergência desativada.", self.cfg.max_history_items)

    def set_sniper_pause(self, paused: bool) -> None:
        self.state.sniper_paused = paused
        if paused:
            self.state.sniper_status = "PAUSADO_SNIPER"
            self.state.sniper_block_reason = "Módulo Sniper pausado manualmente"
            self.state.record_event("SNIPER: Módulo Sniper ($20) pausado no painel.", self.cfg.max_history_items)
        else:
            self.state.sniper_status = "AGUARDANDO_TENDENCIA_FORTE"
            self.state.sniper_block_reason = None
            self.state.record_event("SNIPER: Módulo Sniper ($20) ativado no painel.", self.cfg.max_history_items)

    def _build_exchange(self) -> Exchange:
        if not self.cfg.hl_private_key or not self.cfg.hl_account_address:
            raise ValueError("Defina HL_API_PRIVATE_KEY e HL_ACCOUNT_ADDRESS nas variáveis de ambiente para DRY_RUN=false.")
        wallet = Account.from_key(self.cfg.hl_private_key)
        base_url = constants.TESTNET_API_URL if self.cfg.hl_use_testnet else constants.MAINNET_API_URL
        return Exchange(wallet=wallet, base_url=base_url, account_address=self.cfg.hl_account_address)

    def _post_info(self, payload: Dict[str, Any], timeout: float = 6.0) -> Any:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            HYPERLIQUID_INFO_URL,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def fetch_hyperliquid_book_data(self) -> Optional[Dict[str, float]]:
        try:
            book = self._post_info({"type": "l2Book", "coin": self.cfg.symbol})
            if not isinstance(book, dict):
                return None
            levels = book.get("levels")
            if not levels or len(levels) < 2:
                return None
            bids = levels[0]
            asks = levels[1]
            if not bids or not asks:
                return None
            best_bid = float(bids[0]["px"])
            best_ask = float(asks[0]["px"])
            if best_bid <= 0 or best_ask <= 0:
                return None
            mid = (best_bid + best_ask) / 2.0
            spread_pct = ((best_ask - best_bid) / mid) * 100.0
            self._rate_limit_backoff = 5.0
            return {
                "price": round(mid, 4),
                "spread_pct": round(spread_pct, 4),
            }
        except Exception as exc:
            if "429" in str(exc):
                self._rate_limit_backoff = min(self._rate_limit_backoff * 1.5, 45.0)
                time.sleep(min(self._rate_limit_backoff, 10.0))
            logger.debug("Falha ao consultar l2Book (%s): %s", self.cfg.symbol, exc)
            return None

    def fetch_simulated_price(self) -> float:
        self._sim_step += 1
        base_price = self.state.price_history[-1] if self.state.price_history else 50000.0
        wave = math.sin(self._sim_step * 0.12) * (base_price * 0.001)
        ripple = math.cos(self._sim_step * 0.45) * (base_price * 0.00025)
        return round(base_price + wave + ripple, 4)

    def _compute_composite_score(
        self,
        ema_fast: Optional[float],
        ema_mid: Optional[float],
        bb_pct_b: Optional[float],
        atr_pct: Optional[float],
        spread_pct: Optional[float],
    ) -> float:
        hist = self.state.price_history
        last_px = hist[-1]

        trend_score = 18.0
        if ema_fast is not None and ema_mid is not None and ema_mid > 0:
            diff_pct = ((last_px - ema_mid) / ema_mid) * 100.0
            if ema_fast >= ema_mid and diff_pct >= -1.2:
                trend_score = 32.0
            elif abs(diff_pct) <= 2.0:
                trend_score = 26.0
            else:
                trend_score = 16.0

        mom_score = 12.0
        if len(hist) >= 4:
            short_slope = (last_px - hist[-4]) / hist[-4] * 100.0
            if short_slope >= 0:
                mom_score += 7.0
            elif short_slope >= -0.8:
                mom_score += 5.0
        if bb_pct_b is not None:
            if 0.15 <= bb_pct_b <= 0.85:
                mom_score += 15.0
            elif 0.0 <= bb_pct_b <= 1.0:
                mom_score += 10.0
            else:
                mom_score += 6.0

        if spread_pct is None:
            flow_score = 15.0
        elif spread_pct <= 0.02:
            flow_score = 20.0
        elif spread_pct <= 0.05:
            flow_score = 16.0
        else:
            flow_score = 10.0

        if atr_pct is None:
            risk_score = 15.0
        elif 0.01 <= atr_pct <= 0.80:
            risk_score = 20.0
        elif atr_pct <= 1.40:
            risk_score = 15.0
        else:
            risk_score = 9.0

        total = round(min(100.0, max(0.0, trend_score + mom_score + flow_score + risk_score)), 2)
        self.state.score_breakdown = {
            "trend_35": round(min(35.0, trend_score), 2),
            "momentum_25": round(min(25.0, mom_score), 2),
            "flow_20": round(min(20.0, flow_score), 2),
            "risk_20": round(min(20.0, risk_score), 2),
        }
        self.state.composite_score = total
        return total

    def _update_sniper_trend_meter(self, price: float, anchor_info: Dict[str, Any]) -> None:
        ind = self.state.last_indicators
        ema_fast = ind.get("ema_fast")
        ema_mid = ind.get("ema_mid")
        bb_pct_b = ind.get("bb_percent_b")
        eff = anchor_info.get("trend_eff")
        slope = float(anchor_info.get("slope_pct") or 0.0)
        action = str(anchor_info.get("action") or "NEUTRO")

        ema_aligned = bool(ema_fast is not None and ema_mid is not None and ema_fast >= ema_mid and price >= ema_mid)
        self.state.sniper_ema_aligned = ema_aligned
        self.state.sniper_trend_eff = eff
        self.state.sniper_slope_pct = slope

        base_score = self.state.composite_score * 0.45

        ema_pts = 0.0
        if ema_fast is not None and ema_mid is not None and ema_mid > 0:
            if ema_aligned and price >= ema_fast:
                ema_pts = 25.0
            elif ema_aligned:
                ema_pts = 20.0
            elif ema_fast >= ema_mid or price >= ema_mid:
                ema_pts = 14.0

        eff_pts = 0.0
        if eff is not None:
            eff_pts = min(18.0, max(0.0, (eff / max(1.0, self.cfg.sniper_min_trend_eff)) * 14.0))
            if eff >= self.cfg.sniper_min_trend_eff:
                eff_pts = min(18.0, eff_pts + 4.0)

        slope_pts = 0.0
        if slope > 0:
            slope_pts = min(12.0, max(0.0, (slope / max(0.01, self.cfg.sniper_min_slope_pct)) * 9.0))
            if slope >= self.cfg.sniper_min_slope_pct:
                slope_pts = min(12.0, slope_pts + 3.0)

        meter = base_score + ema_pts + eff_pts + slope_pts

        if action == "TRAVA_QUEDA":
            meter *= 0.65
            label = "TRAVA_QUEDA"
        elif action == "LATERAL_COMPRIMIDO":
            meter *= 0.80
            label = "LATERAL_COMPRIMIDO"
        elif action == "SEGURA_ESTICADO" or (bb_pct_b is not None and bb_pct_b > 0.98):
            meter *= 0.88
            label = "ESTICADO"
        elif ema_aligned and eff is not None and eff >= self.cfg.sniper_min_trend_eff and slope >= self.cfg.sniper_min_slope_pct:
            label = "FORTE"
        elif ema_aligned or (eff is not None and eff >= 22.0) or slope > 0:
            label = "EM FORMACAO"
        else:
            label = "FRACO/NEUTRO"

        self.state.sniper_trend_score = round(max(0.0, min(100.0, meter)), 1)
        self.state.sniper_trend_label = label

    def _update_indicators(self, spread_pct: Optional[float]) -> bool:
        hist = self.state.price_history
        ema_fast = calc_ema(hist, self.cfg.ema_fast_period)
        ema_mid = calc_ema(hist, self.cfg.ema_mid_period)
        bb_pct_b = calc_bollinger_percent_b(hist, self.cfg.bb_period, self.cfg.bb_std_mult)
        atr_pct = calc_atr_pct(hist, self.cfg.atr_period)

        self.state.last_indicators = {
            "ema_fast": ema_fast,
            "ema_mid": ema_mid,
            "bb_percent_b": bb_pct_b,
            "atr_pct": atr_pct,
            "spread_pct": spread_pct,
        }

        self._compute_composite_score(ema_fast, ema_mid, bb_pct_b, atr_pct, spread_pct)

        if len(hist) < 6:
            return False
        recent_avg = sum(hist[-3:]) / 3.0
        prev_avg = sum(hist[-6:-3]) / 3.0
        ema_bearish = (ema_fast is not None and ema_mid is not None and ema_fast < ema_mid)
        step_drop = hist[-1] < hist[-2]
        return (recent_avg < prev_avg) or (ema_bearish and step_drop)

    def get_market_state(self) -> Dict[str, Any]:
        price: Optional[float] = None
        spread_pct: Optional[float] = None
        source = "simulado"

        if self.cfg.use_live_price_feed:
            live = self.fetch_hyperliquid_book_data()
            if live is not None:
                price = live["price"]
                spread_pct = live["spread_pct"]
                source = "hyperliquid_l2"

        if price is None:
            price = self.fetch_simulated_price()
            spread_pct = None
            source = "simulado"

        self.state.last_spread_pct = spread_pct
        self.state.record_price(price, self.cfg.max_price_history)
        turning_down = self._update_indicators(spread_pct)

        return {
            "price": price,
            "source": source,
            "momentum_turning_down": turning_down,
        }

    def sync_existing_positions(self) -> None:
        if not self.cfg.dry_run:
            self.exchange = self._build_exchange()
            lev_res = self.exchange.update_leverage(int(round(self.cfg.max_leverage)), self.cfg.symbol, is_cross=True)
            msg = f"MODO REAL ATIVO | {self.cfg.symbol} | Alavancagem {self.cfg.max_leverage:.1f}x | Resposta: {lev_res}"
            self.state.record_event(msg, self.cfg.max_history_items)
            logger.info(msg)
        else:
            logger.info(
                "Modo DRY_RUN=True | Ativo: %s | Banca: $%.2f | Fatia: $%.2f | Máx fatias: %d | Sniper: $%.2f (até %.1fx)",
                self.cfg.symbol,
                self.cfg.bankroll_usd,
                self.cfg.slice_notional,
                self.cfg.max_open_slices,
                self.cfg.sniper_budget_usd,
                min(self.cfg.max_leverage, self.cfg.sniper_max_leverage, 5.0),
            )

    def _send_real_order(self, is_buy: bool, price: float, notional_usd: float, reduce_only: bool) -> Dict[str, Any]:
        if self.exchange is None:
            raise RuntimeError("Cliente Exchange não inicializado.")
        sz = calc_valid_sz(price=price, notional_usd=notional_usd, min_notional=self.cfg.min_order_notional)
        if sz <= 0 or (sz * price) < self.cfg.min_order_notional:
            raise ValueError("Tamanho da ordem inválido ou abaixo do mínimo de $10.")
        raw_px = price * (1.0015 if is_buy else 0.9985)
        limit_px = float(round(raw_px))
        try:
            res = self.exchange.order(
                name=self.cfg.symbol,
                is_buy=is_buy,
                sz=sz,
                limit_px=limit_px,
                order_type={"limit": {"tif": "Ioc"}},
                reduce_only=reduce_only,
            )
        except Exception as exc:
            if "429" in str(exc):
                self._rate_limit_backoff = min(self._rate_limit_backoff * 1.5, 45.0)
                time.sleep(min(self._rate_limit_backoff, 10.0))
            raise
        self._rate_limit_backoff = 5.0
        statuses = (
            res.get("response", {})
            .get("data", {})
            .get("statuses", [])
            if isinstance(res, dict)
            else []
        )
        if not statuses:
            raise RuntimeError(f"Resposta sem status de execução na Hyperliquid: {res}")
        first = statuses[0]
        if isinstance(first, dict) and first.get("error"):
            raise RuntimeError(f"Ordem rejeitada pela Hyperliquid: {first['error']} | resp={res}")
        if isinstance(first, dict) and not first.get("filled") and not first.get("resting"):
            raise RuntimeError(f"Ordem IOC não preenchida na Hyperliquid: resp={res}")
        return res

    def _grid_trend_is_safe(self, price: float, anchor_info: Dict[str, Any]) -> bool:
        if not self.cfg.require_bullish_trend_for_grid:
            return True

        if len(self.state.price_history) < self.cfg.trend_timeframe_min_samples:
            return False

        ind = self.state.last_indicators
        ema_fast = ind.get("ema_fast")
        ema_mid = ind.get("ema_mid")
        if ema_fast is None or ema_mid is None:
            return False

        action = str(anchor_info.get("action") or "NEUTRO")
        if action in ("TRAVA_QUEDA", "SEGURA_ESTICADO"):
            return False

        return bool(ema_fast >= ema_mid and price >= ema_mid)

    def _can_open_new_slice(self, price: float, now: float, anchor_info: Dict[str, Any]) -> bool:
        if self.state.emergency_paused:
            self.state.last_block_reason = "PAUSA DE EMERGÊNCIA ATIVA"
            return False

        if self.state.cash_pnl_usd <= -abs(self.cfg.max_cycle_drawdown_usd):
            self.state.last_block_reason = f"Trava perda global (-${abs(self.cfg.max_cycle_drawdown_usd):.2f})"
            return False

        if self._open_unrealized_net_usd() <= -abs(self.cfg.max_open_loss_usd):
            self.state.last_block_reason = f"Trava perda aberta (-${abs(self.cfg.max_open_loss_usd):.2f})"
            return False

        if self.cfg.require_bullish_trend_for_grid and len(self.state.price_history) < self.cfg.trend_timeframe_min_samples:
            self.state.last_block_reason = f"Aquecendo tendência ({len(self.state.price_history)}/{self.cfg.trend_timeframe_min_samples} leituras)"
            return False

        if not self._grid_trend_is_safe(price, anchor_info):
            self.state.last_block_reason = "Trava tendência: grid só compra com EMA 9 >= EMA 21 e preço >= EMA 21"
            return False

        next_margin_used = self.margin_used_est + (self.cfg.slice_notional / max(self.cfg.max_leverage, 1.0))
        next_free_margin = (self.cfg.bankroll_usd + self.state.cash_pnl_usd) - next_margin_used
        if next_free_margin < self.cfg.min_free_margin_usd:
            self.state.last_block_reason = f"Trava margem livre (< ${self.cfg.min_free_margin_usd:.2f})"
            return False

        if self.cfg.require_score_for_entry and not self.score_in_entry_band():
            self.state.last_block_reason = f"Índice {self.state.composite_score:.1f} fora de {self.cfg.entry_score_min:.0f}-{self.cfg.entry_score_max:.0f}"
            return False

        if len(self.state.slices) >= self.cfg.max_open_slices:
            self.state.last_block_reason = f"Limite de {self.cfg.max_open_slices} fatias atingido"
            return False

        if self.cfg.slice_notional < self.cfg.min_order_notional:
            self.state.last_block_reason = f"Fatia abaixo de ${self.cfg.min_order_notional:.2f}"
            return False

        if self.current_notional + self.cfg.slice_notional > self.max_notional_allowed + 1e-9:
            self.state.last_block_reason = f"Teto de exposição (${self.max_notional_allowed:.2f}) atingido"
            return False

        if (now - self.state.last_entry_ts) < self.cfg.cooldown_seconds:
            self.state.last_block_reason = "Aguardando cooldown entre entradas"
            return False

        if self.state.last_anchor_price is None:
            self.state.last_block_reason = None
            return True

        drop_pct = (self.state.last_anchor_price - price) / self.state.last_anchor_price
        if drop_pct < self.cfg.grid_step_pct:
            self.state.last_block_reason = f"Queda {drop_pct*100:.2f}% < degrau {self.cfg.grid_step_pct*100:.2f}%"
            return False

        self.state.last_block_reason = None
        return True

    def _open_slice(self, price: float, now: float, source: str) -> None:
        sz = calc_valid_sz(price=price, notional_usd=self.cfg.slice_notional, min_notional=self.cfg.min_order_notional)
        actual_notional = round(sz * price, 4)
        if not self.cfg.dry_run:
            try:
                api_res = self._send_real_order(
                    is_buy=True,
                    price=price,
                    notional_usd=self.cfg.slice_notional,
                    reduce_only=False,
                )
                logger.info("Resposta ordem real BUY: %s", api_res)
            except Exception as exc:
                err_msg = f"Falha ordem real BUY @ {price:.2f}: {exc}"
                self.state.last_block_reason = str(exc)
                self.state.record_event(err_msg, self.cfg.max_history_items)
                logger.warning(err_msg)
                return

        s = GridSlice(
            slice_id=self._next_slice_id,
            entry_price=price,
            notional_usd=actual_notional,
            size_coin=sz,
            opened_at=now,
            strategy_tag="GRID",
            leverage_used=self.cfg.max_leverage,
        )
        self._next_slice_id += 1
        self.state.slices.append(s)
        self.state.total_buys += 1
        self.state.last_entry_ts = now
        self.state.last_anchor_price = price

        mode_tag = "SIM_BUY" if self.cfg.dry_run else "LIVE_BUY"
        msg = (
            f"{mode_tag} #{s.slice_id} ({source}) @ {price:.2f} | Índice: {self.state.composite_score:.1f}/100 | "
            f"Fatia: ${s.notional_usd:.2f} | Exposição: ${self.current_notional:.2f}/${self.max_notional_allowed:.2f} | "
            f"Abertas: {len(self.state.slices)}"
        )
        self.state.record_event(msg, self.cfg.max_history_items)
        logger.info(msg)

    def _choose_sniper_plan(self, price: float, anchor_info: Dict[str, Any]) -> Optional[Dict[str, float]]:
        score = max(self.state.composite_score, self.state.sniper_trend_score)
        eff = anchor_info.get("trend_eff")
        slope = anchor_info.get("slope_pct") or 0.0
        bb_pct_b = self.state.last_indicators.get("bb_percent_b")

        max_lev = max(1.0, min(self.cfg.max_leverage, self.cfg.sniper_max_leverage, 5.0))
        score_factor = max(0.0, min(1.0, (score - self.cfg.sniper_min_score) / max(1.0, 100.0 - self.cfg.sniper_min_score)))
        lev = 2.0 + score_factor * (max_lev - 2.0)

        if eff is not None and eff >= 48.0 and slope >= 0.10:
            lev = min(max_lev, lev + 0.5)
        if bb_pct_b is not None and bb_pct_b > 0.90:
            lev = max(1.5, lev - 0.75)

        lev = round(max(1.0, min(max_lev, lev)), 2)
        effective_budget = max(0.0, self.cfg.sniper_budget_usd + self.state.sniper_cash_pnl_usd)
        if effective_budget < self.cfg.min_order_notional:
            return None

        budget_util = 0.75 + 0.25 * score_factor
        desired_notional = effective_budget * budget_util * lev
        max_sniper_notional = effective_budget * lev
        notional = min(desired_notional, max_sniper_notional)

        avail_margin_for_sniper = max(
            0.0,
            (self.cfg.bankroll_usd + self.state.cash_pnl_usd - self.margin_used_est) - self.cfg.min_free_margin_usd,
        )
        max_notional_by_margin = avail_margin_for_sniper * lev
        notional = min(notional, max_notional_by_margin)

        if notional < self.cfg.min_order_notional:
            return None

        sz = calc_valid_sz(price=price, notional_usd=notional, min_notional=self.cfg.min_order_notional)
        actual_notional = round(sz * price, 4)
        margin_needed = actual_notional / lev
        if actual_notional < self.cfg.min_order_notional or margin_needed > avail_margin_for_sniper + 1e-9:
            return None

        return {
            "leverage": lev,
            "notional_usd": actual_notional,
            "size_coin": sz,
            "margin_used": round(margin_needed, 4),
        }

    def _can_open_sniper(self, price: float, now: float, anchor_info: Dict[str, Any]) -> Optional[Dict[str, float]]:
        if len(self.sniper_slices) >= max(1, self.cfg.sniper_max_open_slices):
            self.state.sniper_status = "EM_POSICAO_SNIPER"
            self.state.sniper_block_reason = f"Já há {len(self.sniper_slices)}/{self.cfg.sniper_max_open_slices} snipada aberta"
            return None

        if self.state.emergency_paused:
            self.state.sniper_status = "PAUSADO_EMERGENCIA"
            self.state.sniper_block_reason = "Pausa de emergência ativa"
            return None

        if not self.cfg.sniper_enabled or self.state.sniper_paused:
            self.state.sniper_status = "PAUSADO_SNIPER"
            self.state.sniper_block_reason = "Módulo Sniper desligado/pausado"
            return None

        if self.state.cash_pnl_usd <= -abs(self.cfg.max_cycle_drawdown_usd):
            self.state.sniper_status = "BLOQUEADO_TRAVA"
            self.state.sniper_block_reason = f"Trava perda global (-${abs(self.cfg.max_cycle_drawdown_usd):.2f})"
            return None

        if self.state.sniper_cash_pnl_usd <= -abs(self.cfg.sniper_budget_usd):
            self.state.sniper_status = "ORCAMENTO_ESGOTADO"
            self.state.sniper_block_reason = f"Orçamento de ${self.cfg.sniper_budget_usd:.2f} esgotado"
            return None

        if (now - self.state.sniper_last_entry_ts) < self.cfg.cooldown_seconds:
            self.state.sniper_status = "AGUARDANDO_COOLDOWN"
            self.state.sniper_block_reason = "Aguardando cooldown entre entradas"
            return None

        effective_score = max(self.state.composite_score, self.state.sniper_trend_score)
        if effective_score < self.cfg.sniper_min_score:
            self.state.sniper_status = "AGUARDANDO_TENDENCIA_FORTE"
            self.state.sniper_block_reason = f"Score {effective_score:.1f} < {self.cfg.sniper_min_score:.0f} exigido p/ snipe"
            return None

        ind = self.state.last_indicators
        ema_fast = ind.get("ema_fast")
        ema_mid = ind.get("ema_mid")
        bb_pct_b = ind.get("bb_percent_b")
        eff = anchor_info.get("trend_eff")
        slope = float(anchor_info.get("slope_pct") or 0.0)
        action = anchor_info.get("action")

        if action in ("TRAVA_QUEDA", "LATERAL_COMPRIMIDO"):
            self.state.sniper_status = "FILTRO_TENDENCIA_BLOQUEOU"
            self.state.sniper_block_reason = f"Cenário {action} (sem direção limpa)"
            return None

        dir_ok = (
            ema_fast is not None
            and ema_mid is not None
            and ema_fast >= ema_mid
            and price >= min(ema_fast, ema_mid) * 0.999
        )
        if not dir_ok:
            self.state.sniper_status = "AGUARDANDO_TENDENCIA_FORTE"
            self.state.sniper_block_reason = "Aguardando alinhamento de alta (EMA 9 >= EMA 21)"
            return None

        if eff is not None and eff < self.cfg.sniper_min_trend_eff and slope < (self.cfg.sniper_min_slope_pct * 1.5):
            self.state.sniper_status = "AGUARDANDO_TENDENCIA_FORTE"
            self.state.sniper_block_reason = f"Eficiência {eff:.1f}% < {self.cfg.sniper_min_trend_eff:.0f}% e impulso curto"
            return None

        if slope < self.cfg.sniper_min_slope_pct and (eff is None or eff < self.cfg.sniper_min_trend_eff + 8.0):
            self.state.sniper_status = "AGUARDANDO_TENDENCIA_FORTE"
            self.state.sniper_block_reason = f"Impulso {slope:.2f}% < {self.cfg.sniper_min_slope_pct:.2f}%"
            return None

        if bb_pct_b is not None and bb_pct_b > 0.98 and slope < 0.12:
            self.state.sniper_status = "FILTRO_ESTICAO"
            self.state.sniper_block_reason = f"Bollinger %B {bb_pct_b:.2f} muito esticado"
            return None

        plan = self._choose_sniper_plan(price=price, anchor_info=anchor_info)
        if plan is None:
            self.state.sniper_status = "SEM_MARGEM_SNIPER"
            self.state.sniper_block_reason = "Margem livre insuficiente p/ snipe sem afetar grid"
            return None

        self.state.sniper_chosen_leverage = plan["leverage"]
        self.state.sniper_status = "PRONTO_PARA_SNIPAR"
        self.state.sniper_block_reason = None
        return plan

    def _open_sniper(self, price: float, now: float, source: str, plan: Dict[str, float]) -> None:
        sz = plan["size_coin"]
        actual_notional = plan["notional_usd"]
        lev = plan["leverage"]

        if not self.cfg.dry_run:
            try:
                api_res = self._send_real_order(
                    is_buy=True,
                    price=price,
                    notional_usd=actual_notional,
                    reduce_only=False,
                )
                logger.info("Resposta ordem real SNIPER BUY: %s", api_res)
            except Exception as exc:
                err_msg = f"Falha ordem real SNIPER BUY @ {price:.2f}: {exc}"
                self.state.sniper_block_reason = str(exc)
                self.state.record_event(err_msg, self.cfg.max_history_items)
                logger.warning(err_msg)
                return

        s = GridSlice(
            slice_id=self._next_slice_id,
            entry_price=price,
            notional_usd=actual_notional,
            size_coin=sz,
            opened_at=now,
            strategy_tag="SNIPER",
            leverage_used=lev,
        )
        self._next_slice_id += 1
        self.state.slices.append(s)
        self.state.total_buys += 1
        self.state.sniper_buys += 1
        self.state.sniper_last_entry_ts = now
        self.state.sniper_chosen_leverage = lev
        self.state.sniper_status = "EM_POSICAO_SNIPER"
        self.state.sniper_block_reason = None

        mode_tag = "SIM_SNIPER_BUY" if self.cfg.dry_run else "LIVE_SNIPER_BUY"
        msg = (
            f"{mode_tag} #{s.slice_id} ({source}) @ {price:.2f} | Score: {self.state.composite_score:.1f}/100 | "
            f"Lev: {lev:.2f}x | Posição: ${s.notional_usd:.2f} (Reserva ${self.cfg.sniper_budget_usd:.2f})"
        )
        self.state.record_event(msg, self.cfg.max_history_items)
        logger.info(msg)

    def _is_strong_uptrend(self, price: float) -> bool:
        ind = self.state.last_indicators
        ema_fast = ind.get("ema_fast")
        ema_mid = ind.get("ema_mid")
        bb_pct_b = ind.get("bb_percent_b")
        hist = self.state.price_history

        ema_bullish = (
            ema_fast is not None and ema_mid is not None and ema_fast >= ema_mid
        )
        slope_ok = True
        if len(hist) >= 4 and hist[-4] > 0:
            slope_ok = ((price - hist[-4]) / hist[-4]) >= -0.0005

        not_exhausted = (bb_pct_b is None) or (bb_pct_b <= 0.95)
        return ema_bullish and slope_ok and not_exhausted

    def _sniper_downside_risk(self, price: float, momentum_turning_down: bool) -> bool:
        if not self.cfg.sniper_trend_break_exit:
            return False

        hist = self.state.price_history
        if len(hist) < 6:
            return False

        previous = hist[-2]
        short_base = hist[-4]
        if previous <= 0 or short_base <= 0:
            return False

        one_sample_drop = (price - previous) / previous
        short_drop = (price - short_base) / short_base
        fast_drop = short_drop <= -abs(self.cfg.sniper_fast_drop_pct)
        shock_drop = one_sample_drop <= -abs(self.cfg.sniper_one_sample_drop_pct)

        ind = self.state.last_indicators
        ema_fast = ind.get("ema_fast")
        ema_mid = ind.get("ema_mid")
        bearish_cross = bool(
            ema_fast is not None
            and ema_mid is not None
            and ema_fast < ema_mid
            and price < ema_mid
        )

        recent_low = min(hist[-6:-1])
        broke_recent_low = price < recent_low and short_drop < 0

        return bool(
            fast_drop
            or (shock_drop and momentum_turning_down)
            or (bearish_cross and momentum_turning_down)
            or (broke_recent_low and momentum_turning_down)
        )

    def _should_exit_slice(
        self,
        s: GridSlice,
        price: float,
        gross_pct: float,
        net_usd: float,
        momentum_turning_down: bool,
        strong_up: bool,
        sniper_downside_risk: bool = False,
    ) -> Optional[str]:
        if gross_pct <= -abs(self.cfg.stop_loss_pct):
            return "STOP_LOSS"

        has_min_net = net_usd >= self.cfg.min_net_profit_per_slice_usd
        if not has_min_net:
            return None

        if s.strategy_tag == "SNIPER":
            if sniper_downside_risk:
                return "SNIPER_REVERSAO_BAIXA"
            if gross_pct >= self.cfg.sniper_take_profit_pct:
                return "SNIPER_TP"
            if gross_pct >= self.cfg.sniper_quick_exit_min_pct and (momentum_turning_down or not strong_up):
                return "SNIPER_PERDA_FOLEGO"
            if s.peak_pnl_pct >= self.cfg.sniper_quick_exit_min_pct:
                drawback_from_peak = s.peak_pnl_pct - gross_pct
                if drawback_from_peak >= (s.peak_pnl_pct * self.cfg.sniper_peak_drawback_ratio) and gross_pct > 0:
                    return "SNIPER_TRAVA_PICO"
            return None

        hit_full_tp = gross_pct >= self.cfg.take_profit_pct
        weak_after_floor = (
            gross_pct >= self.cfg.early_exit_min_profit_pct
            and (momentum_turning_down or not strong_up)
        )
        fading_rally_lock = (
            gross_pct >= self.cfg.early_fade_min_profit_pct
            and (not strong_up or momentum_turning_down)
            and s.peak_pnl_pct > 0
            and (s.peak_pnl_pct - gross_pct) >= (s.peak_pnl_pct * self.cfg.early_fade_peak_drop_ratio)
        )
        downtrend_lock_profit = momentum_turning_down and (not strong_up) and gross_pct > 0

        if hit_full_tp:
            return "TP"
        if weak_after_floor or fading_rally_lock or downtrend_lock_profit:
            return "DEFESA_LUCRO"
        return None

    def _evaluate_exits(self, price: float, momentum_turning_down: bool, source: str) -> None:
        remaining: List[GridSlice] = []
        strong_up = self._is_strong_uptrend(price)
        sniper_downside_risk = self._sniper_downside_risk(price, momentum_turning_down)
        open_loss_limit_hit = self._open_unrealized_net_usd() <= -abs(self.cfg.max_open_loss_usd)

        for s in self.state.slices:
            gross_pct = (price - s.entry_price) / s.entry_price
            if gross_pct > s.peak_pnl_pct:
                s.peak_pnl_pct = gross_pct

            gross_usd = s.notional_usd * gross_pct
            fee_usd = self.round_trip_fee_usd(s.notional_usd)
            net_usd = gross_usd - fee_usd

            exit_reason = "STOP_CESTA" if open_loss_limit_hit else self._should_exit_slice(
                s=s,
                price=price,
                gross_pct=gross_pct,
                net_usd=net_usd,
                momentum_turning_down=momentum_turning_down,
                strong_up=strong_up,
                sniper_downside_risk=sniper_downside_risk,
            )

            if exit_reason is not None:
                if not self.cfg.dry_run:
                    try:
                        api_res = self._send_real_order(
                            is_buy=False,
                            price=price,
                            notional_usd=s.notional_usd,
                            reduce_only=True,
                        )
                        logger.info("Resposta ordem real SELL: %s", api_res)
                    except Exception as exc:
                        err_msg = f"Falha ordem real SELL #{s.slice_id} @ {price:.2f}: {exc}"
                        self.state.record_event(err_msg, self.cfg.max_history_items)
                        logger.warning(err_msg)
                        remaining.append(s)
                        continue

                self.state.cash_pnl_usd += net_usd
                self.state.realized_fees_usd += fee_usd
                self.state.total_sells += 1

                is_sniper = s.strategy_tag == "SNIPER"
                if is_sniper:
                    self.state.sniper_cash_pnl_usd += net_usd
                    self.state.sniper_sells += 1
                    self.state.sniper_status = "AGUARDANDO_TENDENCIA_FORTE"

                if not is_sniper and (self.state.last_anchor_price is None or price > self.state.last_anchor_price):
                    self.state.last_anchor_price = price

                tag_prefix = "SNIPER_" if is_sniper and not exit_reason.startswith("SNIPER_") else ""
                mode_tag = f"{'SIM_' if self.cfg.dry_run else 'LIVE_'}{tag_prefix}SELL"
                msg = (
                    f"{mode_tag} ({exit_reason}) #{s.slice_id} ({source}) @ {price:.2f} | "
                    f"Bruto: {gross_pct * 100:.2f}% (${gross_usd:+.4f}) | "
                    f"Taxa: -${fee_usd:.4f} | Líquido: ${net_usd:+.4f} | "
                    f"PnL Líquido Acum: ${self.state.cash_pnl_usd:+.2f}"
                )
                self.state.record_event(msg, self.cfg.max_history_items)
                logger.info(msg)
            else:
                remaining.append(s)

        self.state.slices = remaining

    def step(self) -> None:
        now = time.time()
        market = self.get_market_state()
        price = market["price"]
        source = market["source"]
        turning_down = bool(market["momentum_turning_down"])

        if self.state.last_anchor_price is None:
            self.state.last_anchor_price = price

        ind = self.state.last_indicators
        anchor_info = evaluate_anchor_signal(
            price=price,
            anchor=self.state.last_anchor_price,
            hist=self.state.price_history,
            ema_fast=ind.get("ema_fast"),
            ema_mid=ind.get("ema_mid"),
            bb_pct_b=ind.get("bb_percent_b"),
            atr_pct=ind.get("atr_pct"),
        )
        self._update_sniper_trend_meter(price=price, anchor_info=anchor_info)

        if anchor_info["action"] == "ACOMPANHA_ALTA" and len(self.grid_slices) == 0:
            if self.state.last_anchor_price is None or price > self.state.last_anchor_price:
                self.state.last_anchor_price = price

        self._evaluate_exits(price=price, momentum_turning_down=turning_down, source=source)

        if self._can_open_new_slice(price=price, now=now, anchor_info=anchor_info):
            self._open_slice(price=price, now=now, source=source)

        sniper_plan = self._can_open_sniper(price=price, now=now, anchor_info=anchor_info)
        if sniper_plan is not None:
            self._open_sniper(price=price, now=now, source=source, plan=sniper_plan)

    def run(self, max_iterations: Optional[int] = None) -> None:
        self.sync_existing_positions()
        iters = 0
        try:
            while True:
                self.step()
                iters += 1
                if max_iterations is not None and iters >= max_iterations:
                    break
                time.sleep(self.cfg.loop_sleep_seconds)
        except KeyboardInterrupt:
            logger.info("Execução interrompida manualmente.")


def _create_bot_config() -> BotConfig:
    fast_test = os.getenv("FAST_TEST") == "1"
    use_live_feed = parse_bool("USE_LIVE_FEED", True)
    return BotConfig(
        symbol=(os.getenv("BOT_SYMBOL") or os.getenv("HL_COIN") or "BTC").strip().strip("'").strip('"').upper() or "BTC",
        dry_run=parse_bool("DRY_RUN", False),
        use_live_price_feed=use_live_feed,
        bankroll_usd=parse_float("BANKROLL_USD", 108.0),
        max_leverage=parse_float("MAX_LEVERAGE", 2.0),
        min_order_notional=parse_float("MIN_ORDER_NOTIONAL", 10.0),
        slice_notional=parse_float("SLICE_NOTIONAL", 10.0),
        max_open_slices=parse_int("MAX_OPEN_SLICES", 8),
        grid_step_pct=parse_float("GRID_STEP_PCT", 0.008),
        take_profit_pct=parse_float("TAKE_PROFIT_PCT", 0.030),
        early_exit_min_profit_pct=parse_float("EARLY_EXIT_MIN_PROFIT_PCT", 0.015),
        early_fade_min_profit_pct=parse_float("EARLY_FADE_MIN_PROFIT_PCT", 0.006),
        early_fade_peak_drop_ratio=parse_float("EARLY_FADE_PEAK_DROP_RATIO", 0.35),
        stop_loss_pct=parse_float("STOP_LOSS_PCT", 0.012),
        max_open_loss_usd=parse_float("MAX_OPEN_LOSS_USD", 6.00),
        require_bullish_trend_for_grid=parse_bool("REQUIRE_BULLISH_TREND_FOR_GRID", True),
        trend_timeframe_min_samples=parse_int("TREND_TIMEFRAME_MIN_SAMPLES", 21),
        entry_score_min=parse_float("ENTRY_SCORE_MIN", 80.0),
        entry_score_max=parse_float("ENTRY_SCORE_MAX", 100.0),
        require_score_for_entry=parse_bool("REQUIRE_SCORE_FOR_ENTRY", True),
        sniper_enabled=parse_bool("SNIPER_ENABLED", True),
        sniper_budget_usd=parse_float("SNIPER_BUDGET_USD", 20.0),
        sniper_max_leverage=parse_float("SNIPER_MAX_LEVERAGE", 5.0),
        sniper_max_open_slices=parse_int("SNIPER_MAX_OPEN_SLICES", 1),
        sniper_min_score=parse_float("SNIPER_MIN_SCORE", 90.0),
        sniper_min_trend_eff=parse_float("SNIPER_MIN_TREND_EFF", 32.0),
        sniper_min_slope_pct=parse_float("SNIPER_MIN_SLOPE_PCT", 0.05),
        sniper_take_profit_pct=parse_float("SNIPER_TAKE_PROFIT_PCT", 0.012),
        sniper_quick_exit_min_pct=parse_float("SNIPER_QUICK_EXIT_MIN_PCT", 0.004),
        sniper_peak_drawback_ratio=parse_float("SNIPER_PEAK_DRAWBACK_RATIO", 0.35),
        sniper_fast_drop_pct=parse_float("SNIPER_FAST_DROP_PCT", 0.0035),
        sniper_one_sample_drop_pct=parse_float("SNIPER_ONE_SAMPLE_DROP_PCT", 0.0018),
        sniper_trend_break_exit=parse_bool("SNIPER_TREND_BREAK_EXIT", True),
        fee_rate_per_side=parse_float("FEE_RATE_PER_SIDE", 0.00045),
        min_net_profit_per_slice_usd=parse_float("MIN_NET_PROFIT_USD", 0.02),
        cooldown_seconds=5 if fast_test else parse_int("COOLDOWN_SECONDS", 30),
        max_cycle_drawdown_usd=parse_float("MAX_CYCLE_DRAWDOWN_USD", 10.00),
        min_free_margin_usd=parse_float("MIN_FREE_MARGIN_USD", 35.00),
        loop_sleep_seconds=1 if fast_test else parse_int("LOOP_SLEEP_SECONDS", 10),
        max_history_items=parse_int("MAX_HISTORY_ITEMS", 200),
        max_price_history=parse_int("MAX_PRICE_HISTORY", 250),
        hl_private_key=(os.getenv("HL_API_PRIVATE_KEY") or "").strip().strip("'").strip('"'),
        hl_account_address=(os.getenv("HL_ACCOUNT_ADDRESS") or "").strip().strip("'").strip('"'),
        hl_use_testnet=parse_bool("HL_USE_TESTNET", False),
    )


app = FastAPI(title="BTC DCA + Grid Bot", version="1.5.2")

config = _create_bot_config()
engine = BtcDCAGridEngine(config)

_worker_lock = threading.Lock()
_worker_thread: Optional[threading.Thread] = None
_started_at: float = time.time()


def _background_loop() -> None:
    max_iters_env = os.getenv("MAX_ITERATIONS")
    max_iters = int(max_iters_env) if (max_iters_env and max_iters_env.isdigit()) else None
    engine.run(max_iterations=max_iters)


def ensure_engine_started() -> None:
    global _worker_thread
    with _worker_lock:
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_thread = threading.Thread(
                target=_background_loop,
                name="BtcDCAGridWorker",
                daemon=True,
            )
            _worker_thread.start()


@app.on_event("startup")
async def on_startup() -> None:
    ensure_engine_started()


@app.get("/health")
async def health() -> Dict[str, Any]:
    ensure_engine_started()
    return {"ok": True, "worker_alive": bool(_worker_thread and _worker_thread.is_alive())}


@app.post("/api/emergency/pause")
async def emergency_pause() -> Dict[str, Any]:
    ensure_engine_started()
    engine.set_emergency_pause(True)
    return {"ok": True, "emergency_paused": True}


@app.post("/api/emergency/resume")
async def emergency_resume() -> Dict[str, Any]:
    ensure_engine_started()
    engine.set_emergency_pause(False)
    return {"ok": True, "emergency_paused": False}


@app.post("/api/sniper/pause")
async def sniper_pause() -> Dict[str, Any]:
    ensure_engine_started()
    engine.set_sniper_pause(True)
    return {"ok": True, "sniper_paused": True}


@app.post("/api/sniper/resume")
async def sniper_resume() -> Dict[str, Any]:
    ensure_engine_started()
    engine.set_sniper_pause(False)
    return {"ok": True, "sniper_paused": False}


@app.get("/status")
@app.get("/api/status")
async def status() -> Dict[str, Any]:
    ensure_engine_started()
    last_price = engine.state.price_history[-1] if engine.state.price_history else None
    slices_snapshot = []
    unrealized_net_usd = 0.0
    sniper_unrealized_usd = 0.0
    sniper_open_count = 0
    sniper_open_notional = 0.0

    for s in engine.state.slices:
        gross_pct = ((last_price - s.entry_price) / s.entry_price) if last_price else 0.0
        gross_usd = s.notional_usd * gross_pct
        fee_usd = engine.round_trip_fee_usd(s.notional_usd)
        net_usd = gross_usd - fee_usd
        unrealized_net_usd += net_usd
        if s.strategy_tag == "SNIPER":
            sniper_unrealized_usd += net_usd
            sniper_open_count += 1
            sniper_open_notional += s.notional_usd
        slices_snapshot.append(
            {
                "slice_id": s.slice_id,
                "entry_price": s.entry_price,
                "notional_usd": s.notional_usd,
                "gross_pct": round(gross_pct * 100, 3),
                "net_usd": round(net_usd, 4),
                "strategy_tag": s.strategy_tag,
                "leverage_used": s.leverage_used,
            }
        )

    return {
        "service": "online",
        "worker_alive": bool(_worker_thread and _worker_thread.is_alive()),
        "uptime_seconds": int(time.time() - _started_at),
        "emergency_paused": engine.state.emergency_paused,
        "symbol": config.symbol,
        "dry_run": config.dry_run,
        "grid_step_pct": config.grid_step_pct,
        "last_price": last_price,
        "last_anchor_price": engine.state.last_anchor_price,
        "last_block_reason": engine.state.last_block_reason,
        "composite_score": engine.state.composite_score,
        "entry_score_min": config.entry_score_min,
        "entry_score_max": config.entry_score_max,
        "in_entry_band": engine.score_in_entry_band(),
        "score_breakdown": engine.state.score_breakdown,
        "indicators": engine.state.last_indicators,
        "bankroll_usd": config.bankroll_usd,
        "max_leverage": config.max_leverage,
        "current_notional_usd": round(engine.current_notional, 2),
        "max_notional_usd": round(engine.max_notional_allowed, 2),
        "free_margin_est_usd": round(engine.free_margin_est, 2),
        "min_free_margin_usd": round(config.min_free_margin_usd, 2),
        "max_cycle_drawdown_usd": round(config.max_cycle_drawdown_usd, 2),
        "stop_loss_pct": config.stop_loss_pct,
        "max_open_loss_usd": round(config.max_open_loss_usd, 2),
        "require_bullish_trend_for_grid": config.require_bullish_trend_for_grid,
        "open_slices_count": len(slices_snapshot),
        "max_open_slices": config.max_open_slices,
        "open_slices": slices_snapshot,
        "total_buys": engine.state.total_buys,
        "total_sells": engine.state.total_sells,
        "realized_fees_usd": round(engine.state.realized_fees_usd, 4),
        "cash_pnl_usd": round(engine.state.cash_pnl_usd, 4),
        "unrealized_net_usd": round(unrealized_net_usd, 4),
        "sniper": {
            "enabled": config.sniper_enabled,
            "paused": engine.state.sniper_paused,
            "budget_usd": round(config.sniper_budget_usd, 2),
            "max_leverage": min(config.max_leverage, config.sniper_max_leverage, 5.0),
            "chosen_leverage": engine.state.sniper_chosen_leverage,
            "max_open_slices": config.sniper_max_open_slices,
            "open_slices_count": sniper_open_count,
            "open_notional_usd": round(sniper_open_notional, 2),
            "min_score": config.sniper_min_score,
            "fast_drop_pct": config.sniper_fast_drop_pct,
            "one_sample_drop_pct": config.sniper_one_sample_drop_pct,
            "trend_break_exit": config.sniper_trend_break_exit,
            "trend_score": engine.state.sniper_trend_score,
            "trend_label": engine.state.sniper_trend_label,
            "trend_eff": engine.state.sniper_trend_eff,
            "slope_pct": engine.state.sniper_slope_pct,
            "ema_aligned": engine.state.sniper_ema_aligned,
            "status": engine.state.sniper_status,
            "block_reason": engine.state.sniper_block_reason,
            "cash_pnl_usd": round(engine.state.sniper_cash_pnl_usd, 4),
            "unrealized_net_usd": round(sniper_unrealized_usd, 4),
            "buys": engine.state.sniper_buys,
            "sells": engine.state.sniper_sells,
        },
        "recent_events": list(reversed(engine.state.recent_events[-30:])),
    }


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Painel Robô Bitcoin — Índice 80–100 & DCA/Grid</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0b0f17;
      color: #e5e7eb;
      padding: 20px;
    }
    .container { max-width: 1140px; margin: 0 auto; }
    .header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 12px; margin-bottom: 20px; padding-bottom: 14px; border-bottom: 1px solid #1f2937;
    }
    .title { font-size: 1.35rem; font-weight: 700; color: #f9fafb; }
    .badge {
      padding: 5px 12px; border-radius: 999px; font-size: 0.8rem; font-weight: 600;
      background: #064e3b; color: #6ee7b7; border: 1px solid #059669;
    }
    .badge.test { background: #1e3a8a; color: #93c5fd; border-color: #3b82f6; }
    .badge.zone-on { background: #065f46; color: #a7f3d0; border-color: #10b981; }
    .badge.zone-wait { background: #374151; color: #d1d5db; border-color: #4b5563; }
    .grid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(205px, 1fr));
      gap: 14px; margin-bottom: 18px;
    }
    .card {
      background: #111827; border: 1px solid #1f2937; border-radius: 12px; padding: 15px;
    }
    .card.highlight {
      border-color: #10b981; box-shadow: 0 0 0 1px rgba(16, 185, 129, 0.25);
    }
    .label { font-size: 0.78rem; color: #9ca3af; margin-bottom: 6px; }
    .value { font-size: 1.35rem; font-weight: 700; color: #f9fafb; }
    .sub { font-size: 0.76rem; color: #6b7280; margin-top: 4px; }
    .pos { color: #34d399; }
    .neg { color: #f87171; }
    .bar-wrap {
      width: 100%; height: 12px; background: #1f2937; border-radius: 999px;
      position: relative; overflow: hidden; margin-top: 10px;
    }
    .bar-fill {
      height: 100%; background: linear-gradient(90deg, #3b82f6, #10b981);
      transition: width 0.3s ease;
    }
    .section {
      background: #111827; border: 1px solid #1f2937; border-radius: 12px;
      padding: 16px; margin-bottom: 18px;
    }
    .section h2 { font-size: 1rem; margin-bottom: 12px; color: #d1d5db; }
    .sniper-box {
      background: #0f172a; border: 1px solid #1e293b; border-radius: 12px;
      padding: 16px; margin-bottom: 18px;
    }
    .sniper-header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 10px; margin-bottom: 12px;
    }
    .sniper-meter-wrap {
      background: #111827; border: 1px solid #1f2937; border-radius: 10px;
      padding: 11px 12px; margin-bottom: 12px;
    }
    .sniper-bar-fill {
      height: 100%; background: linear-gradient(90deg, #6366f1, #f59e0b, #10b981);
      transition: width 0.3s ease;
    }
    .sniper-grid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
      gap: 12px;
    }
    .sniper-stat {
      background: #111827; border: 1px solid #1f2937; border-radius: 10px; padding: 11px 12px;
    }
    .btn-sniper {
      padding: 6px 12px; border-radius: 8px; font-size: 0.78rem; font-weight: 600;
      cursor: pointer; border: 1px solid #334155; background: #1e293b; color: #e2e8f0;
    }
    table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
    th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid #1f2937; }
    th { color: #9ca3af; font-weight: 600; }
    .logs {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.8rem; background: #090d14; border-radius: 8px; padding: 12px;
      max-height: 260px; overflow-y: auto; line-height: 1.55;
    }
    .log-line { padding: 3px 0; border-bottom: 1px solid #111827; }
    .footer-emergency {
      margin-top: 28px;
      padding: 14px 16px;
      border-radius: 10px;
      background: #0f131c;
      border: 1px dashed #374151;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }
    .btn-emerg {
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 0.82rem;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid #991b1b;
      background: #450a0a;
      color: #fecaca;
    }
    .btn-resume {
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 0.82rem;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid #065f46;
      background: #064e3b;
      color: #a7f3d0;
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div>
        <div class="title">Painel Robô Bitcoin — <span id="sym">BTC</span> (Índice 80–100)</div>
        <div class="sub">Atualização automática a cada 5s • Banca $<span id="bankroll">108.00</span> • Máx <span id="lev">2.0</span>x • Trava margem livre $<span id="min-margin">35.00</span> • Trava perda -$<span id="max-dd">10.00</span></div>
      </div>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <span id="zone-badge" class="badge zone-wait">FORA DA FAIXA 80–100</span>
        <span id="mode-badge" class="badge test">MODO TESTE (DRY_RUN)</span>
      </div>
    </div>

    <div class="section" id="score-box">
      <div style="display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:8px;">
        <h2>Índice Composto de Entrada — Grid (Faixa Alvo: <span id="band-range">80–100</span>)</h2>
        <div class="value" id="score-val">0.0 / 100</div>
      </div>
      <div class="bar-wrap">
        <div class="bar-fill" id="score-bar" style="width: 0%;"></div>
      </div>
      <div class="sub" style="margin-top:8px;">
        Trend: <strong id="b-trend">0</strong>/35 •
        Momentum: <strong id="b-mom">0</strong>/25 •
        Flow: <strong id="b-flow">0</strong>/20 •
        Risk: <strong id="b-risk">0</strong>/20 •
        Trava/Filtro: <strong id="block-reason">Liberado</strong>
      </div>
    </div>

    <div class="sniper-box" id="sniper-card">
      <div class="sniper-header">
        <div>
          <h2 style="margin-bottom:4px;">Módulo Sniper — $<span id="sn-budget">20.00</span> Reservados (1 Entrada • Até <span id="sn-max-lev">5.0</span>x)</h2>
          <div class="sub">Tendência forte (Score ≥ <span id="sn-min-score">90</span>) • Alavancagem escolhida pelo robô • <span id="sn-reason">Aguardando tendência forte</span></div>
        </div>
        <div style="display:flex; align-items:center; gap:8px;">
          <span id="sn-status-badge" class="badge zone-wait">AGUARDANDO</span>
          <button class="btn-sniper" id="btn-sn-toggle" onclick="toggleSniper()">Pausar Sniper</button>
        </div>
      </div>

      <div class="sniper-meter-wrap">
        <div style="display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:8px;">
          <div class="label" style="margin-bottom:0;">Medidor de Tendência & Score Sniper (Alvo ≥ <strong id="sn-meter-target">90</strong> • Tendência: <strong id="sn-trend-label">NEUTRO</strong>)</div>
          <div style="font-size:1.05rem; font-weight:700; color:#f9fafb;" id="sn-meter-val">0.0 / 100</div>
        </div>
        <div class="bar-wrap" style="height:10px; margin-top:8px;">
          <div class="sniper-bar-fill" id="sn-meter-bar" style="width: 0%;"></div>
        </div>
        <div class="sub" style="margin-top:6px;">
          EMA 9&gt;21 &amp; Preço: <strong id="sn-ema-ok">Não</strong> •
          Eficiência: <strong id="sn-eff">—</strong> •
          Impulso: <strong id="sn-slope">0.00%</strong>
        </div>
      </div>

      <div class="sniper-grid">
        <div class="sniper-stat">
          <div class="label">Posição / Alavancagem</div>
          <div class="value" style="font-size:1.1rem;" id="sn-pos">0 / 1 • $0.00</div>
          <div class="sub">Lev escolhida: <strong id="sn-lev">1.00x</strong></div>
        </div>
        <div class="sniper-stat">
          <div class="label">PnL Sniper (Realiz / Aberto)</div>
          <div class="value" style="font-size:1.1rem;" id="sn-pnl">$0.00</div>
          <div class="sub">Aberto: <span id="sn-unr">$0.00</span></div>
        </div>
        <div class="sniper-stat">
          <div class="label">Ciclos Sniper</div>
          <div class="value" style="font-size:1.1rem;" id="sn-cycles">0C / 0V</div>
          <div class="sub">Reserva: $<span id="sn-res-info">20.00</span></div>
        </div>
      </div>
    </div>

    <div class="grid">
      <div class="card">
        <div class="label">Preço Atual (Hyperliquid)</div>
        <div class="value" id="price">—</div>
        <div class="sub">Âncora grid: <span id="anchor">—</span></div>
        <div class="sub"><span id="grid-step-label">Distância p/ degrau (0.80%)</span>: <span id="grid-step-dist">--</span></div>
      </div>
      <div class="card">
        <div class="label">PnL Líquido Realizado</div>
        <div class="value" id="pnl">$0.00</div>
        <div class="sub">Taxas descontadas: <span id="fees">$0.0000</span></div>
      </div>
      <div class="card">
        <div class="label">Exposição / Fatias Abertas</div>
        <div class="value" id="slices">0 / 8</div>
        <div class="sub">Alocado: <span id="notional">$0.00 / $80.00</span> • Margem livre: <span id="free-margin">$108.00</span></div>
      </div>
      <div class="card">
        <div class="label">Ciclos Executados</div>
        <div class="value" id="cycles">0C / 0V</div>
        <div class="sub">PnL aberto líquido: <span id="unrealized">$0.00</span></div>
      </div>
    </div>

    <div class="grid">
      <div class="card">
        <div class="label">EMA Rápida (9) / Média (21)</div>
        <div class="value" id="emas">—</div>
        <div class="sub">Leitura de tendência curta</div>
      </div>
      <div class="card">
        <div class="label">Bollinger %B (20, 2.0)</div>
        <div class="value" id="bbb">—</div>
        <div class="sub">Posição nas bandas (0=inf, 1=sup)</div>
      </div>
      <div class="card">
        <div class="label">ATR % (14)</div>
        <div class="value" id="atr">—</div>
        <div class="sub">Volatilidade média recente</div>
      </div>
      <div class="card">
        <div class="label">Spread Livro L2</div>
        <div class="value" id="spread">—</div>
        <div class="sub">Diferença bid/ask na Hyperliquid</div>
      </div>
    </div>

    <div class="section">
      <h2>Fatias Abertas no Grid</h2>
      <table>
        <thead>
          <tr>
            <th># Fatia</th>
            <th>Preço Entrada</th>
            <th>Tamanho</th>
            <th>Variação Bruta</th>
            <th>Resultado Líquido (c/ taxa)</th>
          </tr>
        </thead>
        <tbody id="slices-body">
          <tr><td colspan="5" style="color:#6b7280;">Nenhuma fatia aberta no momento.</td></tr>
        </tbody>
      </table>
    </div>

    <div class="section">
      <h2>Histórico Recente de Execuções</h2>
      <div class="logs" id="logs">Carregando eventos...</div>
    </div>

    <div class="footer-emergency">
      <div>
        <div style="font-size:0.82rem; font-weight:600; color:#9ca3af;">Controle de Emergência (Rodapé)</div>
        <div class="sub" id="emerg-status">Operação normal — novas compras liberadas conforme regras do grid.</div>
      </div>
      <div style="display:flex; gap:8px;">
        <button class="btn-emerg" id="btn-pause" onclick="toggleEmergency(true)">Travar Compras Agora</button>
        <button class="btn-resume" id="btn-resume" onclick="toggleEmergency(false)" style="display:none;">Retomar Compras</button>
      </div>
    </div>
  </div>

  <script>
    let sniperPausedState = false;

    async function toggleSniper() {
      const pause = !sniperPausedState;
      try {
        const url = pause ? '/api/sniper/pause' : '/api/sniper/resume';
        await fetch(url, { method: 'POST' });
        await refreshDashboard();
      } catch (err) {
        alert('Falha ao alternar Módulo Sniper: ' + err);
      }
    }

    async function toggleEmergency(pause) {
      const msg = pause
        ? 'Confirmar PAUSA DE EMERGÊNCIA? O robô vai travar novas compras imediatamente.'
        : 'Confirmar RETOMADA das compras conforme as regras do grid?';
      if (!confirm(msg)) return;
      try {
        const url = pause ? '/api/emergency/pause' : '/api/emergency/resume';
        await fetch(url, { method: 'POST' });
        await refreshDashboard();
      } catch (err) {
        alert('Falha ao acionar controle de emergência: ' + err);
      }
    }

    async function refreshDashboard() {
      try {
        const res = await fetch('/api/status');
        const d = await res.json();

        document.getElementById('sym').textContent = d.symbol;
        document.getElementById('bankroll').textContent = Number(d.bankroll_usd).toFixed(2);
        document.getElementById('lev').textContent = Number(d.max_leverage).toFixed(1);
        document.getElementById('min-margin').textContent = Number(d.min_free_margin_usd ?? 35).toFixed(2);
        document.getElementById('max-dd').textContent = Number(d.max_cycle_drawdown_usd ?? 10).toFixed(2);
        document.getElementById('band-range').textContent = `${Number(d.entry_score_min).toFixed(0)}–${Number(d.entry_score_max).toFixed(0)}`;
        document.getElementById('block-reason').textContent = d.last_block_reason || 'Liberado';

        const sn = d.sniper || {};
        sniperPausedState = Boolean(sn.paused);
        document.getElementById('sn-budget').textContent = Number(sn.budget_usd ?? 20).toFixed(2);
        document.getElementById('sn-res-info').textContent = Number(sn.budget_usd ?? 20).toFixed(2);
        document.getElementById('sn-max-lev').textContent = Number(sn.max_leverage ?? 5).toFixed(1);
        document.getElementById('sn-min-score').textContent = Number(sn.min_score ?? 90).toFixed(0);
        document.getElementById('sn-meter-target').textContent = Number(sn.min_score ?? 90).toFixed(0);
        document.getElementById('sn-reason').textContent = sn.block_reason || (sn.status || 'Ativo');
        document.getElementById('sn-pos').textContent = `${Number(sn.open_slices_count ?? 0)} / ${Number(sn.max_open_slices ?? 1)} • $${Number(sn.open_notional_usd ?? 0).toFixed(2)}`;
        document.getElementById('sn-lev').textContent = `${Number(sn.chosen_leverage ?? 1).toFixed(2)}x`;
        document.getElementById('sn-cycles').textContent = `${Number(sn.buys ?? 0)}C / ${Number(sn.sells ?? 0)}V`;

        const snMeter = Number(sn.trend_score ?? 0);
        document.getElementById('sn-meter-val').textContent = `${snMeter.toFixed(1)} / 100`;
        document.getElementById('sn-meter-bar').style.width = `${Math.max(0, Math.min(100, snMeter))}%`;
        document.getElementById('sn-trend-label').textContent = sn.trend_label || 'NEUTRO';
        document.getElementById('sn-ema-ok').textContent = sn.ema_aligned ? 'Sim' : 'Não';
        document.getElementById('sn-eff').textContent = sn.trend_eff != null ? `${Number(sn.trend_eff).toFixed(1)}%` : '—';
        document.getElementById('sn-slope').textContent = `${Number(sn.slope_pct ?? 0) >= 0 ? '+' : ''}${Number(sn.slope_pct ?? 0).toFixed(2)}%`;

        const snBadge = document.getElementById('sn-status-badge');
        const btnSnToggle = document.getElementById('btn-sn-toggle');
        if (sn.paused || !sn.enabled) {
          snBadge.textContent = 'SNIPER PAUSADO';
          snBadge.className = 'badge zone-wait';
          btnSnToggle.textContent = 'Ativar Sniper';
        } else if ((sn.open_slices_count ?? 0) > 0) {
          snBadge.textContent = 'SNIPER EM POSIÇÃO';
          snBadge.className = 'badge zone-on';
          btnSnToggle.textContent = 'Pausar Sniper';
        } else {
          snBadge.textContent = sn.status || 'AGUARDANDO';
          snBadge.className = 'badge test';
          btnSnToggle.textContent = 'Pausar Sniper';
        }

        const snPnlVal = Number(sn.cash_pnl_usd ?? 0);
        const snPnlEl = document.getElementById('sn-pnl');
        snPnlEl.textContent = (snPnlVal >= 0 ? '+$' : '-$') + Math.abs(snPnlVal).toFixed(2);
        snPnlEl.className = 'value ' + (snPnlVal >= 0 ? 'pos' : 'neg');

        const snUnrVal = Number(sn.unrealized_net_usd ?? 0);
        const snUnrEl = document.getElementById('sn-unr');
        snUnrEl.textContent = (snUnrVal >= 0 ? '+$' : '-$') + Math.abs(snUnrVal).toFixed(4);
        snUnrEl.className = snUnrVal >= 0 ? 'pos' : 'neg';

        const emergStatus = document.getElementById('emerg-status');
        const btnPause = document.getElementById('btn-pause');
        const btnResume = document.getElementById('btn-resume');
        if (d.emergency_paused) {
          emergStatus.textContent = 'PAUSA DE EMERGÊNCIA ATIVA — Novas compras bloqueadas.';
          emergStatus.style.color = '#f87171';
          btnPause.style.display = 'none';
          btnResume.style.display = 'inline-block';
        } else {
          emergStatus.textContent = 'Operação normal — novas compras liberadas conforme regras do grid.';
          emergStatus.style.color = '#6b7280';
          btnPause.style.display = 'inline-block';
          btnResume.style.display = 'none';
        }

        const score = Number(d.composite_score || 0);
        document.getElementById('score-val').textContent = `${score.toFixed(1)} / 100`;
        document.getElementById('score-bar').style.width = `${Math.max(0, Math.min(100, score))}%`;

        const bd = d.score_breakdown || {};
        document.getElementById('b-trend').textContent = Number(bd.trend_35 || 0).toFixed(1);
        document.getElementById('b-mom').textContent = Number(bd.momentum_25 || 0).toFixed(1);
        document.getElementById('b-flow').textContent = Number(bd.flow_20 || 0).toFixed(1);
        document.getElementById('b-risk').textContent = Number(bd.risk_20 || 0).toFixed(1);

        const zoneBadge = document.getElementById('zone-badge');
        const scoreBox = document.getElementById('score-box');
        if (d.in_entry_band) {
          zoneBadge.textContent = 'ZONA DE ENTRADA (80–100)';
          zoneBadge.className = 'badge zone-on';
          scoreBox.className = 'section highlight';
        } else {
          zoneBadge.textContent = `ÍNDICE ${score.toFixed(0)} (ALVO 80–100)`;
          zoneBadge.className = 'badge zone-wait';
          scoreBox.className = 'section';
        }

        const badge = document.getElementById('mode-badge');
        if (d.dry_run) {
          badge.textContent = 'MODO TESTE (DRY_RUN)';
          badge.className = 'badge test';
        } else {
          badge.textContent = 'AO VIVO (REAL)';
          badge.className = 'badge';
        }

        document.getElementById('price').textContent = d.last_price ? '$' + Number(d.last_price).toFixed(2) : '—';
        document.getElementById('anchor').textContent = d.last_anchor_price ? '$' + Number(d.last_anchor_price).toFixed(2) : '—';
        document.getElementById('free-margin').textContent = '$' + Number(d.free_margin_est_usd ?? d.bankroll_usd).toFixed(2);

        const ind = d.indicators || {};
        const emaF = ind.ema_fast != null ? Number(ind.ema_fast).toFixed(2) : '—';
        const emaM = ind.ema_mid != null ? Number(ind.ema_mid).toFixed(2) : '—';
        document.getElementById('emas').textContent = `${emaF} / ${emaM}`;
        document.getElementById('bbb').textContent = ind.bb_percent_b != null ? Number(ind.bb_percent_b).toFixed(2) : '—';
        document.getElementById('atr').textContent = ind.atr_pct != null ? Number(ind.atr_pct).toFixed(4) + '%' : '—';
        document.getElementById('spread').textContent = ind.spread_pct != null ? Number(ind.spread_pct).toFixed(4) + '%' : '—';

        const pnlEl = document.getElementById('pnl');
        const pnlVal = Number(d.cash_pnl_usd);
        pnlEl.textContent = (pnlVal >= 0 ? '+$' : '-$') + Math.abs(pnlVal).toFixed(2);
        pnlEl.className = 'value ' + (pnlVal >= 0 ? 'pos' : 'neg');

        document.getElementById('fees').textContent = '-$' + Number(d.realized_fees_usd).toFixed(4);

        const p = Number(d.last_price);
        const a = Number(d.last_anchor_price);
        const stepPct = Number(d.grid_step_pct ?? 0.008) * 100;
        const stepLabelEl = document.getElementById('grid-step-label');
        if (stepLabelEl) {
          stepLabelEl.textContent = `Distância p/ degrau (${stepPct.toFixed(2)}%)`;
        }
        const stepEl = document.getElementById('grid-step-dist');
        if (stepEl) {
          if (p > 0 && a > 0) {
            const dropPct = ((a - p) / a) * 100;
            const remainingPct = stepPct - dropPct;
            const targetPrice = a * (1 - stepPct / 100);
            stepEl.textContent = remainingPct <= 0
              ? `GATILHO ATINGIDO (${dropPct.toFixed(3)}% / alvo $${targetPrice.toFixed(2)})`
              : `queda ${dropPct.toFixed(3)}% (falta ${remainingPct.toFixed(3)}% • alvo ~$${targetPrice.toFixed(2)})`;
          } else {
            stepEl.textContent = '--';
          }
        }

        document.getElementById('slices').textContent = `${d.open_slices_count} / ${d.max_open_slices}`;
        document.getElementById('notional').textContent = `$${Number(d.current_notional_usd).toFixed(2)} / $${Number(d.max_notional_usd).toFixed(2)}`;
        document.getElementById('cycles').textContent = `${d.total_buys}C / ${d.total_sells}V`;

        const unEl = document.getElementById('unrealized');
        const unVal = Number(d.unrealized_net_usd);
        unEl.textContent = (unVal >= 0 ? '+$' : '-$') + Math.abs(unVal).toFixed(2);
        unEl.className = unVal >= 0 ? 'pos' : 'neg';

        const tbody = document.getElementById('slices-body');
        if (!d.open_slices || d.open_slices.length === 0) {
          tbody.innerHTML = '<tr><td colspan="5" style="color:#6b7280;">Nenhuma fatia aberta no momento.</td></tr>';
        } else {
          tbody.innerHTML = d.open_slices.map(s => {
            const cls = s.net_usd >= 0 ? 'pos' : 'neg';
            const tagBadge = s.strategy_tag === 'SNIPER' ? ` <span style="font-size:0.7rem;color:#93c5fd;">[SNIPER ${Number(s.leverage_used||1).toFixed(1)}x]</span>` : '';
            return `<tr>
              <td>#${s.slice_id}${tagBadge}</td>
              <td>$${Number(s.entry_price).toFixed(2)}</td>
              <td>$${Number(s.notional_usd).toFixed(2)}</td>
              <td class="${cls}">${s.gross_pct >= 0 ? '+' : ''}${Number(s.gross_pct).toFixed(2)}%</td>
              <td class="${cls}">${s.net_usd >= 0 ? '+$' : '-$'}${Math.abs(s.net_usd).toFixed(4)}</td>
            </tr>`;
          }).join('');
        }

        const logsEl = document.getElementById('logs');
        if (!d.recent_events || d.recent_events.length === 0) {
          logsEl.innerHTML = '<div class="log-line">Aguardando primeira movimentação do grid...</div>';
        } else {
          logsEl.innerHTML = d.recent_events.map(e => `<div class="log-line">${e}</div>`).join('');
        }
      } catch (err) {
        console.error('Erro ao atualizar painel:', err);
      }
    }

    refreshDashboard();
    setInterval(refreshDashboard, 5000);
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard() -> HTMLResponse:
    ensure_engine_started()
    return HTMLResponse(content=DASHBOARD_HTML)
