import json
import logging
import math
import os
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("robo3-btc")


@dataclass
class BotConfig:
    symbol: str = "BTC"
    bankroll_usd: float = 300.0
    max_leverage: float = 4.0
    slice_notional_usd: float = 10.0
    grid_step_pct: float = 0.80
    take_profit_pct: float = 3.0
    early_exit_pct: float = 0.8
    max_jump_pct: float = 0.08
    tick_interval_sec: float = 5.0
    dry_run: bool = False
    hyperliquid_info_url: str = "https://api.hyperliquid.xyz/info"


@dataclass
class BotState:
    price_history: List[float] = field(default_factory=list)
    last_valid_price: Optional[float] = None
    open_slices: List[Dict[str, Any]] = field(default_factory=list)
    realized_pnl_usd: float = 0.0
    buys_count: int = 0
    sells_count: int = 0
    last_source: str = "init"
    last_error: Optional[str] = None


class BtcDCAGridEngine:
    def __init__(self, cfg: BotConfig) -> None:
        self.cfg = cfg
        self.state = BotState()
        self._sim_step = 0

    def _post_info(self, payload: Dict[str, Any], timeout: float = 5.0) -> Any:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.cfg.hyperliquid_info_url,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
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
            self.state.last_source = "hyperliquid_l2"
            return {
                "price": round(mid, 4),
                "spread_pct": round(spread_pct, 4),
            }
        except Exception as exc:
            logger.debug("Falha ao consultar l2Book (%s): %s", self.cfg.symbol, exc)
            return self._fetch_secondary_price_only()

    def _fetch_secondary_price_only(self) -> Optional[Dict[str, float]]:
        endpoints = [
            "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT",
            "https://rest.coincap.io/v3/assets/bitcoin",
        ]
        for url in endpoints:
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))

                if "price" in payload:
                    price = float(payload["price"])
                else:
                    price = float((payload.get("data") or {}).get("priceUsd", 0.0))

                if price > 0:
                    self.state.last_source = "secondary_read_only"
                    return {
                        "price": round(price, 4),
                        "spread_pct": 0.0,
                    }
            except Exception as exc:
                logger.debug("Falha na leitura secundária (%s): %s", url, exc)

        return None

    def _compute_composite_score(
        self,
        ema_fast: Optional[float],
        ema_mid: Optional[float],
        bb_pct_b: Optional[float],
        atr_pct: Optional[float],
        spread_pct: Optional[float],
    ) -> float:
        hist = self.state.price_history
        if not hist:
            return 0.0
        last_px = hist[-1]

        trend_score = 18.0
        if ema_fast is not None and ema_mid is not None and ema_mid > 0:
            diff_pct = ((last_px - ema_mid) / ema_mid) * 100.0
            if ema_fast >= ema_mid and diff_pct >= -1.2:
                trend_score = 32.0
            elif abs(diff_pct) <= 2.0:
                trend_score = 26.0
            else:
                trend_score = 12.0

        bb_score = 20.0
        if bb_pct_b is not None:
            if bb_pct_b <= 0.25:
                bb_score = 30.0
            elif bb_pct_b <= 0.65:
                bb_score = 24.0
            else:
                bb_score = 10.0

        vol_spread_score = 20.0
        if atr_pct is not None and 0.2 <= atr_pct <= 3.5:
            vol_spread_score += 10.0
        if spread_pct is not None and spread_pct <= 0.15:
            vol_spread_score += 5.0

        return round(min(100.0, max(0.0, trend_score + bb_score + vol_spread_score)), 2)

    def _calc_ema(self, period: int) -> Optional[float]:
        hist = self.state.price_history
        if len(hist) < period:
            return None
        k = 2.0 / (period + 1)
        ema = sum(hist[:period]) / period
        for px in hist[period:]:
            ema = (px * k) + (ema * (1.0 - k))
        return ema

    def _calc_bb_pct_b(self, period: int = 20, num_std: float = 2.0) -> Optional[float]:
        hist = self.state.price_history
        if len(hist) < period:
            return None
        window = hist[-period:]
        mean = sum(window) / period
        variance = sum((x - mean) ** 2 for x in window) / period
        std = math.sqrt(variance)
        if std == 0:
            return 0.5
        upper = mean + (num_std * std)
        lower = mean - (num_std * std)
        if upper == lower:
            return 0.5
        return (hist[-1] - lower) / (upper - lower)

    def _calc_atr_pct(self, period: int = 14) -> Optional[float]:
        hist = self.state.price_history
        if len(hist) < period + 1 or hist[-1] <= 0:
            return None
        diffs = [abs(hist[i] - hist[i - 1]) for i in range(-period, 0)]
        atr = sum(diffs) / period
        return (atr / hist[-1]) * 100.0

    def step(self) -> Dict[str, Any]:
        snap = self.fetch_hyperliquid_book_data()
        if not snap or snap.get("price", 0.0) <= 0:
            self.state.last_error = "Sem leitura válida na 1.ª ou 2.ª porta"
            return {"status": "skipped", "reason": self.state.last_error}

        price = float(snap["price"])
        spread_pct = float(snap.get("spread_pct", 0.0) or 0.0)

        if self.state.last_valid_price and self.state.last_valid_price > 0:
            jump_pct = abs(price - self.state.last_valid_price) / self.state.last_valid_price
            if jump_pct > self.cfg.max_jump_pct:
                msg = f"Salto ignorado ({jump_pct * 100:.2f}%): {price} vs {self.state.last_valid_price}"
                logger.warning(msg)
                self.state.last_error = msg
                return {"status": "skipped", "reason": msg}

        self.state.last_valid_price = price
        self.state.last_error = None
        self.state.price_history.append(price)
        if len(self.state.price_history) > 300:
            self.state.price_history = self.state.price_history[-300:]

        ema_fast = self._calc_ema(9)
        ema_mid = self._calc_ema(21)
        bb_pct_b = self._calc_bb_pct_b(20, 2.0)
        atr_pct = self._calc_atr_pct(14)
        score = self._compute_composite_score(ema_fast, ema_mid, bb_pct_b, atr_pct, spread_pct)

        remaining_slices: List[Dict[str, Any]] = []
        for sl in self.state.open_slices:
            entry_px = sl["entry_price"]
            gain_pct = ((price - entry_px) / entry_px) * 100.0
            if gain_pct >= self.cfg.take_profit_pct or (score < 50.0 and gain_pct >= self.cfg.early_exit_pct):
                pnl_usd = sl["notional_usd"] * (gain_pct / 100.0)
                self.state.realized_pnl_usd += pnl_usd
                self.state.sells_count += 1
            else:
                remaining_slices.append(sl)
        self.state.open_slices = remaining_slices

        can_open = (len(self.state.open_slices) * self.cfg.slice_notional_usd) < self.cfg.bankroll_usd
        grid_ok = True
        if self.state.open_slices:
            last_entry = self.state.open_slices[-1]["entry_price"]
            grid_ok = ((last_entry - price) / last_entry) * 100.0 >= self.cfg.grid_step_pct

        if can_open and grid_ok and score >= 80.0:
            self.state.open_slices.append(
                {
                    "entry_price": price,
                    "notional_usd": self.cfg.slice_notional_usd,
                }
            )
            self.state.buys_count += 1

        return {
            "status": "ok",
            "price": price,
            "spread_pct": spread_pct,
            "source": self.state.last_source,
            "score": score,
            "open_slices": len(self.state.open_slices),
            "buys": self.state.buys_count,
            "sells": self.state.sells_count,
            "realized_pnl_usd": round(self.state.realized_pnl_usd, 4),
        }


