import json
import os
import threading
import time as time_mod
from dataclasses import asdict, dataclass, field
from datetime import datetime, time
from typing import Optional
from zoneinfo import ZoneInfo

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse


ARQUIVO_PLACAR = "placar_diario.json"
COINBASE_SPOT_URL = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
TZ_BR = ZoneInfo("America/Sao_Paulo")
app = FastAPI(title="Robo3-btc")


@dataclass
class ConfigRobo:
    ativo: str = "BTC"
    fonte_preco: str = "COINBASE"
    modo: str = "SIMULACAO"  # "SIMULACAO" ou "REAL"
    banca_inicial_usd: float = 50.00
    entrada_usd: float = 5.00
    alvo_usd: float = 2.00
    stop_usd: float = 1.00
    limite_perda_dia_usd: float = 4.00
    meta_lucro_dia_usd: float = 12.00

    janela_media: int = 20
    gatilho_queda_pct: float = 1.20
    gatilho_alta_pct: float = 1.20
    permitir_compra: bool = True
    permitir_venda: bool = False
    intervalo_loop_seg: int = 10


@dataclass
class PosicaoAberta:
    lado: str
    preco_entrada: float
    tamanho_usd: float
    alvo_usd: float
    stop_usd: float
    aberto_em: str


@dataclass
class EstadoDiario:
    data_ref: str = field(default_factory=lambda: datetime.now(TZ_BR).strftime("%Y-%m-%d"))
    ganho_dia_usd: float = 0.0
    perda_dia_usd: float = 0.0
    acertos_dia: int = 0
    erros_dia: int = 0
    bloqueado_hoje: bool = False
    motivo_bloqueio: str = ""
    posicao: Optional[PosicaoAberta] = None
    historico: list[dict] = field(default_factory=list)

    # Telemetria ao vivo para o painel
    preco_btc: float = 0.0
    media_btc: float = 0.0
    desvio_pct: float = 0.0
    clima_mercado: str = "AGUARDANDO DADOS"
    perspectiva_snipe: str = "Coletando histórico para calcular média..."
    status_decisao: str = "AGUARDANDO"
    motivo_decisao: str = "Iniciando leitura da Coinbase."
    ultima_atualizacao: str = "--:--:--"

    @property
    def saldo_dia_usd(self) -> float:
        return round(self.ganho_dia_usd - self.perda_dia_usd, 2)


