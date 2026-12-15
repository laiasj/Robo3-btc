import timeimport time
from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, PlainTextResponse
import requests


app = FastAPI(title="Robo3-btc Laboratorio M, F e V")

CACHE_SEGUNDOS = 120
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
            headers={"User-Agent": "Robo3-btc-LabMFV/1.0", "Accept": "application/json"},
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
                        "high": float(high),
                        "low": float(low),
                        "close": float(close_p),
                    }
        cursor = fim_bloco
        requisicoes += 1
        time.sleep(0.1)

    return [candles_mapa[k] for k in sorted(candles_mapa.keys())]


def calcular_ema(valores: list[float], periodo: int) -> float:
    if not valores:
        return 0.0
    k = 2.0 / (periodo + 1)
    ema = valores[0]
    for v in valores[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def simular(
    candles: list[dict],
    estrategia: str,
    banca_inicial: float = 50.00,
    lote_usd: float = 20.00,
    alavancagem: float = 3.0,
    alvo_pct: float = 1.50,
    stop_pct: float = 0.70,
    taxa_pct: float = 0.10,
) -> dict:
    banca = banca_inicial
    posicao = None
    acertos = 0
    erros = 0
    trades = []
    pico_banca = banca_inicial
    max_drawdown_usd = 0.0

    for i in range(55, len(candles)):
        c = candles[i]
        closes = [x["close"] for x in candles[: i + 1]]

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

        entrar = False
        amplitude = max(c["high"] - c["low"], 1e-9)
        forca_fechamento = (c["close"] - c["low"]) / amplitude

        if estrategia == "ema_9_21":
            ema9_atual = calcular_ema(closes[-30:], 9)
            ema21_atual = calcular_ema(closes[-45:], 21)
            ema9_ant = calcular_ema(closes[-31:-1], 9)
            ema21_ant = calcular_ema(closes[-46:-1], 21)
            if ema9_ant <= ema21_ant and ema9_atual > ema21_atual:
                entrar = True

        elif estrategia == "ema_8_21_forca":
            ema8_atual = calcular_ema(closes[-28:], 8)
            ema21_atual = calcular_ema(closes[-45:], 21)
            ema8_ant = calcular_ema(closes[-29:-1], 8)
            ema21_ant = calcular_ema(closes[-46:-1], 21)
            if ema8_ant <= ema21_ant and ema8_atual > ema21_atual and forca_fechamento >= 0.55:
                entrar = True

        elif estrategia == "ema_8_21_forca_verde":
            ema8_atual = calcular_ema(closes[-28:], 8)
            ema21_atual = calcular_ema(closes[-45:], 21)
            ema8_ant = calcular_ema(closes[-29:-1], 8)
            ema21_ant = calcular_ema(closes[-46:-1], 21)
            if (
                ema8_ant <= ema21_ant
                and ema8_atual > ema21_atual
                and forca_fechamento >= 0.55
                and c["close"] > c["open"]
            ):
                entrar = True

        elif estrategia == "ema_8_21_forca_verde_tend":
            ema8_atual = calcular_ema(closes[-28:], 8)
            ema21_atual = calcular_ema(closes[-45:], 21)
            ema8_ant = calcular_ema(closes[-29:-1], 8)
            ema21_ant = calcular_ema(closes[-46:-1], 21)
            ema21_3h = calcular_ema(closes[-48:-3], 21)
            if (
                ema8_ant <= ema21_ant
                and ema8_atual > ema21_atual
                and forca_fechamento >= 0.55
                and c["close"] > c["open"]
                and ema21_atual >= ema21_3h
            ):
                entrar = True

        elif estrategia == "ema_6_18_forca_verde":
            ema6_atual = calcular_ema(closes[-22:], 6)
            ema18_atual = calcular_ema(closes[-40:], 18)
            ema6_ant = calcular_ema(closes[-23:-1], 6)
            ema18_ant = calcular_ema(closes[-41:-1], 18)
            if (
                ema6_ant <= ema18_ant
                and ema6_atual > ema18_atual
                and forca_fechamento >= 0.55
                and c["close"] > c["open"]
            ):
                entrar = True

        if entrar:
            lote_efetivo = min(lote_usd, max(0.0, banca))
            if lote_efetivo <= 1.0:
                break
            posicao = {"entrada": c["close"], "lote": lote_efetivo}

    total_trades = acertos + erros
    taxa_acerto = round((acertos / total_trades) * 100.0, 1) if total_trades > 0 else 0.0
    lucro_liquido = round(banca - banca_inicial, 2)
    aprovada = taxa_acerto > 50.0 and lucro_liquido > 0

    return {
        "aprovada": aprovada,
        "total_trades": total_trades,
        "acertos": acertos,
        "erros": erros,
        "taxa_acerto_pct": taxa_acerto,
        "banca_inicial_usd": round(banca_inicial, 2),
        "banca_final_usd": round(banca, 2),
        "lucro_liquido_usd": lucro_liquido,
        "max_drawdown_usd": round(max_drawdown_usd, 2),
        "ultimos_trades": trades[-3:],
    }


def gerar_relatorio_texto() -> str:
    agora_ts = time.time()
    if _cache_relatorio["texto"] and agora_ts < _cache_relatorio["expira_em"]:
        return _cache_relatorio["texto"]

    try:
        candles_1h = buscar_candles_30d(granularity=3600, dias=30)
        if len(candles_1h) < 60:
            return f"Poucos candles retornados ({len(candles_1h)}). Atualize em instantes."

        testes = [
            ("APROVADO [M] - Cruzamento EMA 9 x 21 | Alvo +1.5% / Stop -0.7%", "ema_9_21", 1.50, 0.70, "APROVADO [M]"),
            ("APROVADO [F] - EMA 8 x 21 + Forca | Alvo +1.5% / Stop -0.7%", "ema_8_21_forca", 1.50, 0.70, "APROVADO [F]"),
            ("APROVADO [V] - EMA 8 x 21 + Forca + Candle Verde | Alvo +1.5% / Stop -0.7%", "ema_8_21_forca_verde", 1.50, 0.70, "APROVADO [V]"),
            ("TESTE 1 - [V] com Alvo +1.8% / Stop -0.7%", "ema_8_21_forca_verde", 1.80, 0.70, None),
            ("TESTE 2 - [V] + EMA 21 >= 3h atras | Alvo +1.5% / Stop -0.7%", "ema_8_21_forca_verde_tend", 1.50, 0.70, None),
            ("TESTE 3 - EMA 6 x 18 + Forca + Candle Verde | Alvo +1.5% / Stop -0.7%", "ema_6_18_forca_verde", 1.50, 0.70, None),
        ]

        linhas = [
            "APROVADOS: [M] EMA 9x21 | [F] EMA 8x21+Forca | [V] EMA 8x21+Forca+Verde",
            "LABORATORIO 30 DIAS BTC-USD (1h) - Meta: Acerto > 50% e Lucro > $0\n",
        ]
        for titulo, cod, alvo, stop, rotulo_fixo in testes:
            res = simular(
                candles=candles_1h,
                estrategia=cod,
                banca_inicial=50.00,
                lote_usd=20.00,
                alavancagem=3.0,
                alvo_pct=alvo,
                stop_pct=stop,
                taxa_pct=0.10,
            )
            status = rotulo_fixo if rotulo_fixo else ("APROVADA (>50%)" if res["aprovada"] else "EM TESTE")
            linhas.append("=" * 76)
            linhas.append(f"{titulo} -> [{status}]")
            linhas.append("=" * 76)
            linhas.append(
                f"Trades: {res['total_trades']} ({res['acertos']} ALVO / {res['erros']} STOP) | Acerto: {res['taxa_acerto_pct']}%"
            )
            linhas.append(
                f"Saldo: ${res['banca_inicial_usd']:.2f} -> ${res['banca_final_usd']:.2f} | Liquido: ${res['lucro_liquido_usd']:+.2f} | Drawdown: -${res['max_drawdown_usd']:.2f}"
            )
            for t in res["ultimos_trades"]:
                linhas.append(
                    f"  {t['hora']} | {t['saida']:4s} | Ent ${t['entrada']:.2f} -> Sai ${t['saida_preco']:.2f} | ${t['pnl_usd']:+.2f}"
                )
            linhas.append("")

        texto = "\n".join(linhas)
        _cache_relatorio["texto"] = texto
        _cache_relatorio["expira_em"] = agora_ts + CACHE_SEGUNDOS
        return texto
    except Exception as exc:
        return f"Erro: {type(exc).__name__}: {exc}"


@app.get("/", response_class=HTMLResponse)
def home():
    texto = gerar_relatorio_texto()
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head><meta charset="UTF-8"><title>Laboratorio M, F e V - Robo3-btc</title></head>
<body style="background:#0b1120;color:#e2e8f0;font-family:monospace;padding:24px;">
  <pre style="white-space:pre-wrap;line-height:1.5;">{texto}</pre>
</body>
</html>"""


@app.get("/texto", response_class=PlainTextResponse)
def texto_puro():
    return gerar_relatorio_texto()
from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, PlainTextResponse
import requests


app = FastAPI(title="Robo3-btc Laboratorio M e F")

CACHE_SEGUNDOS = 120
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
            headers={"User-Agent": "Robo3-btc-LabMF/1.0", "Accept": "application/json"},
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
                        "high": float(high),
                        "low": float(low),
                        "close": float(close_p),
                    }
        cursor = fim_bloco
        requisicoes += 1
        time.sleep(0.1)

    return [candles_mapa[k] for k in sorted(candles_mapa.keys())]


def calcular_ema(valores: list[float], periodo: int) -> float:
    if not valores:
        return 0.0
    k = 2.0 / (periodo + 1)
    ema = valores[0]
    for v in valores[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def simular(
    candles: list[dict],
    estrategia: str,
    banca_inicial: float = 50.00,
    lote_usd: float = 20.00,
    alavancagem: float = 3.0,
    alvo_pct: float = 1.50,
    stop_pct: float = 0.70,
    taxa_pct: float = 0.10,
) -> dict:
    banca = banca_inicial
    posicao = None
    acertos = 0
    erros = 0
    trades = []
    pico_banca = banca_inicial
    max_drawdown_usd = 0.0

    for i in range(55, len(candles)):
        c = candles[i]
        closes = [x["close"] for x in candles[: i + 1]]
        highs_4 = [x["high"] for x in candles[i - 4 : i]]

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

        entrar = False
        amplitude = max(c["high"] - c["low"], 1e-9)
        forca_fechamento = (c["close"] - c["low"]) / amplitude

        if estrategia == "ema_9_21":
            ema9_atual = calcular_ema(closes[-30:], 9)
            ema21_atual = calcular_ema(closes[-45:], 21)
            ema9_ant = calcular_ema(closes[-31:-1], 9)
            ema21_ant = calcular_ema(closes[-46:-1], 21)
            if ema9_ant <= ema21_ant and ema9_atual > ema21_atual:
                entrar = True

        elif estrategia == "ema_8_21_forca":
            ema8_atual = calcular_ema(closes[-28:], 8)
            ema21_atual = calcular_ema(closes[-45:], 21)
            ema8_ant = calcular_ema(closes[-29:-1], 8)
            ema21_ant = calcular_ema(closes[-46:-1], 21)
            if ema8_ant <= ema21_ant and ema8_atual > ema21_atual and forca_fechamento >= 0.55:
                entrar = True

        elif estrategia == "ema_8_21_forca_verde":
            ema8_atual = calcular_ema(closes[-28:], 8)
            ema21_atual = calcular_ema(closes[-45:], 21)
            ema8_ant = calcular_ema(closes[-29:-1], 8)
            ema21_ant = calcular_ema(closes[-46:-1], 21)
            if (
                ema8_ant <= ema21_ant
                and ema8_atual > ema21_atual
                and forca_fechamento >= 0.55
                and c["close"] > c["open"]
            ):
                entrar = True

        elif estrategia == "ema_7_14_forca":
            ema7_atual = calcular_ema(closes[-25:], 7)
            ema14_atual = calcular_ema(closes[-35:], 14)
            ema7_ant = calcular_ema(closes[-26:-1], 7)
            ema14_ant = calcular_ema(closes[-36:-1], 14)
            if ema7_ant <= ema14_ant and ema7_atual > ema14_atual and forca_fechamento >= 0.55:
                entrar = True

        elif estrategia == "rompimento_4h_forca":
            max4 = max(highs_4)
            if c["close"] > max4 and forca_fechamento >= 0.60:
                entrar = True

        if entrar:
            lote_efetivo = min(lote_usd, max(0.0, banca))
            if lote_efetivo <= 1.0:
                break
            posicao = {"entrada": c["close"], "lote": lote_efetivo}

    total_trades = acertos + erros
    taxa_acerto = round((acertos / total_trades) * 100.0, 1) if total_trades > 0 else 0.0
    lucro_liquido = round(banca - banca_inicial, 2)
    aprovada = taxa_acerto > 50.0 and lucro_liquido > 0

    return {
        "aprovada": aprovada,
        "total_trades": total_trades,
        "acertos": acertos,
        "erros": erros,
        "taxa_acerto_pct": taxa_acerto,
        "banca_inicial_usd": round(banca_inicial, 2),
        "banca_final_usd": round(banca, 2),
        "lucro_liquido_usd": lucro_liquido,
        "max_drawdown_usd": round(max_drawdown_usd, 2),
        "ultimos_trades": trades[-3:],
    }


def gerar_relatorio_texto() -> str:
    agora_ts = time.time()
    if _cache_relatorio["texto"] and agora_ts < _cache_relatorio["expira_em"]:
        return _cache_relatorio["texto"]

    try:
        candles_1h = buscar_candles_30d(granularity=3600, dias=30)
        if len(candles_1h) < 60:
            return f"Poucos candles retornados ({len(candles_1h)}). Atualize em instantes."

        testes = [
            ("APROVADO [M] - Cruzamento EMA 9 x 21 | Alvo +1.5% / Stop -0.7%", "ema_9_21", 1.50, 0.70, "APROVADO [M]"),
            ("APROVADO [F] - Cruzamento EMA 8 x 21 + Forca | Alvo +1.5% / Stop -0.7%", "ema_8_21_forca", 1.50, 0.70, "APROVADO [F]"),
            ("TESTE 1 - EMA 8 x 21 + Forca + Candle Verde | Alvo +1.5% / Stop -0.7%", "ema_8_21_forca_verde", 1.50, 0.70, None),
            ("TESTE 2 - EMA 7 x 14 + Forca | Alvo +1.5% / Stop -0.7%", "ema_7_14_forca", 1.50, 0.70, None),
            ("TESTE 3 - Rompimento 4h + Forca | Alvo +1.5% / Stop -0.7%", "rompimento_4h_forca", 1.50, 0.70, None),
        ]

        linhas = [
            "APROVADOS: [M] EMA 9x21 | [F] EMA 8x21 + Forca",
            "LABORATORIO 30 DIAS BTC-USD (1h) - Meta: Acerto > 50% e Lucro > $0\n",
        ]
        for titulo, cod, alvo, stop, rotulo_fixo in testes:
            res = simular(
                candles=candles_1h,
                estrategia=cod,
                banca_inicial=50.00,
                lote_usd=20.00,
                alavancagem=3.0,
                alvo_pct=alvo,
                stop_pct=stop,
                taxa_pct=0.10,
            )
            status = rotulo_fixo if rotulo_fixo else ("APROVADA (>50%)" if res["aprovada"] else "EM TESTE")
            linhas.append("=" * 74)
            linhas.append(f"{titulo} -> [{status}]")
            linhas.append("=" * 74)
            linhas.append(
                f"Trades: {res['total_trades']} ({res['acertos']} ALVO / {res['erros']} STOP) | Acerto: {res['taxa_acerto_pct']}%"
            )
            linhas.append(
                f"Saldo: ${res['banca_inicial_usd']:.2f} -> ${res['banca_final_usd']:.2f} | Liquido: ${res['lucro_liquido_usd']:+.2f} | Drawdown: -${res['max_drawdown_usd']:.2f}"
            )
            for t in res["ultimos_trades"]:
                linhas.append(
                    f"  {t['hora']} | {t['saida']:4s} | Ent ${t['entrada']:.2f} -> Sai ${t['saida_preco']:.2f} | ${t['pnl_usd']:+.2f}"
                )
            linhas.append("")

        texto = "\n".join(linhas)
        _cache_relatorio["texto"] = texto
        _cache_relatorio["expira_em"] = agora_ts + CACHE_SEGUNDOS
        return texto
    except Exception as exc:
        return f"Erro: {type(exc).__name__}: {exc}"


@app.get("/", response_class=HTMLResponse)
def home():
    texto = gerar_relatorio_texto()
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head><meta charset="UTF-8"><title>Laboratorio M e F - Robo3-btc</title></head>
<body style="background:#0b1120;color:#e2e8f0;font-family:monospace;padding:24px;">
  <pre style="white-space:pre-wrap;line-height:1.5;">{texto}</pre>
</body>
</html>"""


@app.get("/texto", response_class=PlainTextResponse)
def texto_puro():
    return gerar_relatorio_texto()
