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

    ids_cargos = {c["id"] for c in catalogo["cargos"]}
    cargo, cargo_mencionado = _texto(e.get("cargo")), _dito(e.get("cargo_mencionado"), base)
    if not cargo_mencionado or cargo not in ids_cargos:
        cargo = None
        if cargo_mencionado:
            invalidos.append(f"o cargo \"{cargo_mencionado}\" não existe no diretório")
        else:
            faltando.append("o cargo")

    nivel, nivel_mencionado = _texto(e.get("nivel")), _dito(e.get("nivel_mencionado"), base)
    if not nivel_mencionado or nivel not in catalogo["niveis"]:
        nivel = None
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
        )
    return _pergunta(pessoa, faltando, invalidos, catalogo)


# ---------------------------------------------------------------- homônimos

_EMAIL_NIMBUS = re.compile(r"\b([a-z0-9]+(?:\.[a-z0-9]+)*@nimbus\.dev)\b")


def email_do_rh(conversa: list[dict[str, str]] | None) -> str | None:
    """E-mail escrito explicitamente pelo RH na última resposta (regex, sem modelo)."""
    if not conversa:
        return None
    achado = _EMAIL_NIMBUS.search(_norm(conversa[-1]["resposta"]))
    return achado.group(1) if achado else None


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
    return (f"O e-mail {email}, gerado pela regra para {pessoa}, já está em uso por {dono}. "
            "Nada foi criado. Se for outra pessoa, responda com o e-mail que ela deve receber "
            "(ex.: nome.sobrenome2@nimbus.dev); se for a mesma pessoa, responda \"cancelar\".")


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
