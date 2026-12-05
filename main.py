import os
import time
import logging
import threading
from typing import Dict, Any, Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from eth_account import Account
from hyperliquid.info import Info
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("robo3-btc")

# ==========================================
# 1. CONFIGURAÇÕES DO ROBÔ 3 (BTC / HYPERLIQUID)
# ==========================================
COIN = os.getenv("HL_COIN", "BTC")
BANKROLL_USD = float(os.getenv("BANKROLL_USD", "200.0"))
SLICE_NOTIONAL = float(os.getenv("SLICE_NOTIONAL", "10.0"))
MIN_ORDER_NOTIONAL = float(os.getenv("MIN_ORDER_NOTIONAL", "10.0"))
MAX_OPEN_SLICES = int(os.getenv("MAX_OPEN_SLICES", "30"))
MAX_LEVERAGE = float(os.getenv("MAX_LEVERAGE", "2.0"))
GRID_STEP_PCT = float(os.getenv("GRID_STEP_PCT", "0.008"))          # 0.80%
PROFIT_DEFENSE_PCT = float(os.getenv("PROFIT_DEFENSE_PCT", "0.008"))
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "5.0"))

DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() in ("1", "true", "yes", "on")
HL_PRIVATE_KEY = os.getenv("HL_API_PRIVATE_KEY", "").strip()
HL_ACCOUNT_ADDRESS = os.getenv("HL_ACCOUNT_ADDRESS", "").strip()
HL_USE_TESTNET = os.getenv("HL_USE_TESTNET", "false").strip().lower() in ("1", "true", "yes", "on")

BASE_URL = constants.TESTNET_API_URL if HL_USE_TESTNET else constants.MAINNET_API_URL

app = FastAPI(title="Painel Robô 3 - BTC")

state: Dict[str, Any] = {
    "coin": COIN,
    "dry_run": DRY_RUN,
    "bankroll_usd": BANKROLL_USD,
    "slice_notional": SLICE_NOTIONAL,
    "min_order_notional": MIN_ORDER_NOTIONAL,
    "max_open_slices": MAX_OPEN_SLICES,
    "max_leverage": MAX_LEVERAGE,
    "grid_step_pct": GRID_STEP_PCT,
    "open_slices": 0,
    "anchor_price": None,
    "last_mid_price": None,
    "last_action": "Aguardando ciclo",
    "last_order_response": None,
    "error": None,
}


def build_exchange_client() -> Optional[Exchange]:
    if not HL_PRIVATE_KEY or not HL_ACCOUNT_ADDRESS:
        raise ValueError("Defina HL_API_PRIVATE_KEY e HL_ACCOUNT_ADDRESS nas variáveis de ambiente.")
    wallet = Account.from_key(HL_PRIVATE_KEY)
    return Exchange(wallet=wallet, base_url=BASE_URL, account_address=HL_ACCOUNT_ADDRESS)


def get_mid_price(info: Info, coin: str) -> float:
    mids = info.all_mids()
    if coin not in mids:
        raise RuntimeError(f"Ativo {coin} não encontrado em all_mids()")
    return float(mids[coin])


def place_order(exchange: Optional[Exchange], is_buy: bool, price: float, usd_notional: float) -> Dict[str, Any]:
    notional = max(usd_notional, MIN_ORDER_NOTIONAL)
    max_notional_by_leverage = BANKROLL_USD * MAX_LEVERAGE
    max_notional_by_slices = MAX_OPEN_SLICES * SLICE_NOTIONAL
    notional_cap = min(max_notional_by_leverage, max_notional_by_slices)

    current_exposure = state["open_slices"] * SLICE_NOTIONAL
    if is_buy and (current_exposure + notional > notional_cap + 1e-9):
        return {"status": "skipped", "reason": "Teto de fatias/alavancagem atingido"}

    raw_sz = notional / price
    sz = round(raw_sz, 5)
    if sz <= 0 or (sz * price) < MIN_ORDER_NOTIONAL:
        return {"status": "skipped", "reason": "Tamanho abaixo do mínimo de $10"}

    limit_px = round(price * (1.0015 if is_buy else 0.9985), 1)

    if DRY_RUN:
        msg = f"[DRY_RUN] {'BUY' if is_buy else 'SELL'} {COIN} sz={sz} @ ~{limit_px} (${notional:.2f})"
        logger.info(msg)
        return {"status": "dry_run", "side": "BUY" if is_buy else "SELL", "sz": sz, "px": limit_px}

    if exchange is None:
        raise RuntimeError("Cliente Exchange não inicializado para modo real.")

    order_result = exchange.order(
        name=COIN,
        is_buy=is_buy,
        sz=sz,
        limit_px=limit_px,
        order_type={"limit": {"tif": "Ioc"}},
        reduce_only=not is_buy,
    )
    logger.info(f"[LIVE] Ordem enviada ({'BUY' if is_buy else 'SELL'}): {order_result}")
    return order_result


