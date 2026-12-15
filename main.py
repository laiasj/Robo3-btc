import time
from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, PlainTextResponse
import requests


app = FastAPI(title="Robo3-btc Backtest")

CACHE_SEGUNDOS = 300
_cache_relatorio = {"texto": "", "expira_em": 0.0}


def buscar_candles_30d(granularity: int = 3600, dias: int = 30) -> list[dict]:
    url = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
    agora = int(time.time())
    inicio_total = agora - (dias * 86400)
    passo_segundos = 300 * granularity

    candles_mapa = {}
    cursor = inicio_total
    requisicoes = 0

    while cursor < agora and requisicoes < 20:
        fim_bloco = min(cursor + passo_segundos, agora)
        params = {
            "granularity": granularity,
            "start": datetime.fromtimestamp(cursor, tz=timezone.utc).isoformat(),
            "end": datetime.fromtimestamp(fim_bloco, tz=timezone.utc).isoformat(),
        }
        resp = requests.get(
            url,
            params=params,
            headers={"User-Agent": "Robo3-btc-Backtest/1.0", "Accept": "application/json"},
            timeout=10,
        )
        resp.raise_for_status()
        dados = resp.json()
        if isinstance(dados, list):
            for row in dados:
                if isinstance(row, list) and len(row) >= 5:
                    ts, low, high, open_p, close_p = row[:5]
                    candles_mapa[int(ts)] = {
                        "ts": int(ts),
                        "open": float(open_p),
                        "high": float(high_p),
                        "low": float(low_p),
                        "close": float(close_p),
                    }
        cursor = fim_bloco
        requisicoes += 1
        time.sleep(0.1)

    return [candles_mapa[k] for k in sorted(candles_mapa.keys())]


