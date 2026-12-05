import os
import re
import time
import logging
import threading
from collections import deque
from typing import Dict, Any

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from eth_account import Account
from hyperliquid.info import Info
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("robo3-btc")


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


# ==========================================
# 1. CONFIGURAÇÕES DO ROBÔ 3 (BTC / HYPERLIQUID — MODO REAL)
# ==========================================
COIN = (os.getenv("HL_COIN") or "BTC").strip().strip("'").strip('"').upper() or "BTC"
BANKROLL_USD = parse_float("BANKROLL_USD", 200.0)
SLICE_NOTIONAL = parse_float("SLICE_NOTIONAL", 10.0)
MIN_ORDER_NOTIONAL = parse_float("MIN_ORDER_NOTIONAL", 10.0)
MAX_OPEN_SLICES = parse_int("MAX_OPEN_SLICES", 30)
MAX_LEVERAGE = parse_float("MAX_LEVERAGE", 2.0)
GRID_STEP_PCT = parse_float("GRID_STEP_PCT", 0.008)          # 0.80%
PROFIT_DEFENSE_PCT = parse_float("PROFIT_DEFENSE_PCT", 0.008)
FEE_RATE_PER_SIDE = parse_float("FEE_RATE_PER_SIDE", 0.00045)
POLL_SECONDS = parse_float("POLL_SECONDS", 5.0)

DRY_RUN = parse_bool("DRY_RUN", False)
HL_PRIVATE_KEY = (os.getenv("HL_API_PRIVATE_KEY") or "").strip().strip("'").strip('"')
HL_ACCOUNT_ADDRESS = (os.getenv("HL_ACCOUNT_ADDRESS") or "").strip().strip("'").strip('"')
HL_USE_TESTNET = parse_bool("HL_USE_TESTNET", False)

BASE_URL = constants.TESTNET_API_URL if HL_USE_TESTNET else constants.MAINNET_API_URL

app = FastAPI(title="Robô 3 — Hyperliquid BTC")

logs_history: deque = deque(maxlen=30)
trades_history: deque = deque(maxlen=25)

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
    "orders_sent": 0,
    "last_action": "Aguardando ciclo real",
    "last_order_response": None,
    "error": None,
}


