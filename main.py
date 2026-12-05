import os
import time
import logging
from typing import Dict, Any, Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
import requests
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
GRID_STEP_PCT = float(os.getenv("GRID_STEP_PCT", "0.008"))  # 0.80%
PROFIT_DEFENSE_PCT = float(os.getenv("PROFIT_DEFENSE_PCT", "0.008"))
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "5.0"))

# Controle de modo real vs. simulação
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() in ("1", "true", "yes", "on")

# Credenciais / Carteira (sempre via variáveis de ambiente no Render)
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

    # Arredonda tamanho em BTC com segurança para evitar rejeição por precisão
    raw_sz = notional / price
    sz = round(raw_sz, 5)
    if sz <= 0 or (sz * price) < MIN_ORDER_NOTIONAL:
        return {"status": "skipped", "reason": "Tamanho abaixo do mínimo de $10"}

    # Preço limite ligeiramente agressivo para execução rápida na fatia de teste/grid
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

    # 1. Compra nova fatia de $10 se cair GRID_STEP_PCT (0.80%) da âncora
    if drop_pct >= GRID_STEP_PCT and state["open_slices"] < MAX_OPEN_SLICES:
        res = place_order(exchange, is_buy=True, price=mid, usd_notional=SLICE_NOTIONAL)
        state["last_order_response"] = res
        if res.get("status") in ("dry_run", "ok") or "response" in res:
            state["open_slices"] += 1
            state["anchor_price"] = mid
            state["last_action"] = f"BUY fatia #{state['open_slices']} (${SLICE_NOTIONAL:.0f}) @ {mid:.1f}"

    # 2. Defesa de lucro / realização parcial quando subir PROFIT_DEFENSE_PCT e houver fatias abertas
    elif rise_pct >= PROFIT_DEFENSE_PCT and state["open_slices"] > 0:
        res = place_order(exchange, is_buy=False, price=mid, usd_notional=SLICE_NOTIONAL)
        state["last_order_response"] = res
        if res.get("status") in ("dry_run", "ok") or "response" in res:
            state["open_slices"] -= 1
            state["anchor_price"] = mid
            state["last_action"] = f"SELL defesa fatia (restam {state['open_slices']}) @ {mid:.1f}"


@app.get("/", response_class=HTMLResponse)
def painel() -> str:
    return f"""
    <h2>Painel Robô 3 - {COIN}</h2>
    <p><b>Modo:</b> {'SIMULAÇÃO (DRY_RUN=true)' if state['dry_run'] else 'REAL (DRY_RUN=false)'}</p>
    <p><b>Banca:</b> ${state['bankroll_usd']:.2f} | <b>Fatia:</b> ${state['slice_notional']:.2f} | <b>Máx. fatias:</b> {state['max_open_slices']} (Teto: ${state['max_open_slices'] * state['slice_notional']:.2f} / Alav. máx. {state['max_leverage']}x)</p>
    <p><b>Preço atual {COIN}:</b> {state['last_mid_price']} | <b>Âncora:</b> {state['anchor_price']}</p>
    <p><b>Fatias abertas:</b> {state['open_slices']} | <b>Última ação:</b> {state['last_action']}</p>
    <p><b>Último retorno:</b> {state['last_order_response']}</p>
    <p><b>Erro:</b> {state['error']}</p>
    """


@app.on_event("startup")
def start_loop() -> None:
    import threading

    info = Info(BASE_URL, skip_ws=True)
    exchange = None if DRY_RUN else build_exchange_client()

    # Configura alavancagem máxima (2.0x) no ativo ao iniciar em modo real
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