def run_step(info: Info, exchange: Optional[Exchange]) -> None:
    mid = get_mid_price(info, COIN)
    state["last_mid_price"] = mid
    state["error"] = None

    if state["anchor_price"] is None:
        state["anchor_price"] = mid

    anchor = state["anchor_price"]
    drop_pct = (anchor - mid) / anchor
    rise_pct = (mid - anchor) / anchor

    if drop_pct >= GRID_STEP_PCT and state["open_slices"] < MAX_OPEN_SLICES:
        res = place_order(exchange, is_buy=True, price=mid, usd_notional=SLICE_NOTIONAL)
        state["last_order_response"] = res
        if res.get("status") in ("dry_run", "ok") or "response" in res:
            state["open_slices"] += 1
            state["anchor_price"] = mid
            state["last_action"] = f"BUY fatia #{state['open_slices']} (${SLICE_NOTIONAL:.0f}) @ {mid:.1f}"

    elif rise_pct >= PROFIT_DEFENSE_PCT and state["open_slices"] > 0:
        res = place_order(exchange, is_buy=False, price=mid, usd_notional=SLICE_NOTIONAL)
        state["last_order_response"] = res
        if res.get("status") in ("dry_run", "ok") or "response" in res:
            state["open_slices"] -= 1
            state["anchor_price"] = mid
            state["last_action"] = f"SELL defesa fatia (restam {state['open_slices']}) @ {mid:.1f}"


@app.get("/", response_class=HTMLResponse)
def painel() -> str:
    modo_label = "SIMULAÇÃO (DRY_RUN=true)" if state["dry_run"] else "MODO REAL (DRY_RUN=false)"
    modo_cor = "#f59e0b" if state["dry_run"] else "#10b981"
    exposicao_atual = state["open_slices"] * state["slice_notional"]
    teto_exposicao = min(state["bankroll_usd"] * state["max_leverage"], state["max_open_slices"] * state["slice_notional"])
    preco_txt = f"${state['last_mid_price']:,.1f}" if state["last_mid_price"] is not None else "—"
    ancora_txt = f"${state['anchor_price']:,.1f}" if state["anchor_price"] is not None else "—"

    return f"""
    <!DOCTYPE html>
    <html lang="pt-BR">
    <head>
      <meta charset="UTF-8">
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <meta http-equiv="refresh" content="5">
      <title>Painel Robô 3 - {COIN}</title>
      <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: system-ui, -apple-system, sans-serif; }}
        body {{ background: #090d16; color: #e5e7eb; padding: 20px; }}
        .wrap {{ max-width: 980px; margin: 0 auto; }}
        .top {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }}
        .title {{ font-size: 22px; font-weight: 700; color: #f9fafb; }}
        .badge {{ padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700; background: #111827; border: 1px solid {modo_cor}; color: {modo_cor}; }}
        .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 14px; margin-bottom: 18px; }}
        .card {{ background: #111827; border: 1px solid #1f2937; border-radius: 14px; padding: 16px; }}
        .label {{ font-size: 12px; color: #9ca3af; margin-bottom: 6px; }}
        .val {{ font-size: 20px; font-weight: 700; color: #f9fafb; }}
        .sub {{ font-size: 12px; color: #6b7280; margin-top: 4px; }}
        .panel {{ background: #111827; border: 1px solid #1f2937; border-radius: 14px; padding: 16px; margin-bottom: 14px; }}
        .row {{ display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid #1f2937; font-size: 14px; gap: 12px; }}
        .row:last-child {{ border-bottom: none; }}
        .err {{ color: #f87171; }}
        .ok {{ color: #34d399; }}
      </style>
    </head>
    <body>
      <div class="wrap">
        <div class="top">
          <div class="title">Painel Robô 3 · {COIN} (Hyperliquid)</div>
          <div class="badge">{modo_label}</div>
        </div>

        <div class="grid">
          <div class="card">
            <div class="label">Banca / Margem</div>
            <div class="val">${state['bankroll_usd']:.2f}</div>
            <div class="sub">Alav. máx.: {state['max_leverage']:.1f}x · Degrau: {state['grid_step_pct']*100:.2f}%</div>
          </div>
          <div class="card">
            <div class="label">Fatia / Exposição</div>
            <div class="val">${state['slice_notional']:.2f}</div>
            <div class="sub">Aberta: ${exposicao_atual:.2f} / Teto: ${teto_exposicao:.2f}</div>
          </div>
          <div class="card">
            <div class="label">Preço {COIN} / Âncora</div>
            <div class="val">{preco_txt}</div>
            <div class="sub">Âncora: {ancora_txt}</div>
          </div>
          <div class="card">
            <div class="label">Fatias Abertas</div>
            <div class="val">{state['open_slices']} / {state['max_open_slices']}</div>
            <div class="sub">Mínimo por ordem: ${state['min_order_notional']:.2f}</div>
          </div>
        </div>

        <div class="panel">
          <div class="row"><span>Última ação</span><span>{state['last_action']}</span></div>
          <div class="row"><span>Último retorno</span><span>{state['last_order_response'] or '—'}</span></div>
          <div class="row"><span>Status de erro</span><span class="{'err' if state['error'] else 'ok'}">{state['error'] or 'Nenhum erro'}</span></div>
        </div>
      </div>
    </body>
    </html>
    """


@app.on_event("startup")
def start_loop() -> None:
    info = Info(BASE_URL, skip_ws=True)
    exchange = None if DRY_RUN else build_exchange_client()

    if not DRY_RUN and exchange is not None:
        try:
            lev_res = exchange.update_leverage(int(MAX_LEVERAGE), COIN, is_cross=True)
            logger.info(f"Alavancagem {MAX_LEVERAGE}x configurada para {COIN}: {lev_res}")
        except Exception as exc:
            logger.error(f"Falha ao ajustar alavancagem inicial: {exc}")

    def loop() -> None:
        while True:
            try:
                run_step(info, exchange)
            except Exception as exc:
                state["error"] = str(exc)
                logger.error(f"Erro no ciclo do robô: {exc}")
            time.sleep(POLL_SECONDS)

    threading.Thread(target=loop, daemon=True).start()
