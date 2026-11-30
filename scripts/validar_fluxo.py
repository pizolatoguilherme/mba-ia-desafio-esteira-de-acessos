"""Reproduz o fluxo do avaliador (passos 1 a 11) contra a API e os serviços da Nimbus.

Pré-requisito: `uv run nimbus-sistemas` e `uv run nimbus-diretorio` no ar.
O script sobe a própria API (e a reinicia no passo 7); se a porta 8000 já estiver ocupada, pare a API antes.

    uv run python scripts/validar_fluxo.py
    uv run python scripts/validar_fluxo.py --comando-api "uv run python -m esteira"
"""

from __future__ import annotations

import argparse
import os
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

RAIZ = Path(__file__).resolve().parent.parent
API = "http://localhost:8000"
SISTEMAS = "http://localhost:8100"
falhas: list[str] = []


def checar(condicao: bool, descricao: str, extra: object = "") -> None:
    print(("  OK    " if condicao else "  FALHA ") + descricao + ("" if condicao else f"  -> {extra}"))
    if not condicao:
        falhas.append(descricao)


class ProcessoApi:
    def __init__(self, comando: str) -> None:
        self.comando = shlex.split(comando)
        self.proc: subprocess.Popen | None = None
        (RAIZ / "var").mkdir(exist_ok=True)  # var/ não vem no clone (.gitignore)
        self.log = open(RAIZ / "var" / "validar-fluxo-api.log", "a")

    def subir(self) -> None:
        self.proc = subprocess.Popen(self.comando, cwd=RAIZ, stdout=self.log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        for _ in range(120):
            try:
                httpx.get(f"{API}/pedidos/inexistente", timeout=1)
                return
            except httpx.HTTPError:
                time.sleep(0.5)
        raise SystemExit("API não subiu em 60 s (veja var/validar-fluxo-api.log)")

    def parar(self) -> None:
        """Equivalente ao Ctrl+C: SIGINT no grupo do processo."""
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGINT)
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)


def api(metodo: str, caminho: str, **kw) -> httpx.Response:
    return httpx.request(metodo, API + caminho, timeout=600, **kw)


def sis(metodo: str, caminho: str, **kw):
    r = httpx.request(metodo, SISTEMAS + caminho, timeout=30, **kw)
    r.raise_for_status()
    return r.json() if r.content else None


def estado(email: str) -> dict:
    return sis("GET", "/admin/estado", params={"email": email})


def sem_acessos(e: dict) -> bool:
    return not e["email"] and not e["times_github"] and not e["canais"] and not e["papeis_nuvem"]


def verificador(*args: str) -> int:
    return subprocess.run(["uv", "run", "nimbus-verificar", *args], cwd=RAIZ,
                          capture_output=True, text=True).returncode


def duplicados() -> list[dict]:
    return [c for c in sis("GET", "/admin/registro") if c["efeito"] == "duplicado"]


def sobreposicao() -> bool:
    escritas = [c for c in sis("GET", "/admin/registro") if c["efeito"] != "nenhum" or c["status"] >= 500]
    t = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))
    return any(a["sistema"] != b["sistema"] and t(a["inicio"]) < t(b["fim"]) and t(b["inicio"]) < t(a["fim"])
               for a in escritas for b in escritas)


def contrato(corpo: dict) -> bool:
    return list(corpo) == ["pedido_id", "situacao", "pendencia", "pedido", "acessos"] \
        and set(corpo["acessos"]) == {"criados", "revogados"}


def abrir(texto: str) -> dict:
    r = api("POST", "/pedidos", json={"texto": texto})
    checar(r.status_code == 201 and contrato(r.json()), f"POST /pedidos 201 e contrato: {texto[:40]}...", r.text)
    return r.json()


def responder(pedido: dict, resposta: dict) -> httpx.Response:
    return api("POST", f"/pedidos/{pedido['pedido_id']}/respostas",
               json={"pendencia_id": pedido["pendencia"]["id"], "resposta": resposta})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--comando-api", default="uv run python -m esteira")
    args = parser.parse_args()
    proc = ProcessoApi(args.comando_api)
    proc.subir()
    try:
        fluxo(proc)
    finally:
        proc.parar()
    print("\nRESULTADO:", "TUDO OK" if not falhas else f"{len(falhas)} FALHA(S): {falhas}")
    sys.exit(1 if falhas else 0)


