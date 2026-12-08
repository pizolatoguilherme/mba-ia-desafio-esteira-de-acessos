"""Conferência determinística do pedido extraído pelo agente, sempre via MCP.

O agente pode errar ou inventar; aqui o código confere cada valor no diretório
(servidor MCP) e, se faltar algo ou o valor não existir, devolve a pergunta ao RH
em vez de chutar. Além disso, todo valor só é aceito se o RH de fato o escreveu:
a menção devolvida pelo agente precisa aparecer no texto do pedido ou nas respostas.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from esteira import diretorio
from esteira.identidade import gerar_email


def _norm(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto.strip().casefold())
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def _radical(palavra: str) -> str:
    """Remove a flexão final (engenheira/engenheiro, plena/pleno, dados/dado)."""
    return re.sub(r"[aoes]+$", "", palavra) if len(palavra) > 3 else palavra


def radicais(texto: str) -> str:
    """Texto normalizado (sem acento, minúsculo) reduzido a radicais separados por espaço."""
    return " ".join(_radical(p) for p in re.findall(r"[a-z0-9]+", _norm(texto)))


def base_textual(texto: str, conversa: list[dict[str, str]] | None) -> str:
    """O que o RH escreveu: o pedido e as respostas (as perguntas, que citam o catálogo, ficam de fora)."""
    return radicais(" \n ".join([texto, *(c["resposta"] for c in conversa or [])]))


def _foi_dito(mencionado: str | None, base: str) -> bool:
    r = radicais(mencionado or "")
    return bool(r) and f" {r} " in f" {base} "


async def carregar_catalogo() -> dict[str, Any]:
    """Times, cargos e níveis válidos, lidos pelo MCP."""
    times = await diretorio.listar_times()
    cargos = await diretorio.listar_cargos()
    return {
        "times": [{"id": t["id"], "nome": t["nome"]} for t in times],
        "cargos": cargos["cargos"],
        "niveis": cargos["niveis"],
    }


def montar_mensagem(texto: str, conversa: list[dict[str, str]], catalogo: dict[str, Any]) -> str:
    """Texto entregue ao agente: catálogo + pedido + perguntas e respostas do RH."""
    linhas = ["CATÁLOGO"]
    linhas.append("times: " + "; ".join(f"{t['id']} ({t['nome']})" for t in catalogo["times"]))
    linhas.append("cargos: " + "; ".join(f"{c['id']} ({c['nome']})" for c in catalogo["cargos"]))
    linhas.append("niveis: " + ", ".join(catalogo["niveis"]))
    linhas += ["", "PEDIDO", texto]
    for item in conversa:
        linhas += ["", f"PERGUNTA AO RH: {item['pergunta']}", f"RESPOSTA DO RH: {item['resposta']}"]
    return "\n".join(linhas)


@dataclass
class Validacao:
    completo: bool
    pedido: dict[str, Any] = field(default_factory=dict)   # objeto "pedido" do contrato
    email: str | None = None
    gestor: dict[str, Any] | None = None
    problemas: list[str] = field(default_factory=list)
    mensagem: str | None = None                             # pergunta ao RH
    correcoes: list[str] = field(default_factory=list)      # id do modelo trocado pelo do texto

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def _texto(valor: Any) -> str | None:
    return valor.strip() if isinstance(valor, str) and valor.strip() else None


async def _conferir_time(id_: str | None, mencionado: str | None) -> tuple[dict | None, str | None]:
    """Devolve (time, problema). O id escolhido pelo agente precisa bater com o que o RH escreveu."""
    if id_:
        time = await diretorio.consultar_time(id_)
        if time and (not mencionado or _norm(time["id"]) in _norm(mencionado)
                     or _norm(time["nome"]) in _norm(mencionado)):
            return time, None
    if mencionado:
        time = await diretorio.consultar_time(mencionado)
        if time:
            return time, None
        return None, f"o time \"{mencionado}\" não existe no diretório"
    return None, None


# Abreviações usuais de nível, aplicadas aos radicais da menção antes da comparação.
_ABREVIACOES = {"sr": "senior", "jr": "junior"}


def _candidatos(mencionado: str, entradas: list[tuple[str, str]]) -> list[str]:
    """Ids do catálogo cujo nome (ou id) aparece, por radicais, no trecho que o RH escreveu."""
    base = " ".join(_ABREVIACOES.get(t, t) for t in radicais(mencionado).split())
    achados: list[str] = []
    for id_, nome in entradas:
        formas = (radicais(nome), radicais(id_.replace("-", " ")))
        if any(f and f" {f} " in f" {base} " for f in formas) and id_ not in achados:
            achados.append(id_)
    return achados


def _resolver(campo: str, id_modelo: str | None, mencionado: str,
              entradas: list[tuple[str, str]], correcoes: list[str]) -> str | None:
    """Cargo e nível saem do texto do RH, em código; o id do modelo não decide.

    - um único item do catálogo corresponde à menção: é ele, mesmo que o modelo diga outro;
    - nível sem correspondência única: None (o fluxo pergunta ao RH), porque o nível muda o acesso;
    - cargo sem correspondência única: vale o id do modelo se for do catálogo e compatível com a
      menção (o cargo não muda o acesso; evita pergunta à toa por redações como "desenvolvedora").
    """
    candidatos = _candidatos(mencionado, entradas)
    if len(candidatos) == 1:
        if id_modelo and id_modelo != candidatos[0]:
            correcoes.append(f"{campo}: modelo disse {id_modelo!r}, o texto \"{mencionado}\" diz {candidatos[0]!r}")
        return candidatos[0]
    if campo == "nivel":
        return None
    ids = {i for i, _ in entradas}
    if id_modelo in ids and (not candidatos or id_modelo in candidatos):
        return id_modelo
    return None


def _dito(valor: Any, base: str) -> str | None:
    """Menção aceita só se o RH a escreveu; caso contrário conta como não informada."""
    texto = _texto(valor)
    return texto if texto and _foi_dito(texto, base) else None


async def validar(extraido: dict[str, Any] | None, catalogo: dict[str, Any], base: str) -> Validacao:
    """`base` = base_textual(texto, conversa): trava contra valor inventado pelo modelo."""
    e = extraido or {}
    tipo = e.get("tipo") if e.get("tipo") in ("admissao", "desligamento") else None
    pessoa = _dito(e.get("pessoa"), base)
    faltando: list[str] = []
    invalidos: list[str] = []

    if not tipo:
        faltando.append("se o pedido é de admissão ou de desligamento")
    if not pessoa:
        faltando.append("o nome completo da pessoa")

    if tipo == "desligamento":
        colaborador = await diretorio.consultar_colaborador(pessoa) if pessoa else None
        if pessoa and (not colaborador or colaborador.get("situacao") != "ativo"):
            invalidos.append(f"não encontrei \"{pessoa}\" entre os colaboradores ativos do diretório")
        if not faltando and not invalidos:
            return Validacao(
                completo=True,
                pedido={"tipo": tipo, "pessoa": colaborador["nome"], "time": colaborador["time"],
                        "cargo": colaborador["cargo"], "nivel": colaborador["nivel"]},
                email=colaborador["email"],
            )
        return _pergunta(pessoa, faltando, invalidos, catalogo)

    time_mencionado = _dito(e.get("time_mencionado"), base)
    time, problema_time = (await _conferir_time(_texto(e.get("time")), time_mencionado)
                           if time_mencionado else (None, None))
    if problema_time:
        invalidos.append(problema_time)
    elif not time and tipo == "admissao":
        faltando.append("o time")

    correcoes: list[str] = []
    cargos = [(c["id"], c["nome"]) for c in catalogo["cargos"]]
    cargo_mencionado = _dito(e.get("cargo_mencionado"), base)
    cargo = _resolver("cargo", _texto(e.get("cargo")), cargo_mencionado, cargos, correcoes) \
        if cargo_mencionado else None
    if not cargo:
        if cargo_mencionado:
            invalidos.append(f"o cargo \"{cargo_mencionado}\" não existe no diretório")
        else:
            faltando.append("o cargo")

    niveis = [(n, n) for n in catalogo["niveis"]]
    nivel_mencionado = _dito(e.get("nivel_mencionado"), base)
    nivel = _resolver("nivel", _texto(e.get("nivel")), nivel_mencionado, niveis, correcoes) \
        if nivel_mencionado else None
    if not nivel:
        if nivel_mencionado:
            invalidos.append(f"o nível \"{nivel_mencionado}\" não existe no diretório")
        else:
            faltando.append("o nível")

    email = None
    if pessoa:
        try:
            email = gerar_email(pessoa)
        except ValueError:
            faltando.append("o nome e o sobrenome da pessoa")

    if tipo == "admissao" and not faltando and not invalidos:
        return Validacao(
            completo=True,
            pedido={"tipo": tipo, "pessoa": pessoa, "time": time["id"], "cargo": cargo, "nivel": nivel},
            email=email,
            gestor=time["gestor"],
            correcoes=correcoes,
        )
    return _pergunta(pessoa, faltando, invalidos, catalogo)


# ---------------------------------------------------------------- homônimos

def rh_cancelou(conversa: list[dict[str, str]] | None) -> bool:
    return bool(conversa) and "cancel" in _norm(conversa[-1]["resposta"])


async def dono_do_email(email: str, conta_existe: bool) -> str | None:
    """Quem já usa o endereço: colaborador no diretório (MCP) ou conta no sistema de e-mail."""
    colaborador = await diretorio.consultar_colaborador(email)
    if colaborador:
        return f"{colaborador['nome']} (time {colaborador['time']}, {colaborador['situacao']} no diretório)"
    if conta_existe:
        return "uma conta já existente no sistema de e-mail"
    return None


def mensagem_colisao(pessoa: str, email: str, dono: str) -> str:
    return (f"O e-mail {email}, gerado pela regra (primeiro nome + último sobrenome) para {pessoa}, "
            f"já está em uso por {dono}. Nada foi criado, e a regra não permite outro endereço. "
            "Se o nome estiver incorreto, informe o nome completo correto; "
            "caso contrário, responda \"cancelar\" para encerrar o pedido.")


def _pergunta(pessoa: str | None, faltando: list[str], invalidos: list[str], catalogo: dict) -> Validacao:
    quem = f" do(a) {pessoa}" if pessoa else ""
    partes: list[str] = []
    if invalidos:
        frase = "; ".join(invalidos)
        partes.append(frase[0].upper() + frase[1:] + ".")
    if faltando:
        if faltando == ["o time"]:
            partes.append(f"Qual é o time{quem}?")
        else:
            partes.append(f"Preciso saber{(' ' + quem.strip()) if quem else ''}: " + ", ".join(faltando) + ".")
    elif invalidos:
        partes.append("Pode informar o valor correto?")
    partes.append(
        "Times: " + ", ".join(t["nome"] for t in catalogo["times"])
        + ". Cargos: " + ", ".join(c["nome"] for c in catalogo["cargos"])
        + ". Níveis: " + ", ".join(catalogo["niveis"]) + "."
    )
    return Validacao(completo=False, problemas=invalidos + faltando, mensagem=" ".join(partes))
