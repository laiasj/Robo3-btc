import threading
import time
from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, PlainTextResponse
import requests


app = FastAPI(title="Robo3-btc Modo Teste Ao Vivo (1h)")

# Parâmetros da operação simulada (Paper / Dry-Run)
BANCA_INICIAL = 50.00
LOTE_USD = 20.00
ALAVANCAGEM = 3.0
TAXA_PCT = 0.10
INTERVALO_CHECK_SEG = 20

_lock = threading.Lock()
_estado = {
    "iniciado_em": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    "ultimo_check": "-",
    "preco_atual": 0.0,
    "ultimo_candle_avaliado_ts": 0,
    "banca_usd": BANCA_INICIAL,
    "posicao": None,  # dict quando aberta, None quando livre
    "acertos": 0,
    "erros": 0,
    "historico": [],
    "ultimo_evento": "Iniciando motor de 1h...",
}

_worker_iniciado = False


def buscar_candles_1h(limite_dias: int = 5) -> list[dict]:
    url = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
    agora = int(time.time())
    inicio = agora - (limite_dias * 86400)
    params = {
        "granularity": 3600,
        "start": datetime.fromtimestamp(inicio, tz=timezone.utc).isoformat(),
        "end": datetime.fromtimestamp(agora, tz=timezone.utc).isoformat(),
    }
    resp = requests.get(
        url,
        params=params,
        headers={"User-Agent": "Robo3-btc-LiveTest1h/1.0", "Accept": "application/json"},
        timeout=10,
    )
    resp.raise_for_status()
    dados = resp.json()
    mapa = {}
    if isinstance(dados, list):
        for row in dados:
            if isinstance(row, list) and len(row) >= 5:
                ts, low, high, open_p, close_p = row[:5]
                mapa[int(ts)] = {
                    "ts": int(ts),
                    "open": float(open_p),
                    "high": float(high),
                    "low": float(low),
                    "close": float(close_p),
                }
    return [mapa[k] for k in sorted(mapa.keys())]


def buscar_preco_atual() -> float:
    url = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
    resp = requests.get(
        url,
        headers={"User-Agent": "Robo3-btc-LiveTest1h/1.0", "Accept": "application/json"},
        timeout=8,
    )
    resp.raise_for_status()
    return float(resp.json()["price"])