def simular_estrategia(
    candles: list[dict],
    banca_inicial: float = 50.00,
    lote_usd: float = 20.00,
    alavancagem: float = 1.0,
    janela_media: int = 20,
    alvo_pct: float = 1.20,
    stop_pct: float = 0.60,
    taxa_pct: float = 0.10,
) -> dict:
    banca = banca_inicial
    posicao = None
    acertos = 0
    erros = 0
    trades = []
    pico_banca = banca_inicial
    max_drawdown_usd = 0.0

    for i in range(janela_media, len(candles)):
        c = candles[i]
        janela = candles[i - janela_media : i]
        media = sum(x["close"] for x in janela) / janela_media
        max_recente = max(x["high"] for x in janela)

        if posicao is not None:
            preco_alvo = posicao["entrada"] * (1.0 + alvo_pct / 100.0)
            preco_stop = posicao["entrada"] * (1.0 - stop_pct / 100.0)
            exposicao = posicao["lote"] * alavancagem
            custo_taxa = exposicao * (taxa_pct / 100.0)

            if c["low"] <= preco_stop:
                pnl = -(exposicao * (stop_pct / 100.0)) - custo_taxa
                banca += pnl
                erros += 1
                trades.append(
                    {
                        "hora": datetime.fromtimestamp(c["ts"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        "saida": "STOP",
                        "entrada": round(posicao["entrada"], 2),
                        "saida_preco": round(preco_stop, 2),
                        "pnl_usd": round(pnl, 2),
                    }
                )
                posicao = None
            elif c["high"] >= preco_alvo:
                pnl = (exposicao * (alvo_pct / 100.0)) - custo_taxa
                banca += pnl
                acertos += 1
                trades.append(
                    {
                        "hora": datetime.fromtimestamp(c["ts"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        "saida": "ALVO",
                        "entrada": round(posicao["entrada"], 2),
                        "saida_preco": round(preco_alvo, 2),
                        "pnl_usd": round(pnl, 2),
                    }
                )
                posicao = None

            if banca > pico_banca:
                pico_banca = banca
            dd = pico_banca - banca
            if dd > max_drawdown_usd:
                max_drawdown_usd = dd
            continue

        if c["close"] > media and c["close"] > max_recente:
            lote_efetivo = min(lote_usd, max(0.0, banca))
            if lote_efetivo <= 1.0:
                break
            posicao = {
                "entrada": c["close"],
                "lote": lote_efetivo,
            }

    total_trades = acertos + erros
    taxa_acerto = round((acertos / total_trades) * 100.0, 1) if total_trades > 0 else 0.0

    return {
        "candles_analisados": len(candles),
        "total_trades": total_trades,
        "acertos": acertos,
        "erros": erros,
        "taxa_acerto_pct": taxa_acerto,
        "banca_inicial_usd": round(banca_inicial, 2),
        "banca_final_usd": round(banca, 2),
        "lucro_liquido_usd": round(banca - banca_inicial, 2),
        "max_drawdown_usd": round(max_drawdown_usd, 2),
        "ultimos_trades": trades[-10:],
    }


def gerar_relatorio_texto() -> str:
    agora_ts = time.time()
    if _cache_relatorio["texto"] and agora_ts < _cache_relatorio["expira_em"]:
        return _cache_relatorio["texto"]

    try:
        candles_1h = buscar_candles_30d(granularity=3600, dias=30)
        if len(candles_1h) < 25:
            return f"Poucos candles retornados pela Coinbase ({len(candles_1h)}). Tente atualizar em instantes."

        cenarios = [
            ("Cenario A - Spot ($20 lote, 1x, Alvo +1.20% / Stop -0.60%)", 20.00, 1.0, 1.20, 0.60),
            ("Cenario B - Alavancado ($20 lote, 3x, Alvo +1.20% / Stop -0.60%)", 20.00, 3.0, 1.20, 0.60),
            ("Cenario C - Alvo curto ($20 lote, 3x, Alvo +0.80% / Stop -0.50%)", 20.00, 3.0, 0.80, 0.50),
        ]
        linhas = [f"Backtest BTC-USD (Coinbase 1h) - {len(candles_1h)} candles\n"]
        for titulo, lote, lev, alvo, stop in cenarios:
            res = simular_estrategia(
                candles=candles_1h,
                banca_inicial=50.00,
                lote_usd=lote,
                alavancagem=lev,
                janela_media=20,
                alvo_pct=alvo,
                stop_pct=stop,
                taxa_pct=0.10,
            )
            linhas.append("=" * 60)
            linhas.append(titulo)
            linhas.append("=" * 60)
            linhas.append(f"Trades: {res['total_trades']} ({res['acertos']} ALVO / {res['erros']} STOP)")
            linhas.append(f"Taxa de acerto: {res['taxa_acerto_pct']}%")
            linhas.append(f"Banca inicial: ${res['banca_inicial_usd']:+.2f} -> Final: ${res['banca_final_usd']:+.2f}")
            linhas.append(f"Lucro liquido: ${res['lucro_liquido_usd']:+.2f} | Drawdown max: -${res['max_drawdown_usd']:.2f}")
            for t in res["ultimos_trades"][-5:]:
                linhas.append(
                    f"  {t['hora']} | {t['saida']:4s} | Ent ${t['entrada']:.2f} -> Sai ${t['saida_preco']:.2f} | ${t['pnl_usd']:+.2f}"
                )
            linhas.append("")

        texto = "\n".join(linhas)
        _cache_relatorio["texto"] = texto
        _cache_relatorio["expira_em"] = agora_ts + CACHE_SEGUNDOS
        return texto
    except Exception as exc:
        return f"Erro ao buscar/simular dados da Coinbase: {type(exc).__name__}: {exc}"


@app.get("/", response_class=HTMLResponse)
def home():
    texto = gerar_relatorio_texto()
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head><meta charset="UTF-8"><title>Backtest Robo3-btc</title></head>
<body style="background:#0b1120;color:#e2e8f0;font-family:monospace;padding:24px;">
  <pre style="white-space:pre-wrap;line-height:1.5;">{texto}</pre>
</body>
</html>"""


@app.get("/texto", response_class=PlainTextResponse)
def texto_puro():
    return gerar_relatorio_texto()
