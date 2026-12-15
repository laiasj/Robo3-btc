import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, time
from typing import Optional


ARQUIVO_PLACAR = "placar_diario.json"


@dataclass
class ConfigRobo:
    modo: str = "SIMULACAO"
    banca_inicial_usd: float = 50.00
    entrada_usd: float = 5.00
    alvo_usd: float = 2.00
    stop_usd: float = 1.00
    limite_perda_dia_usd: float = 4.00
    meta_lucro_dia_usd: float = 6.00

    janela_media: int = 20
    gatilho_queda_pct: float = 1.20
    gatilho_alta_pct: float = 1.20
    permitir_compra: bool = True
    permitir_venda: bool = False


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
    data_ref: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d"))
    ganho_dia_usd: float = 0.0
    perda_dia_usd: float = 0.0
    acertos_dia: int = 0
    erros_dia: int = 0
    bloqueado_hoje: bool = False
    motivo_bloqueio: str = ""
    posicao: Optional[PosicaoAberta] = None

    @property
    def saldo_dia_usd(self) -> float:
        return round(self.ganho_dia_usd - self.perda_dia_usd, 2)


class RoboSnipe:
    def __init__(self, cfg: ConfigRobo):
        self.cfg = cfg
        self.precos_historico: list[float] = []
        self.estado = self._carregar_estado()

    def _carregar_estado(self) -> EstadoDiario:
        hoje = datetime.now().strftime("%Y-%m-%d")
        if os.path.exists(ARQUIVO_PLACAR):
            try:
                with open(ARQUIVO_PLACAR, "r", encoding="utf-8") as f:
                    data = json.load(f)
                pos_data = data.get("posicao")
                posicao = PosicaoAberta(**pos_data) if pos_data else None
                estado = EstadoDiario(
                    data_ref=data.get("data_ref", hoje),
                    ganho_dia_usd=float(data.get("ganho_dia_usd", 0.0)),
                    perda_dia_usd=float(data.get("perda_dia_usd", 0.0)),
                    acertos_dia=int(data.get("acertos_dia", 0)),
                    erros_dia=int(data.get("erros_dia", 0)),
                    bloqueado_hoje=bool(data.get("bloqueado_hoje", False)),
                    motivo_bloqueio=str(data.get("motivo_bloqueio", "")),
                    posicao=posicao,
                )
                self._verificar_novo_dia(estado, datetime.now())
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
            self.estado = EstadoDiario(data_ref=hoje, posicao=pos_atual)
            self._salvar_estado()

    def dentro_da_janela_ativa(self, agora: datetime) -> bool:
        h = agora.time()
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

    def obter_preco_mercado(self, tick_simulado: int) -> float:
        if self.cfg.modo == "REAL":
            raise NotImplementedError("Configure a leitura de preço real para modo='REAL'")

        base = 95000.0
        oscilacao = ((tick_simulado % 17) - 8) * 140.0
        pico_snipe = (
            -1350.0
            if (tick_simulado % 29 == 0)
            else (1350.0 if (tick_simulado % 41 == 0) else 0.0)
        )
        return round(base + oscilacao + pico_snipe, 2)

    def avaliar_sinal_snipe(self, preco_atual: float) -> Optional[str]:
        self.precos_historico.append(preco_atual)
        if len(self.precos_historico) > self.cfg.janela_media:
            self.precos_historico.pop(0)

        if len(self.precos_historico) < self.cfg.janela_media:
            return None

        media = sum(self.precos_historico) / len(self.precos_historico)
        if media <= 0:
            return None

        desvio_pct = ((preco_atual - media) / media) * 100.0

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
        self._salvar_estado()
        print(
            f"[{agora.strftime('%H:%M:%S')}] SNIPE ABERTO ({lado}) @ ${preco:.2f} | "
            f"Lote: ${tamanho:.2f} | Alvo: +${self.cfg.alvo_usd:.2f} | Stop: -${self.cfg.stop_usd:.2f}"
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

        if pnl_atual_usd >= pos.alvo_usd:
            self._fechar_posicao(round(pos.alvo_usd, 2), preco_atual, agora, "ALVO")
        elif pnl_atual_usd <= -pos.stop_usd:
            self._fechar_posicao(round(-pos.stop_usd, 2), preco_atual, agora, "STOP")

    def _fechar_posicao(
        self, pnl_realizado_usd: float, preco_saida: float, agora: datetime, motivo: str
    ):
        self.estado.posicao = None

        if pnl_realizado_usd >= 0:
            self.estado.ganho_dia_usd = round(self.estado.ganho_dia_usd + pnl_realizado_usd, 2)
            self.estado.acertos_dia += 1
        else:
            self.estado.perda_dia_usd = round(self.estado.perda_dia_usd + abs(pnl_realizado_usd), 2)
            self.estado.erros_dia += 1

        self._salvar_estado()
        print(
            f"[{agora.strftime('%H:%M:%S')}] FECHADO ({motivo}) @ ${preco_saida:.2f} | "
            f"PnL: ${pnl_realizado_usd:+.2f} | {self.resumo_placar()}"
        )
        self.checar_travas_diarias()

    def resumo_placar(self) -> str:
        return (
            f"Banca: ${self.banca_atual():.2f} | "
            f"Ganho: +${self.estado.ganho_dia_usd:.2f} | "
            f"Perda: -${self.estado.perda_dia_usd:.2f} | "
            f"Saldo Dia: ${self.estado.saldo_dia_usd:+.2f} | "
            f"A/E: {self.estado.acertos_dia}/{self.estado.erros_dia} | "
            f"Status: {'TRAVADO (' + self.estado.motivo_bloqueio + ')' if self.estado.bloqueado_hoje else 'ATIVO'}"
        )

    def passo(self, tick_simulado: int = 0, agora_override: Optional[datetime] = None):
        agora = agora_override or datetime.now()
        self._verificar_novo_dia(self.estado, agora)

        preco = self.obter_preco_mercado(tick_simulado)

        if self.estado.posicao is not None:
            self.gerenciar_posicao_aberta(preco, agora)
            return

        if not self.dentro_da_janela_ativa(agora):
            return

        liberado, _ = self.checar_travas_diarias()
        if not liberado:
            return

        sinal = self.avaliar_sinal_snipe(preco)
        if sinal:
            self.abrir_posicao(sinal, preco, agora)


def rodar_teste_rapido(robo: RoboSnipe, ciclos: int = 120):
    print("=== INICIANDO TESTE DO ROBÔ SNIPE ($50 | 06:00-00:00 | 1 POSIÇÃO) ===")
    for i in range(ciclos):
        hora_simulada = datetime.now().replace(hour=10, minute=0, second=0)
        robo.passo(tick_simulado=i, agora_override=hora_simulada)
        if robo.estado.bloqueado_hoje:
            print("Robô travou automaticamente pela regra do dia.")
            break
    print("=== FIM DO TESTE ===")
    print(robo.resumo_placar())


if __name__ == "__main__":
    config = ConfigRobo(
        modo="SIMULACAO",
        banca_inicial_usd=50.00,
        entrada_usd=5.00,
        alvo_usd=2.00,
        stop_usd=1.00,
        limite_perda_dia_usd=4.00,
        meta_lucro_dia_usd=6.00,
    )
    robo = RoboSnipe(config)
    rodar_teste_rapido(robo, ciclos=120)