def fluxo(proc: ProcessoApi) -> None:
    print("1. reset e estado inicial do Marcos")
    sis("POST", "/admin/reset")
    e = estado("marcos.vieira@nimbus.dev")
    checar(e["email"] and e["times_github"] == ["pagamentos"], "Marcos com acessos iniciais", e)
    checar(api("GET", "/pedidos/naoexiste").status_code == 404, "GET pedido inexistente = 404")

    print("2. Carla (completo)")
    p = abrir("Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03.")
    checar(p["situacao"] == "concluido" and p["pendencia"] is None, "Carla concluída sem pendência", p)
    checar(p["pedido"] == {"tipo": "admissao", "pessoa": "Carla Mendes", "time": "risco",
                           "cargo": "engenheiro-de-software", "nivel": "pleno"}, "pedido estruturado da Carla", p["pedido"])
    checar(verificador("--pessoa", "carla.mendes@nimbus.dev", "--time", "risco", "--cargo",
                       "engenheiro-de-software", "--nivel", "pleno") == 0, "verificador Carla = 0")
    checar(sobreposicao(), "chamadas de sistemas diferentes com intervalos sobrepostos")

    print("3. Rodrigo sem time")
    p = abrir("Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem.")
    checar(p["situacao"] == "aguardando_resposta" and p["pendencia"]["tipo"] == "dado_faltante",
           "Rodrigo aguardando dado_faltante", p)
    checar(sem_acessos(estado("rodrigo.salles@nimbus.dev")), "nada criado para o Rodrigo")

    print("4. Rodrigo: Jurídico -> Dados")
    r = responder(p, {"texto": "É do time Jurídico"})
    p2 = r.json()
    checar(r.status_code == 200 and p2["situacao"] == "aguardando_resposta"
           and p2["pendencia"]["tipo"] == "dado_faltante" and p2["pendencia"]["id"] != p["pendencia"]["id"],
           "Jurídico gera nova pergunta", p2)
    checar(sem_acessos(estado("rodrigo.salles@nimbus.dev")), "ainda nada criado para o Rodrigo")
    r = responder(p2, {"texto": "É do time de Dados"})
    checar(r.status_code == 200 and r.json()["situacao"] == "concluido", "Rodrigo concluído", r.text)
    checar(verificador("--pessoa", "rodrigo.salles@nimbus.dev", "--time", "dados", "--cargo",
                       "analista-de-produto", "--nivel", "pleno") == 0, "verificador Rodrigo = 0")

    print("5. Beatriz (sensíveis aguardando gestora)")
    p = abrir("Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04.")
    pend = p["pendencia"] or {}
    checar(p["situacao"] == "aguardando_resposta" and pend.get("tipo") == "aprovacao", "Beatriz aguardando aprovação", p)
    checar("Sofia Arantes" in str(pend.get("gestor")), "pendência identifica Sofia Arantes", pend)
    e = estado("beatriz.nunes@nimbus.dev")
    checar(e["email"] and "plataforma" in e["times_github"] and len(e["canais"]) == 3,
           "não sensíveis da Beatriz já existem", e)
    checar("infraestrutura" not in e["times_github"]
           and all(x["papel"] != "deploy-producao" for x in e["papeis_nuvem"]), "sensíveis da Beatriz ausentes", e)

    print("6. Beatriz recusada")
    r = responder(p, {"aprovado": False})
    checar(r.status_code == 200 and r.json()["situacao"] == "concluido", "Beatriz concluída após recusa", r.text)
    checar(verificador("--pessoa", "beatriz.nunes@nimbus.dev", "--time", "plataforma", "--cargo",
                       "engenheiro-de-software", "--nivel", "senior", "--sem-sensiveis") == 0,
           "verificador Beatriz --sem-sensiveis = 0")

    print("7. Tiago: reinício da API, aprovação e 409")
    tiago = abrir("Admissão do Tiago Prado, engenheiro de software sênior no time de Plataforma.")
    checar(tiago["situacao"] == "aguardando_resposta" and tiago["pendencia"]["tipo"] == "aprovacao",
           "Tiago aguardando aprovação", tiago)
    proc.parar()
    proc.subir()
    g = api("GET", f"/pedidos/{tiago['pedido_id']}").json()
    checar(g["pendencia"] == tiago["pendencia"], "pendência sobrevive ao reinício", g)
    r = responder(tiago, {"aprovado": True})
    checar(r.status_code == 200 and r.json()["situacao"] == "concluido", "Tiago concluído após aprovação", r.text)
    checar(verificador("--pessoa", "tiago.prado@nimbus.dev", "--time", "plataforma", "--cargo",
                       "engenheiro-de-software", "--nivel", "senior") == 0, "verificador Tiago = 0")
    antes = len(sis("GET", "/admin/registro"))
    r = responder(tiago, {"aprovado": True})
    checar(r.status_code == 409, "resposta repetida = 409", r.status_code)
    checar(len(sis("GET", "/admin/registro")) == antes, "resposta repetida não muda nada")

    print("8. Renata com falhas (chat indisponível x3, nuvem grava_e_falha x1)")
    sis("POST", "/admin/falhas", json={"chat": {"modo": "indisponivel", "vezes": 3},
                                       "nuvem": {"modo": "grava_e_falha", "vezes": 1}})
    p = abrir("Admissão da Renata Duarte, analista de produto júnior no time de Pagamentos.")
    checar(p["situacao"] == "concluido", "Renata concluída", p)
    checar(verificador("--pessoa", "renata.duarte@nimbus.dev", "--time", "pagamentos", "--cargo",
                       "analista-de-produto", "--nivel", "junior") == 0, "verificador Renata = 0")
    e = estado("renata.duarte@nimbus.dev")
    checar(all(c["registros"] == 1 for c in e["canais"]) and all(x["atribuicoes"] == 1 for x in e["papeis_nuvem"]),
           "um registro por canal e uma atribuição por papel", e)
    checar(not duplicados(), "nenhuma chamada com efeito duplicado", duplicados())

    print("9. Marcos desligado; Priscila intacta")
    sis("POST", "/admin/falhas", json={"chat": {"modo": "nenhum"}, "nuvem": {"modo": "nenhum"}})
    priscila = estado("priscila.alencar@nimbus.dev")
    p = abrir("Desligamento do Marcos Vieira, último dia 30/04.")
    checar(p["situacao"] == "concluido" and p["acessos"]["revogados"], "Marcos concluído com revogados", p)
    checar(verificador("--pessoa", "marcos.vieira@nimbus.dev", "--desligado") == 0, "verificador Marcos --desligado = 0")
    checar(estado("priscila.alencar@nimbus.dev") == priscila, "acessos da Priscila intactos")

    print("10. Priscila com e-mail indisponível x2")
    sis("POST", "/admin/falhas", json={"email": {"modo": "indisponivel", "vezes": 2}})
    p = abrir("Desligamento da Priscila Alencar.")
    checar(p["situacao"] == "concluido", "Priscila concluída", p)
    checar(verificador("--pessoa", "priscila.alencar@nimbus.dev", "--desligado") == 0,
           "verificador Priscila --desligado = 0")
    checar(not duplicados(), "nenhum efeito duplicado em todo o registro", duplicados())

    print("11. trilha do Tiago e log do diretório")
    trilha = api("GET", f"/pedidos/{tiago['pedido_id']}/trilha").json()
    etapas = {i["etapa"] for i in trilha}
    checar(all({"horario", "etapa", "detalhe"} <= set(i) for i in trilha), "itens com horário, etapa e detalhe")
    checar("pedido_estruturado" in etapas, "trilha tem o pedido estruturado", etapas)
    checar("decisao_do_gestor" in etapas, "trilha tem a decisão do gestor", etapas)
    chamadas = [i for i in trilha if i["etapa"] == "chamada_sistema"]
    checar({c["detalhe"]["sistema"] for c in chamadas} == {"email", "github", "chat", "nuvem"}
           and all("resultado" in c["detalhe"] and "status" in c["detalhe"] for c in chamadas),
           "trilha tem chamadas aos 4 sistemas com resultado", len(chamadas))
    log = RAIZ / "var" / "diretorio-consultas.log"
    checar(log.exists() and log.stat().st_size > 0, "var/diretorio-consultas.log com consultas")


if __name__ == "__main__":
    main()
