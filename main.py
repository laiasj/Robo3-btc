import time
from datetime import datetime, timezone
import requests


def buscar_candles_30d(granularity: int = 3600, dias: int = 30) -> list[dict]:
    """
    Busca os últimos N dias de candles reais de BTC-USD na Coinbase Exchange.
    granularity: 900 (15m), 3600 (1h), etc.
    """
    url = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
    agora = int(time.time())
    inicio_total = agora - (dias * 86400)
    passo_segundos = 300 * granularity

    candles_mapa = {}
    cursor = inicio_total

    while cursor < agora:
        fim_bloco = min(cursor + passo_segundos, agora)
        params = {
            "granularity": granularity,
            "start": datetime.fromtimestamp(cursor, tz=timezone.utc).isoformat(),
            "end": datetime.fromtimestamp(fim_bloco, tz=timezone.utc).isoformat(),
        }
        resp = requests.get(
            url,
            params=params,
            headers={"User-Agent": "Robo3-btc-Backtest/1.0"},
            timeout=15,
        )
        resp.raise_for_status()
        for row in resp.json():
            # Coinbase retorna: [time, low, high, open, close, volume]
            ts, low, high, open_p, close_p, vol = row
            candles_mapa[int(ts)] = {
                "ts": int(ts),
                "open": float(open_p),
                "high": float(high_p),
                "low": float(low_p),
                "close": float(close_p),
                "volume": float(vol),
            }
        cursor = fim_bloco
        time.sleep(0.15)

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

        # 1. Gerencia posição aberta (máximo 1 posição por vez)
        if posicao is not None:
            preco_alvo = posicao["entrada"] * (1.0 + alvo_pct / 100.0)
            preco_stop = posicao["entrada"] * (1.0 - stop_pct / 100.0)
            exposicao = posicao["lote"] * alavancagem
            custo_taxa = exposicao * (taxa_pct / 100.0)

            # Stop avaliado primeiro no mínimo do candle (cenário conservador)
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

        # 2. Entrada única a favor da tendência + rompimento da máxima recente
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
        "ultimos_trades": trades[-15:],
    }


def imprimir_relatorio(titulo: str, res: dict):
    print("\n" + "=" * 60)
    print(titulo)
    print("=" * 60)
    print(f"Candles analisados : {res['candles_analisados']}")
    print(f"Total de trades    : {res['total_trades']} ({res['acertos']} ALVO / {res['erros']} STOP)")
    print(f"Taxa de acerto     : {res['taxa_acerto_pct']}%")
    print(f"Banca inicial      : ${res['banca_inicial_usd']:+.2f}")
    print(f"Banca final        : ${res['banca_final_usd']:+.2f}")
    print(f"Lucro líquido      : ${res['lucro_liquido_usd']:+.2f}")
    print(f"Drawdown máximo    : -${res['max_drawdown_usd']:.2f}")
    print("-" * 60)
    print("Últimos trades:")
    for t in res["ultimos_trades"]:
        print(
            f"  {t['hora']} | {t['saida']:4s} | Ent: ${t['entrada']:.2f} -> "
            f"Sai: ${t['saida_preco']:.2f} | PnL: ${t['pnl_usd']:+.2f}"
        )


if __name__ == "__main__":
    print("Buscando 30 dias reais de BTC-USD (candles de 1h) na Coinbase...")
    candles_1h = buscar_candles_30d(granularity=3600, dias=30)

    cenarios = [
        ("Cenário A — Spot ($20 lote, 1x, Alvo +1.20% / Stop -0.60%)", 20.00, 1.0, 1.20, 0.60),
        ("Cenário B — Alavancado ($20 lote, 3x, Alvo +1.20% / Stop -0.60%)", 20.00, 3.0, 1.20, 0.60),
        ("Cenário C — Alvo mais curto ($20 lote, 3x, Alvo +0.80% / Stop -0.50%)", 20.00, 3.0, 0.80, 0.50),
    ]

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
        imprimir_relatorio(titulo, res)