class RoboSnipe:
    def __init__(self, cfg: ConfigRobo):
        self.cfg = cfg
        self.precos_historico: list[float] = []
        self.ultimo_preco_valido: Optional[float] = None
        self.estado = self._carregar_estado()

    def _carregar_estado(self) -> EstadoDiario:
        agora = datetime.now(TZ_BR)
        hoje = agora.strftime("%Y-%m-%d")
        if os.path.exists(ARQUIVO_PLACAR):
            try:
                with open(ARQUIVO_PLACAR, "r", encoding="utf-8") as f:
                    data = json.load(f)
                pos_data = data.get("posicao")
                posicao = PosicaoAberta(**pos_data) if pos_data else None
                hist_raw = data.get("historico", [])
                historico = hist_raw if isinstance(hist_raw, list) else []
                estado = EstadoDiario(
                    data_ref=data.get("data_ref", hoje),
                    ganho_dia_usd=float(data.get("ganho_dia_usd", 0.0)),
                    perda_dia_usd=float(data.get("perda_dia_usd", 0.0)),
                    acertos_dia=int(data.get("acertos_dia", 0)),
                    erros_dia=int(data.get("erros_dia", 0)),
                    bloqueado_hoje=bool(data.get("bloqueado_hoje", False)),
                    motivo_bloqueio=str(data.get("motivo_bloqueio", "")),
                    posicao=posicao,
                    historico=historico,
                )
                self._verificar_novo_dia(estado, agora)
                return estado
            except Exception:
                pass
        return EstadoDiario(data_ref=hoje)

    def _salvar_estado(self):
        payload = asdict(self.estado)
        with open(ARQUIVO_PLACAR, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)

    def _verificar_novo_dia(self, estado: EstadoDiario, agora: datetime):
        hoje = agora.strftime("%Y-%m-%d")
        if estado.data_ref != hoje:
            pos_atual = estado.posicao
            self.estado = EstadoDiario(
                data_ref=hoje,
                posicao=pos_atual,
                historico=list(estado.historico),
            )
            self._salvar_estado()

    def dentro_da_janela_ativa(self, agora: datetime) -> bool:
        h = agora.time()
        # Aberto das 06:00 às 23:59:59; fechado da 00:00 às 05:59:59
        if time(0, 0) <= h < time(6, 0):
            return False
        return time(6, 0) <= h <= time(23, 59, 59)

    def banca_atual(self) -> float:
        return round(self.cfg.banca_inicial_usd + self.estado.saldo_dia_usd, 2)

    def checar_travas_diarias(self) -> tuple[bool, str]:
        if self.estado.bloqueado_hoje:
            return False, self.estado.motivo_bloqueio

        if self.estado.perda_dia_usd >= self.cfg.limite_perda_dia_usd:
            self.estado.bloqueado_hoje = True
            self.estado.motivo_bloqueio = (
                f"Limite de perda diária atingido (${self.estado.perda_dia_usd:.2f})"
            )
            self._salvar_estado()
            return False, self.estado.motivo_bloqueio

        if self.estado.saldo_dia_usd >= self.cfg.meta_lucro_dia_usd:
            self.estado.bloqueado_hoje = True
            self.estado.motivo_bloqueio = (
                f"Meta de lucro diária atingida (+${self.estado.saldo_dia_usd:.2f})"
            )
            self._salvar_estado()
            return False, self.estado.motivo_bloqueio

        return True, "OK"

    def obter_preco_coinbase(self) -> float:
        headers = {"CB-VERSION": "2015-04-08", "User-Agent": "Robo3-btc/1.0"}
        resp = requests.get(COINBASE_SPOT_URL, headers=headers, timeout=8)
        resp.raise_for_status()
        payload = resp.json()
        preco = float(payload["data"]["amount"])
        if preco <= 0:
            raise ValueError("Preço inválido retornado pela Coinbase")
        self.ultimo_preco_valido = round(preco, 2)
        return self.ultimo_preco_valido

    def obter_preco_mercado(self) -> Optional[float]:
        try:
            return self.obter_preco_coinbase()
        except Exception as exc:
            print(f"[AVISO COINBASE] {exc}", flush=True)
            return self.ultimo_preco_valido

    def _atualizar_leitura_mercado(self, preco_atual: float):
        self.precos_historico.append(preco_atual)
        if len(self.precos_historico) > self.cfg.janela_media:
            self.precos_historico.pop(0)

        self.estado.preco_btc = preco_atual

        if len(self.precos_historico) < self.cfg.janela_media:
            media_parcial = sum(self.precos_historico) / len(self.precos_historico)
            self.estado.media_btc = round(media_parcial, 2)
            self.estado.desvio_pct = 0.0
            self.estado.clima_mercado = "AQUECENDO LEITURA (COINBASE)"
            self.estado.perspectiva_snipe = (
                f"Amostra {len(self.precos_historico)}/{self.cfg.janela_media} leituras reais da Coinbase"
            )
            return

        media = sum(self.precos_historico) / len(self.precos_historico)
        desvio_pct = ((preco_atual - media) / media) * 100.0 if media > 0 else 0.0

        self.estado.media_btc = round(media, 2)
        self.estado.desvio_pct = round(desvio_pct, 2)

        if desvio_pct <= -0.80:
            self.estado.clima_mercado = "FRACO / PRESSÃO DE QUEDA"
        elif desvio_pct >= 0.80:
            self.estado.clima_mercado = "FORTE / ESTICADO NA ALTA"
        else:
            self.estado.clima_mercado = "LATERAL / CONTIDO"

        alvo_queda = -abs(self.cfg.gatilho_queda_pct)
        if self.cfg.permitir_compra:
            if desvio_pct <= alvo_queda:
                self.estado.perspectiva_snipe = (
                    f"Gatilho BUY atingido ({desvio_pct:+.2f}% <= {alvo_queda:.2f}%)"
                )
            else:
                falta = abs(alvo_queda - desvio_pct)
                self.estado.perspectiva_snipe = (
                    f"Espera queda até {alvo_queda:.2f}% vs média (atual {desvio_pct:+.2f}%, faltam {falta:.2f}%)"
                )
        else:
            self.estado.perspectiva_snipe = "Compras desativadas na configuração"

    def avaliar_sinal_snipe(self) -> Optional[str]:
        if len(self.precos_historico) < self.cfg.janela_media:
            return None

        desvio_pct = self.estado.desvio_pct
        if self.cfg.permitir_compra and desvio_pct <= -abs(self.cfg.gatilho_queda_pct):
            return "BUY"
        if self.cfg.permitir_venda and desvio_pct >= abs(self.cfg.gatilho_alta_pct):
            return "SELL"
        return None

    def abrir_posicao(self, lado: str, preco: float, agora: datetime):
        if self.estado.posicao is not None:
            return

        tamanho = min(self.cfg.entrada_usd, max(0.0, self.banca_atual()))
        if tamanho <= 0:
            self.estado.bloqueado_hoje = True
            self.estado.motivo_bloqueio = "Sem banca disponível"
            self._salvar_estado()
            return

        self.estado.posicao = PosicaoAberta(
            lado=lado,
            preco_entrada=preco,
            tamanho_usd=tamanho,
            alvo_usd=self.cfg.alvo_usd,
            stop_usd=self.cfg.stop_usd,
            aberto_em=agora.strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.estado.status_decisao = f"SNIPE {lado}"
        self.estado.motivo_decisao = (
            f"Desvio de {self.estado.desvio_pct:+.2f}% na Coinbase disparou entrada única de ${tamanho:.2f}."
        )
        self._salvar_estado()
        print(
            f"[{agora.strftime('%H:%M:%S')}] SNIPE ABERTO ({lado}) BTC/USD (Coinbase) @ ${preco:.2f} | "
            f"Lote: ${tamanho:.2f} | Alvo: +${self.cfg.alvo_usd:.2f} | Stop: -${self.cfg.stop_usd:.2f}",
            flush=True,
        )

    def gerenciar_posicao_aberta(self, preco_atual: float, agora: datetime):
        pos = self.estado.posicao
        if pos is None or pos.preco_entrada <= 0 or pos.tamanho_usd <= 0:
            return

        if pos.lado == "BUY":
            variacao_pct = (preco_atual - pos.preco_entrada) / pos.preco_entrada
        else:
            variacao_pct = (pos.preco_entrada - preco_atual) / pos.preco_entrada

        pnl_atual_usd = pos.tamanho_usd * variacao_pct
        self.estado.status_decisao = "EM OPERAÇÃO"
        self.estado.motivo_decisao = (
            f"1 posição {pos.lado} aberta desde ${pos.preco_entrada:.2f} | "
            f"PnL flutuante: ${pnl_atual_usd:+.2f} (Alvo +${pos.alvo_usd:.2f} / Stop -${pos.stop_usd:.2f})"
        )

        if pnl_atual_usd >= pos.alvo_usd:
            self._fechar_posicao(round(pos.alvo_usd, 2), pos.preco_entrada, preco_atual, agora, "ALVO")
        elif pnl_atual_usd <= -pos.stop_usd:
            self._fechar_posicao(round(-pos.stop_usd, 2), pos.preco_entrada, preco_atual, agora, "STOP")

    def _fechar_posicao(
        self,
        pnl_realizado_usd: float,
        preco_entrada: float,
        preco_saida: float,
        agora: datetime,
        motivo: str,
    ):
        self.estado.posicao = None

        if pnl_realizado_usd >= 0:
            self.estado.ganho_dia_usd = round(self.estado.ganho_dia_usd + pnl_realizado_usd, 2)
            self.estado.acertos_dia += 1
        else:
            self.estado.perda_dia_usd = round(self.estado.perda_dia_usd + abs(pnl_realizado_usd), 2)
            self.estado.erros_dia += 1

        self.estado.historico.append(
            {
                "hora": agora.strftime("%H:%M:%S"),
                "motivo": motivo,
                "entrada": round(preco_entrada, 2),
                "saida": round(preco_saida, 2),
                "pnl": round(pnl_realizado_usd, 2),
            }
        )
        self.estado.status_decisao = f"FECHOU ({motivo})"
        self.estado.motivo_decisao = (
            f"Encerrado em ${preco_saida:.2f} com ${pnl_realizado_usd:+.2f}; posição liberada."
        )

        self._salvar_estado()
        print(
            f"[{agora.strftime('%H:%M:%S')}] FECHADO ({motivo}) @ ${preco_saida:.2f} | "
            f"PnL: ${pnl_realizado_usd:+.2f} | {self.resumo_placar()}",
            flush=True,
        )
        self.checar_travas_diarias()

    def resumo_placar(self) -> str:
        return (
            f"BTC (Coinbase): ${self.estado.preco_btc:.2f} | "
            f"Banca: ${self.banca_atual():.2f} | "
            f"Saldo Dia: ${self.estado.saldo_dia_usd:+.2f} | "
            f"A/E: {self.estado.acertos_dia}/{self.estado.erros_dia} | "
            f"Status: {'TRAVADO (' + self.estado.motivo_bloqueio + ')' if self.estado.bloqueado_hoje else 'ATIVO'}"
        )

    def passo(self, agora_override: Optional[datetime] = None):
        agora = agora_override or datetime.now(TZ_BR)
        self._verificar_novo_dia(self.estado, agora)
        self.estado.ultima_atualizacao = agora.strftime("%H:%M:%S")

        preco = self.obter_preco_mercado()
        if preco is None:
            self.estado.status_decisao = "SEM PREÇO"
            self.estado.motivo_decisao = "Falha ao consultar a Coinbase e sem cotação anterior salva."
            self._salvar_estado()
            return

        self._atualizar_leitura_mercado(preco)

        if self.estado.posicao is not None:
            self.gerenciar_posicao_aberta(preco, agora)
            self._salvar_estado()
            return

        if not self.dentro_da_janela_ativa(agora):
            self.estado.status_decisao = "JANELA FECHADA"
            self.estado.motivo_decisao = (
                "Fora das 06:00–23:59:59 (fechado entre 00:00 e 05:59:59); não abre nova entrada."
            )
            self._salvar_estado()
            return

        liberado, motivo_trava = self.checar_travas_diarias()
        if not liberado:
            self.estado.status_decisao = "TRAVADO"
            self.estado.motivo_decisao = motivo_trava
            self._salvar_estado()
            return

        sinal = self.avaliar_sinal_snipe()
        if sinal:
            self.abrir_posicao(sinal, preco, agora)
        else:
            self.estado.status_decisao = "ESPERANDO SNIPE"
            self.estado.motivo_decisao = (
                f"Não entrou: BTC em ${preco:.2f} (Coinbase) vs média ${self.estado.media_btc:.2f} "
                f"({self.estado.desvio_pct:+.2f}%). {self.estado.perspectiva_snipe}."
            )
            self._salvar_estado()


robo = RoboSnipe(ConfigRobo())


def _loop_robo():
    while True:
        try:
            robo.passo()
        except Exception as exc:
            print(f"[ERRO LOOP] {exc}", flush=True)
        time_mod.sleep(robo.cfg.intervalo_loop_seg)


@app.on_event("startup")
def ao_iniciar():
    t = threading.Thread(target=_loop_robo, daemon=True)
    t.start()


@app.get("/", response_class=HTMLResponse)
def painel_robo():
    pos = robo.estado.posicao
    pos_html = (
        f"<span style='color:#38bdf8;font-weight:700;'>{pos.lado}</span> @ ${pos.preco_entrada:.2f}"
        if pos
        else "<span style='color:#94a3b8;'>Livre (1 max)</span>"
    )

    if robo.estado.bloqueado_hoje:
        badge_bg = "rgba(239,68,68,0.16)"
        badge_border = "#ef4444"
        badge_color = "#fca5a5"
        badge_texto = f"PAUSADO ({robo.estado.motivo_bloqueio or 'TRAVA'})"
    else:
        badge_bg = "rgba(34,197,94,0.16)"
        badge_border = "#22c55e"
        badge_color = "#86efac"
        badge_texto = f"ATIVO ({robo.cfg.modo} • COINBASE)"

    saldo_cor = "#4ade80" if robo.estado.saldo_dia_usd >= 0 else "#f87171"

    clima = robo.estado.clima_mercado
    if "FRACO" in clima:
        clima_cor = "#f87171"
    elif "FORTE" in clima:
        clima_cor = "#4ade80"
    else:
        clima_cor = "#fbbf24"

    linhas_html = ""
    for item in reversed(robo.estado.historico[-20:]):
        pnl = float(item.get("pnl", 0.0))
        cor_pnl = "#4ade80" if pnl >= 0 else "#f87171"
        motivo = item.get("motivo", "FECHADO")
        linhas_html += f"""
        <tr>
          <td>{item.get("hora", "--:--:--")}</td>
          <td><span class="tag" style="color:{cor_pnl};border-color:{cor_pnl};">{motivo}</span></td>
          <td>${float(item.get("entrada", 0.0)):.2f}</td>
          <td>${float(item.get("saida", 0.0)):.2f}</td>
          <td style="color:{cor_pnl};font-weight:700;">${pnl:+.2f}</td>
        </tr>
        """

    if not linhas_html:
        linhas_html = """
        <tr>
          <td colspan="5" style="text-align:center;color:#64748b;padding:20px;">
            Nenhuma operação fechada ainda na janela 06:00–00:00.
          </td>
        </tr>
        """

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta http-equiv="refresh" content="10" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Painel Robo3-btc</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: #0b1120;
      color: #e2e8f0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      padding: 24px;
    }}
    .container {{ max-width: 1020px; margin: 0 auto; }}
    .topbar {{
      display: flex; justify-content: space-between; align-items: center;
      margin-bottom: 14px; gap: 12px; flex-wrap: wrap;
    }}
    .title {{ font-size: 20px; font-weight: 700; color: #f8fafc; }}
    .badge {{
      background: {badge_bg}; border: 1px solid {badge_border}; color: {badge_color};
      padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700;
    }}
    .subbar {{
      background: #111827; border: 1px solid #1e293b; border-radius: 10px;
      padding: 14px 16px; margin-bottom: 16px; font-size: 13px; color: #cbd5e1;
      line-height: 1.6;
    }}
    .subbar strong {{ color: #f8fafc; }}
    .grid-4 {{
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px; margin-bottom: 16px;
    }}
    @media (max-width: 760px) {{ .grid-4 {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} }}
    .card {{
      background: #111827; border: 1px solid #1e293b; border-radius: 10px; padding: 14px;
    }}
    .card-label {{ font-size: 12px; color: #94a3b8; margin-bottom: 6px; }}
    .card-value {{ font-size: 20px; font-weight: 700; color: #f8fafc; }}
    .card-sub {{ font-size: 12px; color: #94a3b8; margin-top: 4px; }}
    .table-wrap {{
      background: #111827; border: 1px solid #1e293b; border-radius: 10px; overflow-x: auto;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th {{
      text-align: left; padding: 11px 14px; color: #94a3b8; font-weight: 600;
      border-bottom: 1px solid #1e293b; background: #0f172a;
    }}
    td {{ padding: 11px 14px; border-bottom: 1px solid #1e293b; color: #cbd5e1; }}
    tr:last-child td {{ border-bottom: none; }}
    .tag {{
      font-size: 11px; font-weight: 700; padding: 3px 8px;
      border: 1px solid; border-radius: 6px;
    }}
  </style>
</head>
<body>
  <div class="container">
    <div class="topbar">
      <div class="title">Robo3-btc — {robo.cfg.ativo} Snipe &amp; Placar Diário</div>
      <div class="badge">{badge_texto}</div>
    </div>

    <div class="subbar">
      <div><strong>LEITURA ATUAL DO MERCADO ({robo.cfg.ativo} • COINBASE)</strong> — Atualizado às <strong>{robo.estado.ultima_atualizacao}</strong> (BR)</div>
      <div>Clima: <strong style="color:{clima_cor};">{clima}</strong> | Média ({robo.cfg.janela_media}): <strong>${robo.estado.media_btc:.2f}</strong> | Desvio: <strong>{robo.estado.desvio_pct:+.2f}%</strong></div>
      <div><strong>Perspectiva de Entrada (Snipe):</strong> {robo.estado.perspectiva_snipe}</div>
      <div><strong>Decisão do Robô ({robo.estado.status_decisao}):</strong> {robo.estado.motivo_decisao}</div>
      <div style="color:#94a3b8;margin-top:4px;">Janela: <strong>Aberta 06:00–23:59:59</strong> / Fechada 00:00–05:59:59 | Alvo: <strong>+${robo.cfg.alvo_usd:.2f}</strong> | Stop: <strong>-${robo.cfg.stop_usd:.2f}</strong> | Trava Dia: <strong>-${robo.cfg.limite_perda_dia_usd:.2f}</strong> / Meta: <strong>+${robo.cfg.meta_lucro_dia_usd:.2f}</strong></div>
    </div>

    <div class="grid-4">
      <div class="card">
        <div class="card-label">Preço Bitcoin (Coinbase)</div>
        <div class="card-value">${robo.estado.preco_btc:.2f}</div>
        <div class="card-sub">Desvio: {robo.estado.desvio_pct:+.2f}% vs média</div>
      </div>
      <div class="card">
        <div class="card-label">Saldo do Dia ($)</div>
        <div class="card-value" style="color:{saldo_cor};">${robo.estado.saldo_dia_usd:+.2f}</div>
        <div class="card-sub">Banca: ${robo.banca_atual():.2f} ({robo.estado.acertos_dia}A / {robo.estado.erros_dia}E)</div>
      </div>
      <div class="card">
        <div class="card-label">Ganho / Perda Hoje</div>
        <div class="card-value" style="font-size:17px;">
          <span style="color:#4ade80;">+${robo.estado.ganho_dia_usd:.2f}</span> /
          <span style="color:#f87171;">-${robo.estado.perda_dia_usd:.2f}</span>
        </div>
        <div class="card-sub">Lote snipe: ${robo.cfg.entrada_usd:.2f} (1x)</div>
      </div>
      <div class="card">
        <div class="card-label">Posição / Estado</div>
        <div class="card-value" style="font-size:16px;">{pos_html}</div>
        <div class="card-sub">{robo.estado.status_decisao}</div>
      </div>
    </div>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Hora</th>
            <th>Saída</th>
            <th>Entrada</th>
            <th>Saída ($)</th>
            <th>Resultado</th>
          </tr>
        </thead>
        <tbody>
          {linhas_html}
        </tbody>
      </table>
    </div>
  </div>
</body>
</html>"""