def calcular_ema(valores: list[float], periodo: int) -> float:
    if not valores:
        return 0.0
    k = 2.0 / (periodo + 1)
    ema = valores[0]
    for v in valores[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def avaliar_sinal_candle_fechado(candles_fechados: list[dict]) -> dict | None:
    """
    Avalia o último candle de 1h totalmente fechado nas 4 estratégias aprovadas (>70%).
    Retorna a primeira que disparar na ordem de seletividade/calibração.
    """
    if len(candles_fechados) < 50:
        return None

    c = candles_fechados[-1]
    prev = candles_fechados[-2]
    closes = [x["close"] for x in candles_fechados]

    amplitude = max(c["high"] - c["low"], 1e-9)
    forca_fechamento = (c["close"] - c["low"]) / amplitude
    vela_verde = c["close"] > c["open"]
    vela_ant_verde = prev["close"] > prev["open"]

    ema10_atual = calcular_ema(closes[-32:], 10)
    ema11_atual = calcular_ema(closes[-34:], 11)
    ema21_atual = calcular_ema(closes[-45:], 21)

    ema10_ant = calcular_ema(closes[-33:-1], 10)
    ema11_ant = calcular_ema(closes[-35:-1], 11)
    ema21_ant = calcular_ema(closes[-46:-1], 21)

    cruzou_11_21 = ema11_ant <= ema21_ant and ema11_atual > ema21_atual
    cruzou_10_21 = ema10_ant <= ema21_ant and ema10_atual > ema21_atual

    # 1) [VAV11_16] - EMA 11x21 + Força + Vela Verde + Vela Anterior Verde (+1.6% / -0.6%)
    if cruzou_11_21 and forca_fechamento >= 0.55 and vela_verde and vela_ant_verde:
        return {
            "codigo": "VAV11_16",
            "nome": "EMA 11x21 + [VAV] (+1.6% / -0.6%)",
            "alvo_pct": 1.60,
            "stop_pct": 0.60,
        }

    # 2) [VAV11] - EMA 11x21 + Força + Vela Verde + Vela Anterior Verde (+1.5% / -0.6%)
    if cruzou_11_21 and forca_fechamento >= 0.55 and vela_verde and vela_ant_verde:
        return {
            "codigo": "VAV11",
            "nome": "EMA 11x21 + [VAV] (+1.5% / -0.6%)",
            "alvo_pct": 1.50,
            "stop_pct": 0.60,
        }

    # 3) [VAV] - EMA 10x21 + Força + Vela Verde + Vela Anterior Verde (+1.5% / -0.7%)
    if cruzou_10_21 and forca_fechamento >= 0.55 and vela_verde and vela_ant_verde:
        return {
            "codigo": "VAV",
            "nome": "EMA 10x21 + [VAV] (+1.5% / -0.7%)",
            "alvo_pct": 1.50,
            "stop_pct": 0.70,
        }

    # 4) [D] - EMA 10x21 + Força + Vela Verde (+1.5% / -0.7%)
    if cruzou_10_21 and forca_fechamento >= 0.55 and vela_verde:
        return {
            "codigo": "D",
            "nome": "EMA 10x21 + Forca + Verde (+1.5% / -0.7%)",
            "alvo_pct": 1.50,
            "stop_pct": 0.70,
        }

    return None


def ciclo_operacional():
    while True:
        try:
            agora_dt = datetime.now(timezone.utc)
            agora_ts = int(agora_dt.timestamp())
            hora_str = agora_dt.strftime("%Y-%m-%d %H:%M:%S UTC")

            preco_atual = buscar_preco_atual()
            candles = buscar_candles_1h(limite_dias=5)

            # Mantém apenas candles de 1h já encerrados
            inicio_hora_atual = (agora_ts // 3600) * 3600
            fechados = [c for c in candles if c["ts"] < inicio_hora_atual]

            with _lock:
                _estado["ultimo_check"] = hora_str
                _estado["preco_atual"] = preco_atual

                pos = _estado["posicao"]

                # 1. Se houver posição aberta, vigia ALVO ou STOP (1 entrada por vez)
                if pos is not None:
                    exposicao = pos["lote"] * ALAVANCAGEM
                    custo_taxa = exposicao * (TAXA_PCT / 100.0)

                    if preco_atual <= pos["preco_stop"]:
                        pnl = -(exposicao * (pos["stop_pct"] / 100.0)) - custo_taxa
                        _estado["banca_usd"] = round(_estado["banca_usd"] + pnl, 2)
                        _estado["erros"] += 1
                        _estado["historico"].append(
                            {
                                "fechado_em": hora_str,
                                "estrategia": pos["codigo"],
                                "resultado": "STOP",
                                "entrada": pos["entrada"],
                                "saida": round(preco_atual, 2),
                                "pnl_usd": round(pnl, 2),
                            }
                        )
                        _estado["ultimo_evento"] = (
                            f"[{hora_str}] STOP atingido em [{pos['codigo']}] | ${pnl:+.2f}"
                        )
                        _estado["posicao"] = None

                    elif preco_atual >= pos["preco_alvo"]:
                        pnl = (exposicao * (pos["alvo_pct"] / 100.0)) - custo_taxa
                        _estado["banca_usd"] = round(_estado["banca_usd"] + pnl, 2)
                        _estado["acertos"] += 1
                        _estado["historico"].append(
                            {
                                "fechado_em": hora_str,
                                "estrategia": pos["codigo"],
                                "resultado": "ALVO",
                                "entrada": pos["entrada"],
                                "saida": round(preco_atual, 2),
                                "pnl_usd": round(pnl, 2),
                            }
                        )
                        _estado["ultimo_evento"] = (
                            f"[{hora_str}] ALVO atingido em [{pos['codigo']}] | ${pnl:+.2f}"
                        )
                        _estado["posicao"] = None

                # 2. Se NÃO houver posição aberta, avalia o último candle fechado de 1h
                elif fechados:
                    ultimo_fechado = fechados[-1]
                    if ultimo_fechado["ts"] > _estado["ultimo_candle_avaliado_ts"]:
                        _estado["ultimo_candle_avaliado_ts"] = ultimo_fechado["ts"]
                        hora_candle = datetime.fromtimestamp(
                            ultimo_fechado["ts"], tz=timezone.utc
                        ).strftime("%Y-%m-%d %H:%M UTC")

                        sinal = avaliar_sinal_candle_fechado(fechados)
                        if sinal is not None:
                            lote_efetivo = min(LOTE_USD, max(0.0, _estado["banca_usd"]))
                            if lote_efetivo > 1.0:
                                entrada = preco_atual
                                preco_alvo = round(
                                    entrada * (1.0 + sinal["alvo_pct"] / 100.0), 2
                                )
                                preco_stop = round(
                                    entrada * (1.0 - sinal["stop_pct"] / 100.0), 2
                                )
                                _estado["posicao"] = {
                                    "codigo": sinal["codigo"],
                                    "nome": sinal["nome"],
                                    "aberta_em": hora_str,
                                    "candle_ref": hora_candle,
                                    "entrada": round(entrada, 2),
                                    "preco_alvo": preco_alvo,
                                    "preco_stop": preco_stop,
                                    "alvo_pct": sinal["alvo_pct"],
                                    "stop_pct": sinal["stop_pct"],
                                    "lote": round(lote_efetivo, 2),
                                }
                                _estado["ultimo_evento"] = (
                                    f"[{hora_str}] ENTRADA TESTE [{sinal['codigo']}] a ${entrada:.2f} | Alvo ${preco_alvo:.2f} | Stop ${preco_stop:.2f}"
                                )
                        else:
                            _estado["ultimo_evento"] = (
                                f"[{hora_str}] Vela 1h ({hora_candle}) fechou sem sinal nas 4 aprovadas. Aguardando proxima hora."
                            )

        except Exception as exc:
            with _lock:
                _estado["ultimo_evento"] = f"Aviso ciclo: {type(exc).__name__}: {exc}"

        time.sleep(INTERVALO_CHECK_SEG)


@app.on_event("startup")
def iniciar_worker():
    global _worker_iniciado
    if not _worker_iniciado:
        t = threading.Thread(target=ciclo_operacional, daemon=True)
        t.start()
        _worker_iniciado = True


def montar_painel_texto() -> str:
    with _lock:
        banca = _estado["banca_usd"]
        liquido = round(banca - BANCA_INICIAL, 2)
        total = _estado["acertos"] + _estado["erros"]
        taxa = round((_estado["acertos"] / total) * 100.0, 1) if total > 0 else 0.0
        pos = _estado["posicao"]

        linhas = [
            "ROBO3-BTC | MODO TESTE AO VIVO (1H) - SOMENTE APROVADAS (>70%)",
            "Estrategias Ativas: [VAV11_16] -> [VAV11] -> [VAV] -> [D] (1 entrada por vez)",
            "=" * 80,
            f"Iniciado em:   {_estado['iniciado_em']}",
            f"Ultimo Check:  {_estado['ultimo_check']}",
            f"Preco BTC-USD: ${_estado['preco_atual']:.2f}",
            f"Banca Teste:   ${BANCA_INICIAL:.2f} -> ${banca:.2f} | Liquido: ${liquido:+.2f}",
            f"Placar:        {total} trades ({_estado['acertos']} ALVO / {_estado['erros']} STOP) | Acerto: {taxa}%",
            f"Status Atual:  {_estado['ultimo_evento']}",
            "=" * 80,
        ]

        if pos is not None:
            exposicao = pos["lote"] * ALAVANCAGEM
            ganho_est = (exposicao * (pos["alvo_pct"] / 100.0)) - (exposicao * (TAXA_PCT / 100.0))
            perda_est = -(exposicao * (pos["stop_pct"] / 100.0)) - (exposicao * (TAXA_PCT / 100.0))
            linhas.extend(
                [
                    "POSICAO ABERTA NO MODO TESTE:",
                    f"  Estrategia: [{pos['codigo']}] {pos['nome']}",
                    f"  Aberta em:  {pos['aberta_em']} (Vela ref: {pos['candle_ref']})",
                    f"  Lote/Alav:  ${pos['lote']:.2f} x {ALAVANCAGEM:.0f}x (Exposicao ${exposicao:.2f})",
                    f"  Entrada:    ${pos['entrada']:.2f}",
                    f"  ALVO (+{pos['alvo_pct']}%): ${pos['preco_alvo']:.2f} (Est. ${ganho_est:+.2f})",
                    f"  STOP (-{pos['stop_pct']}%): ${pos['preco_stop']:.2f} (Est. ${perda_est:+.2f})",
                    "=" * 80,
                ]
            )
        else:
            linhas.extend(
                [
                    "POSICAO ATUAL: LIVRE (Aguardando fechamento da vela de 1h para avaliar sinal)",
                    "=" * 80,
                ]
            )

        linhas.append("ULTIMAS OPERACOES DO MODO TESTE:")
        if not _estado["historico"]:
            linhas.append("  Nenhuma operacao encerrada ainda neste ciclo ao vivo.")
        else:
            for h in _estado["historico"][-10:]:
                linhas.append(
                    f"  {h['fechado_em']} | [{h['estrategia']}] | {h['resultado']:4s} | Ent ${h['entrada']:.2f} -> Sai ${h['saida']:.2f} | ${h['pnl_usd']:+.2f}"
                )

        return "\n".join(linhas)


@app.get("/", response_class=HTMLResponse)
def home():
    texto = montar_painel_texto()
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta http-equiv="refresh" content="20">
  <title>Robo3-btc Modo Teste 1h</title>
</head>
<body style="background:#0b1120;color:#e2e8f0;font-family:monospace;padding:24px;">
  <pre style="white-space:pre-wrap;line-height:1.5;">{texto}</pre>
</body>
</html>"""


@app.get("/texto", response_class=PlainTextResponse)
def texto_puro():
    return montar_painel_texto()
