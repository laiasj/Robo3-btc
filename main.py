import os
import time
import logging
import threading
from collections import deque
from typing import Dict, Any, Optional, List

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
FEE_RATE_PER_SIDE = float(os.getenv("FEE_RATE_PER_SIDE", "0.00045"))
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "5.0"))

DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() in ("1", "true", "yes", "on")
HL_PRIVATE_KEY = os.getenv("HL_API_PRIVATE_KEY", "").strip()
HL_ACCOUNT_ADDRESS = os.getenv("HL_ACCOUNT_ADDRESS", "").strip()
HL_USE_TESTNET = os.getenv("HL_USE_TESTNET", "false").strip().lower() in ("1", "true", "yes", "on")

BASE_URL = constants.TESTNET_API_URL if HL_USE_TESTNET else constants.MAINNET_API_URL

app = FastAPI(title="Painel Robô 3 - BTC")

logs_history: deque = deque(maxlen=25)
trades_history: deque = deque(maxlen=20)

state: Dict[str, Any] = {
    "coin": COIN,
    "dry_run": DRY_RUN,
    "bankroll_usd": BANKROLL_USD,
    "slice_notional": SLICE_NOTIONAL,
    "min_order_notional": MIN_ORDER_NOTIONAL,
    "max_open_slices": MAX_OPEN_SLICES,
    "max_leverage": MAX_LEVERAGE,
    "grid_step_pct": GRID_STEP_PCT,
    "profit_defense_pct": PROFIT_DEFENSE_PCT,
    "open_slices": 0,
    "avg_entry_price": None,
    "anchor_price": None,
    "last_mid_price": None,
    "realized_pnl_gross": 0.0,
    "total_fees_est": 0.0,
    "cycles_completed": 0,
    "last_action": "Aguardando ciclo",
    "last_order_response": None,
    "error": None,
}


