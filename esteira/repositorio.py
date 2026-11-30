"""Pedidos persistidos no SQLite (tabela `pedidos`)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Literal

from esteira.auditoria import agora_iso
from esteira.banco import conexao

SITUACAO_INICIAL = "em_andamento"
CAMPOS_ATUALIZAVEIS = ("situacao", "pendencia", "pedido")
_CAMPOS_JSON = ("pendencia", "pedido")


def _json(valor: Any) -> str:
    return json.dumps(valor, ensure_ascii=False, default=str)


def _ler(con: sqlite3.Connection, pedido_id: str) -> dict[str, Any] | None:
    linha = con.execute("SELECT * FROM pedidos WHERE pedido_id = ?", (pedido_id,)).fetchone()
    if linha is None:
        return None
    return {
        "pedido_id": linha["pedido_id"],
        "texto": linha["texto"],
        "situacao": linha["situacao"],
        "pendencia": json.loads(linha["pendencia"]) if linha["pendencia"] is not None else None,
        "pedido": json.loads(linha["pedido"]) if linha["pedido"] is not None else None,
        "acessos": json.loads(linha["acessos"]),
        "criado_em": linha["criado_em"],
        "atualizado_em": linha["atualizado_em"],
    }


def criar(pedido_id: str, texto: str) -> dict[str, Any]:
    """Cria o pedido (idempotente: se já existe, devolve o existente)."""
    agora = agora_iso()
    with conexao(imediata=True) as con:
        con.execute(
            "INSERT OR IGNORE INTO pedidos "
            "(pedido_id, texto, situacao, pendencia, pedido, acessos, criado_em, atualizado_em) "
            "VALUES (?, ?, ?, NULL, NULL, ?, ?, ?)",
            (pedido_id, texto, SITUACAO_INICIAL, _json({"criados": [], "revogados": []}), agora, agora),
        )
        registro = _ler(con, pedido_id)
    assert registro is not None
    return registro


def obter(pedido_id: str) -> dict[str, Any] | None:
    with conexao() as con:
        return _ler(con, pedido_id)


def atualizar(pedido_id: str, **campos: Any) -> dict[str, Any]:
    """Atualiza situacao/pendencia/pedido (valores JSON; None permitido)."""
    invalidos = set(campos) - set(CAMPOS_ATUALIZAVEIS)
    if invalidos:
        raise ValueError(f"campos não atualizáveis: {sorted(invalidos)}")
    if campos.get("situacao", "") is None:
        raise ValueError("situacao não pode ser None")
    with conexao(imediata=True) as con:
        if _ler(con, pedido_id) is None:
            raise KeyError(pedido_id)
        if campos:
            atribuicoes = ", ".join(f"{c} = ?" for c in campos)
            valores = [
                (None if v is None else _json(v)) if c in _CAMPOS_JSON else v
                for c, v in campos.items()
            ]
            con.execute(
                f"UPDATE pedidos SET {atribuicoes}, atualizado_em = ? WHERE pedido_id = ?",
                (*valores, agora_iso(), pedido_id),
            )
        registro = _ler(con, pedido_id)
    assert registro is not None
    return registro


def adicionar_acesso(
    pedido_id: str, tipo: Literal["criados", "revogados"], item: dict[str, Any]
) -> None:
    """Acrescenta um acesso; dedup por (sistema, recurso) mantendo o primeiro. Atômico."""
    if tipo not in ("criados", "revogados"):
        raise ValueError(f"tipo inválido: {tipo!r}")
    with conexao(imediata=True) as con:
        linha = con.execute(
            "SELECT acessos FROM pedidos WHERE pedido_id = ?", (pedido_id,)
        ).fetchone()
        if linha is None:
            raise KeyError(pedido_id)
        acessos = json.loads(linha["acessos"])
        lista = acessos.setdefault(tipo, [])
        chave = (item.get("sistema"), item.get("recurso"))
        if any((a.get("sistema"), a.get("recurso")) == chave for a in lista):
            return
        lista.append(item)
        con.execute(
            "UPDATE pedidos SET acessos = ?, atualizado_em = ? WHERE pedido_id = ?",
            (_json(acessos), agora_iso(), pedido_id),
        )


def resposta_api(pedido_id: str) -> dict[str, Any] | None:
    """Objeto do contrato da API (5 campos)."""
    registro = obter(pedido_id)
    if registro is None:
        return None
    return {
        "pedido_id": registro["pedido_id"],
        "situacao": registro["situacao"],
        "pendencia": registro["pendencia"],
        "pedido": registro["pedido"],
        "acessos": {
            "criados": registro["acessos"].get("criados", []),
            "revogados": registro["acessos"].get("revogados", []),
        },
    }