config = BotConfig(
    symbol=os.getenv("BOT_SYMBOL", "BTC"),
    bankroll_usd=float(os.getenv("BANKROLL_USD", "300.0")),
    slice_notional_usd=float(os.getenv("SLICE_NOTIONAL_USD", "10.0")),
    dry_run=os.getenv("DRY_RUN", "false").lower() == "true",
)
engine = BtcDCAGridEngine(config)
app = FastAPI(title="Robo3-btc")


@app.get("/api/status")
def api_status() -> Dict[str, Any]:
    result = engine.step()
    return {
        "last_tick": result,
        "last_valid_price": engine.state.last_valid_price,
        "source": engine.state.last_source,
        "last_error": engine.state.last_error,
        "open_slices": len(engine.state.open_slices),
        "buys": engine.state.buys_count,
        "sells": engine.state.sells_count,
        "realized_pnl_usd": round(engine.state.realized_pnl_usd, 4),
    }


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return """
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"><title>Robo3-btc</title></head>
    <body style="font-family: sans-serif; padding: 20px;">
      <h2>Robo3-btc — Status</h2>
      <pre id="out">Carregando...</pre>
      <script>
        async function refresh() {
          const r = await fetch('/api/status');
          const d = await r.json();
          document.getElementById('out').textContent = JSON.stringify(d, null, 2);
        }
        refresh();
        setInterval(refresh, 5000);
      </script>
    </body>
    </html>
    """