def push_log(msg: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    logs_history.appendleft(f"[{stamp}] {msg}")
    logger.info(msg)


def build_exchange_client() -> Exchange:
    if not HL_PRIVATE_KEY or not HL_ACCOUNT_ADDRESS:
        raise ValueError("Defina HL_API_PRIVATE_KEY e HL_ACCOUNT_ADDRESS nas variáveis de ambiente.")
    wallet = Account.from_key(HL_PRIVATE_KEY)
    return Exchange(wallet=wallet, base_url=BASE_URL, account_address=HL_ACCOUNT_ADDRESS)


def get_mid_price(info: Info, coin: str) -> float:
    mids = info.all_mids()
    if coin not in mids:
        raise RuntimeError(f"Ativo {coin} não encontrado em all_mids()")
    return float(mids[coin])


def place_order(exchange: Exchange | None, is_buy: bool, price: float, usd_notional: float) -> Dict[str, Any]:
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
    side_txt = "BUY" if is_buy else "SELL"

    if DRY_RUN:
        push_log(f"[DRY_RUN] {side_txt} {COIN} sz={sz} @ ${limit_px:,.1f} (${notional:.2f})")
        return {"status": "dry_run", "side": side_txt, "sz": sz, "px": limit_px, "fee_est": fee_est}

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
    push_log(f"[LIVE] {side_txt} {COIN} sz={sz} @ ${limit_px:,.1f} -> {order_result}")
    if isinstance(order_result, dict):
        order_result.setdefault("fee_est", fee_est)
    return order_result


def run_step(info: Info, exchange: Exchange | None) -> None:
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
            state["orders_sent"] += 1
            state["total_fees_est"] += float(res.get("fee_est", SLICE_NOTIONAL * FEE_RATE_PER_SIDE))
            state["last_action"] = f"BUY fatia #{new_slices} (${SLICE_NOTIONAL:.0f}) @ ${mid:,.1f}"
            trades_history.appendleft({
                "hora": time.strftime("%H:%M:%S"),
                "lado": "BUY",
                "preco": f"${mid:,.1f}",
                "valor": f"${SLICE_NOTIONAL:.2f}",
                "fatias": f"{new_slices}/{MAX_OPEN_SLICES}",
                "status": "DRY_RUN" if DRY_RUN else "ORDEM_REAL",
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
            state["orders_sent"] += 1
            if state["open_slices"] == 0:
                state["avg_entry_price"] = None
            state["anchor_price"] = mid
            state["last_action"] = f"SELL defesa @ ${mid:,.1f} (restam {state['open_slices']})"
            trades_history.appendleft({
                "hora": time.strftime("%H:%M:%S"),
                "lado": "SELL",
                "preco": f"${mid:,.1f}",
                "valor": f"${SLICE_NOTIONAL:.2f}",
                "fatias": f"{state['open_slices']}/{MAX_OPEN_SLICES}",
                "status": "DRY_RUN" if DRY_RUN else "ORDEM_REAL",
            })


def calc_unrealized_pnl() -> float:
    mid = state["last_mid_price"]
    avg = state["avg_entry_price"]
    slices = state["open_slices"]
    if mid is None or avg is None or slices <= 0:
        return 0.0
    return ((mid - avg) / avg) * (slices * SLICE_NOTIONAL)


@app.get("/", response_class=HTMLResponse)
def painel() -> str:
    modo_txt = "DRY_RUN (OFF)" if state["dry_run"] else "MODO REAL ATIVO"
    modo_cor = "#f59e0b" if state["dry_run"] else "#22c55e"
    exposicao_atual = state["open_slices"] * state["slice_notional"]
    teto_exposicao = min(state["bankroll_usd"] * state["max_leverage"], state["max_open_slices"] * state["slice_notional"])
    unrealized = calc_unrealized_pnl()
    net_realized = state["realized_pnl_gross"] - state["total_fees_est"]
    total_pnl = net_realized + unrealized

    preco_txt = f"${state['last_mid_price']:,.1f}" if state["last_mid_price"] is not None else "—"
    ancora_txt = f"${state['anchor_price']:,.1f}" if state["anchor_price"] is not None else "—"
    medio_txt = f"${state['avg_entry_price']:,.1f}" if state["avg_entry_price"] is not None else "—"

    rows_html = "".join(
        f"<tr>"
        f"<td>{t['hora']}</td>"
        f"<td style='color:{'#38bdf8' if t['lado']=='BUY' else '#f472b6'};font-weight:700'>{t['lado']}</td>"
        f"<td>{COIN}</td>"
        f"<td>{t['valor']}</td>"
        f"<td>{t['preco']}</td>"
        f"<td>{t['fatias']}</td>"
        f"<td>{t['status']}</td>"
        f"</tr>"
        for t in list(trades_history)
    ) or "<tr><td colspan='7' style='color:#64748b;text-align:center;padding:14px'>Nenhuma operação real executada ainda</td></tr>"

    logs_html = "<br>".join(list(logs_history)) if logs_history else "<span style='color:#64748b'>Aguardando eventos ao vivo...</span>"

    return f"""
    <!DOCTYPE html>
    <html lang="pt-BR">
    <head>
      <meta charset="UTF-8">
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <meta http-equiv="refresh" content="5">
      <title>Robô 3 — Hyperliquid {COIN}</title>
      <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: Inter, system-ui, -apple-system, sans-serif; }}
        body {{ background: #070b12; color: #e2e8f0; padding: 18px; }}
        .container {{ max-width: 1180px; margin: 0 auto; }}
        .header {{ margin-bottom: 12px; }}
        .header h1 {{ font-size: 22px; font-weight: 800; color: #f8fafc; }}
        .subbar {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; font-size: 12px; color: #94a3b8; margin-bottom: 14px; }}
        .pill {{ padding: 4px 10px; border-radius: 6px; font-weight: 700; background: #0f172a; border: 1px solid {modo_cor}; color: {modo_cor}; }}
        .strip {{ background: #0f172a; border: 1px solid #1e293b; border-left: 3px solid #22c55e; border-radius: 8px; padding: 10px 14px; font-size: 12px; color: #cbd5e1; margin-bottom: 14px; }}
        .cards-5 {{ display: grid; grid-template-columns: repeat(5, minmax(150px, 1fr)); gap: 10px; margin-bottom: 10px; }}
        .cards-4 {{ display: grid; grid-template-columns: repeat(4, minmax(170px, 1fr)); gap: 10px; margin-bottom: 14px; }}
        @media (max-width: 900px) {{ .cards-5, .cards-4 {{ grid-template-columns: repeat(2, 1fr); }} }}
        .card {{ background: #0f172a; border: 1px solid #1e293b; border-radius: 10px; padding: 14px; }}
        .card-lbl {{ font-size: 11px; color: #94a3b8; margin-bottom: 6px; }}
        .card-val {{ font-size: 20px; font-weight: 800; color: #f8fafc; }}
        .card-sub {{ font-size: 11px; color: #64748b; margin-top: 4px; }}
        .section-title {{ font-size: 15px; font-weight: 700; color: #f1f5f9; margin: 14px 0 8px; }}
        .table-wrap {{ background: #0f172a; border: 1px solid #1e293b; border-radius: 10px; overflow-x: auto; margin-bottom: 14px; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
        th {{ background: #111b2e; color: #94a3b8; font-weight: 700; text-align: left; padding: 10px; border-bottom: 1px solid #1e293b; }}
        td {{ padding: 9px 10px; border-bottom: 1px solid #162033; color: #e2e8f0; }}
        .log-box {{ background: #0b101b; border: 1px solid #1e293b; border-radius: 10px; padding: 12px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: #cbd5e1; max-height: 200px; overflow-y: auto; line-height: 1.55; }}
        .err {{ color: #f87171; }}
        .ok {{ color: #4ade80; }}
      </style>
    </head>
    <body>
      <div class="container">
        <div class="header">
          <h1>⚡ Robô 3 — Hyperliquid {COIN} Grid (${state['bankroll_usd']:.0f} Banca · ${state['slice_notional']:.0f} Fatia)</h1>
        </div>
        <div class="subbar">
          <div>Par: {COIN} · Alavancagem: {state['max_leverage']:.1f}x · Degrau: {state['grid_step_pct']*100:.2f}% · Máx. Fatias: {state['max_open_slices']}</div>
          <div class="pill">{modo_txt}</div>
        </div>
        <div class="strip">
          <b>Status:</b> {state['last_action']} &nbsp;|&nbsp; <b>Preço {COIN}:</b> {preco_txt} &nbsp;|&nbsp; <b>Âncora:</b> {ancora_txt} &nbsp;|&nbsp; <b>Erro:</b> <span class="{'err' if state['error'] else 'ok'}">{state['error'] or 'Nenhum'}</span>
        </div>

        <div class="cards-5">
          <div class="card">
            <div class="card-lbl">Banca / Margem</div>
            <div class="card-val">${state['bankroll_usd']:.2f}</div>
            <div class="card-sub">Alav. máx. {state['max_leverage']:.1f}x</div>
          </div>
          <div class="card">
            <div class="card-lbl">Fatia / Ordem</div>
            <div class="card-val">${state['slice_notional']:.2f}</div>
            <div class="card-sub">Mínimo ${state['min_order_notional']:.2f}</div>
          </div>
          <div class="card">
            <div class="card-lbl">Fatias Abertas</div>
            <div class="card-val">{state['open_slices']} / {state['max_open_slices']}</div>
            <div class="card-sub">Degrau {state['grid_step_pct']*100:.2f}%</div>
          </div>
          <div class="card">
            <div class="card-lbl">Exposição Atual</div>
            <div class="card-val">${exposicao_atual:.2f}</div>
            <div class="card-sub">Teto ${teto_exposicao:.2f}</div>
          </div>
          <div class="card">
            <div class="card-lbl">Ordens / Ciclos</div>
            <div class="card-val">{state['orders_sent']} / {state['cycles_completed']}</div>
            <div class="card-sub">Médio {medio_txt}</div>
          </div>
        </div>

        <div class="cards-4">
          <div class="card">
            <div class="card-lbl">Preço Atual {COIN}</div>
            <div class="card-val">{preco_txt}</div>
            <div class="card-sub">Atualiza a cada {POLL_SECONDS:.0f}s</div>
          </div>
          <div class="card">
            <div class="card-lbl">PnL Realizado Líq.</div>
            <div class="card-val">${net_realized:+.4f}</div>
            <div class="card-sub">Taxas est.: ${state['total_fees_est']:.4f}</div>
          </div>
          <div class="card">
            <div class="card-lbl">PnL Não Realizado</div>
            <div class="card-val">${unrealized:+.4f}</div>
            <div class="card-sub">Sobre ${exposicao_atual:.2f} aberto</div>
          </div>
          <div class="card">
            <div class="card-lbl">Resultado Total Est.</div>
            <div class="card-val">${total_pnl:+.4f}</div>
            <div class="card-sub">Regra 777: 30/35/35 nos lucros</div>
          </div>
        </div>

        <div class="section-title">Histórico de operações</div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Hora</th>
                <th>Lado</th>
                <th>Ativo</th>
                <th>Valor</th>
                <th>Preço</th>
                <th>Fatias</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>{rows_html}</tbody>
          </table>
        </div>

        <div class="section-title">Logs ao vivo</div>
        <div class="log-box">{logs_html}</div>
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
            push_log(f"Alavancagem {MAX_LEVERAGE}x ativada para {COIN}: {lev_res}")
        except Exception as exc:
            push_log(f"Erro ao ajustar alavancagem inicial: {exc}")

    def loop() -> None:
        while True:
            try:
                run_step(info, exchange)
            except Exception as exc:
                state["error"] = str(exc)
                push_log(f"Erro no ciclo: {exc}")
            time.sleep(POLL_SECONDS)

    threading.Thread(target=loop, daemon=True).start()