def push_log(msg: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    entry = f"[{stamp}] {msg}"
    logs_history.appendleft(entry)
    logger.info(msg)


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
    fee_est = (sz * limit_px) * FEE_RATE_PER_SIDE

    if DRY_RUN:
        side_txt = "BUY" if is_buy else "SELL"
        push_log(f"[DRY_RUN] {side_txt} {COIN} sz={sz} @ ${limit_px:,.1f} (${notional:.2f})")
        return {
            "status": "dry_run",
            "side": side_txt,
            "sz": sz,
            "px": limit_px,
            "fee_est": fee_est,
        }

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
    push_log(f"[LIVE] Ordem {'BUY' if is_buy else 'SELL'} enviada: {order_result}")
    if isinstance(order_result, dict):
        order_result.setdefault("fee_est", fee_est)
    return order_result


def run_step(info: Info, exchange: Optional[Exchange]) -> None:
    mid = get_mid_price(info, COIN)
    state["last_mid_price"] = mid
    state["error"] = None

    if state["anchor_price"] is None:
        state["anchor_price"] = mid
        push_log(f"Âncora inicial definida em ${mid:,.1f}")

    anchor = state["anchor_price"]
    drop_pct = (anchor - mid) / anchor
    rise_pct = (mid - anchor) / anchor

    if drop_pct >= GRID_STEP_PCT and state["open_slices"] < MAX_OPEN_SLICES:
        res = place_order(exchange, is_buy=True, price=mid, usd_notional=SLICE_NOTIONAL)
        state["last_order_response"] = res
        if res.get("status") in ("dry_run", "ok") or "response" in res:
            prev_slices = state["open_slices"]
            prev_avg = state["avg_entry_price"] if state["avg_entry_price"] is not None else mid
            new_slices = prev_slices + 1
            state["avg_entry_price"] = ((prev_avg * prev_slices) + mid) / new_slices
            state["open_slices"] = new_slices
            state["anchor_price"] = mid
            state["total_fees_est"] += float(res.get("fee_est", SLICE_NOTIONAL * FEE_RATE_PER_SIDE))
            state["last_action"] = f"BUY fatia #{new_slices} (${SLICE_NOTIONAL:.0f}) @ ${mid:,.1f}"
            trades_history.appendleft({
                "hora": time.strftime("%H:%M:%S"),
                "lado": "BUY",
                "preco": f"${mid:,.1f}",
                "valor": f"${SLICE_NOTIONAL:.2f}",
                "fatias": f"{new_slices}/{MAX_OPEN_SLICES}",
                "modo": "SIM" if DRY_RUN else "REAL",
            })

    elif rise_pct >= PROFIT_DEFENSE_PCT and state["open_slices"] > 0:
        res = place_order(exchange, is_buy=False, price=mid, usd_notional=SLICE_NOTIONAL)
        state["last_order_response"] = res
        if res.get("status") in ("dry_run", "ok") or "response" in res:
            avg_px = state["avg_entry_price"] if state["avg_entry_price"] is not None else mid
            gross_diff = ((mid - avg_px) / avg_px) * SLICE_NOTIONAL
            state["realized_pnl_gross"] += gross_diff
            state["total_fees_est"] += float(res.get("fee_est", SLICE_NOTIONAL * FEE_RATE_PER_SIDE))
            state["open_slices"] -= 1
            state["cycles_completed"] += 1
            if state["open_slices"] == 0:
                state["avg_entry_price"] = None
            state["anchor_price"] = mid
            state["last_action"] = f"SELL defesa @ ${mid:,.1f} (restam {state['open_slices']} fatias)"
            trades_history.appendleft({
                "hora": time.strftime("%H:%M:%S"),
                "lado": "SELL",
                "preco": f"${mid:,.1f}",
                "valor": f"${SLICE_NOTIONAL:.2f}",
                "fatias": f"{state['open_slices']}/{MAX_OPEN_SLICES}",
                "modo": "SIM" if DRY_RUN else "REAL",
            })


def calc_unrealized_pnl() -> float:
    mid = state["last_mid_price"]
    avg = state["avg_entry_price"]
    slices = state["open_slices"]
    if mid is None or avg is None or slices <= 0:
        return 0.0
    exposure = slices * SLICE_NOTIONAL
    return ((mid - avg) / avg) * exposure


@app.get("/", response_class=HTMLResponse)
def painel() -> str:
    modo_label = "SIMULAÇÃO (DRY_RUN=true)" if state["dry_run"] else "MODO REAL (DRY_RUN=false)"
    modo_cor = "#f59e0b" if state["dry_run"] else "#10b981"
    exposicao_atual = state["open_slices"] * state["slice_notional"]
    teto_exposicao = min(state["bankroll_usd"] * state["max_leverage"], state["max_open_slices"] * state["slice_notional"])
    margem_usada = exposicao_atual / state["max_leverage"] if state["max_leverage"] > 0 else 0.0
    margem_livre = max(0.0, state["bankroll_usd"] - margem_usada)

    unrealized = calc_unrealized_pnl()
    net_realized = state["realized_pnl_gross"] - state["total_fees_est"]
    total_pnl_est = net_realized + unrealized

    preco_txt = f"${state['last_mid_price']:,.1f}" if state["last_mid_price"] is not None else "—"
    ancora_txt = f"${state['anchor_price']:,.1f}" if state["anchor_price"] is not None else "—"
    medio_txt = f"${state['avg_entry_price']:,.1f}" if state["avg_entry_price"] is not None else "—"

    rows_html = ""
    for t in list(trades_history):
        cor_lado = "#34d399" if t["lado"] == "BUY" else "#60a5fa"
        rows_html += (
            f"<tr>"
            f"<td>{t['hora']}</td>"
            f"<td style='color:{cor_lado};font-weight:700'>{t['lado']}</td>"
            f"<td>{t['preco']}</td>"
            f"<td>{t['valor']}</td>"
            f"<td>{t['fatias']}</td>"
            f"<td>{t['modo']}</td>"
            f"</tr>"
        )
    if not rows_html:
        rows_html = "<tr><td colspan='6' style='color:#6b7280;text-align:center'>Nenhuma operação executada ainda</td></tr>"

    logs_html = "<br>".join(list(logs_history)) if logs_history else "<span style='color:#6b7280'>Sem logs ainda</span>"

    return f"""
    <!DOCTYPE html>
    <html lang="pt-BR">
    <head>
      <meta charset="UTF-8">
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <meta http-equiv="refresh" content="5">
      <title>Painel Robô 3 · {COIN}</title>
      <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: system-ui, -apple-system, sans-serif; }}
        body {{ background: #070b14; color: #e5e7eb; padding: 18px; }}
        .wrap {{ max-width: 1120px; margin: 0 auto; }}
        .top {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 18px; }}
        .title {{ font-size: 22px; font-weight: 800; color: #f9fafb; }}
        .subtop {{ font-size: 13px; color: #9ca3af; margin-top: 2px; }}
        .badge {{ padding: 7px 14px; border-radius: 999px; font-size: 12px; font-weight: 800; background: #0f172a; border: 1px solid {modo_cor}; color: {modo_cor}; }}
        .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin-bottom: 16px; }}
        .card {{ background: #0f172a; border: 1px solid #1e293b; border-radius: 14px; padding: 15px; }}
        .label {{ font-size: 12px; color: #94a3b8; margin-bottom: 6px; }}
        .val {{ font-size: 20px; font-weight: 800; color: #f8fafc; }}
        .sub {{ font-size: 12px; color: #64748b; margin-top: 5px; }}
        .two-col {{ display: grid; grid-template-columns: 1.35fr 1fr; gap: 14px; margin-bottom: 14px; }}
        @media (max-width: 860px) {{ .two-col {{ grid-template-columns: 1fr; }} }}
        .box {{ background: #0f172a; border: 1px solid #1e293b; border-radius: 14px; padding: 15px; }}
        .box-title {{ font-size: 14px; font-weight: 700; color: #f1f5f9; margin-bottom: 10px; }}
        .row {{ display: flex; justify-content: space-between; padding: 7px 0; border-bottom: 1px solid #1e293b; font-size: 13px; gap: 10px; }}
        .row:last-child {{ border-bottom: none; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
        th, td {{ padding: 8px 6px; border-bottom: 1px solid #1e293b; text-align: left; }}
        th {{ color: #94a3b8; font-size: 12px; }}
        .logs {{ background: #060911; border: 1px solid #1e293b; border-radius: 10px; padding: 10px; font-family: monospace; font-size: 12px; color: #cbd5e1; max-height: 220px; overflow-y: auto; line-height: 1.5; }}
        .ok {{ color: #34d399; }}
        .err {{ color: #f87171; }}
      </style>
    </head>
    <body>
      <div class="wrap">
        <div class="top">
          <div>
            <div class="title">Painel Robô 3 · {COIN} (Hyperliquid)</div>
            <div class="subtop">Banca ${state['bankroll_usd']:.2f} · Fatia ${state['slice_notional']:.2f} · Máx. {state['max_open_slices']} fatias · Alav. {state['max_leverage']:.1f}x · Degrau {state['grid_step_pct']*100:.2f}%</div>
          </div>
          <div class="badge">{modo_label}</div>
        </div>

        <div class="grid">
          <div class="card">
            <div class="label">Preço {COIN} / Âncora</div>
            <div class="val">{preco_txt}</div>
            <div class="sub">Âncora: {ancora_txt} · Médio: {medio_txt}</div>
          </div>
          <div class="card">
            <div class="label">Fatias & Exposição</div>
            <div class="val">{state['open_slices']} / {state['max_open_slices']}</div>
            <div class="sub">Aberta: ${exposicao_atual:.2f} / Teto: ${teto_exposicao:.2f}</div>
          </div>
          <div class="card">
            <div class="label">Margem & Alavancagem</div>
            <div class="val">${margem_livre:.2f} livre</div>
            <div class="sub">Usada: ${margem_usada:.2f} de ${state['bankroll_usd']:.2f} ({state['max_leverage']:.1f}x)</div>
          </div>
          <div class="card">
            <div class="label">PnL Estimado / Ciclos</div>
            <div class="val">${total_pnl_est:+.2f}</div>
            <div class="sub">Realizado líq.: ${net_realized:+.2f} · Não real.: ${unrealized:+.2f} · Ciclos: {state['cycles_completed']}</div>
          </div>
        </div>

        <div class="two-col">
          <div class="box">
            <div class="box-title">Histórico Recente de Ordens</div>
            <table>
              <thead>
                <tr><th>Hora</th><th>Lado</th><th>Preço</th><th>Valor</th><th>Fatias</th><th>Modo</th></tr>
              </thead>
              <tbody>{rows_html}</tbody>
            </table>
          </div>

          <div class="box">
            <div class="box-title">Estado do Robô & Diagnóstico</div>
            <div class="row"><span>Última ação</span><span>{state['last_action']}</span></div>
            <div class="row"><span>Taxas estimadas</span><span>${state['total_fees_est']:.2f}</span></div>
            <div class="row"><span>Último retorno API</span><span style="max-width:60%;word-break:break-all">{state['last_order_response'] or '—'}</span></div>
            <div class="row"><span>Status de erro</span><span class="{'err' if state['error'] else 'ok'}">{state['error'] or 'Nenhum erro'}</span></div>
          </div>
        </div>

        <div class="box">
          <div class="box-title">Logs ao Vivo</div>
          <div class="logs">{logs_html}</div>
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
            push_log(f"Alavancagem {MAX_LEVERAGE}x configurada para {COIN}: {lev_res}")
        except Exception as exc:
            push_log(f"Falha ao ajustar alavancagem inicial: {exc}")

    def loop() -> None:
        while True:
            try:
                run_step(info, exchange)
            except Exception as exc:
                state["error"] = str(exc)
                push_log(f"Erro no ciclo do robô: {exc}")
            time.sleep(POLL_SECONDS)

    threading.Thread(target=loop, daemon=True).start()
