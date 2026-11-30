"""Trilha de auditoria por pedido, persistida no SQLite (sobrevive a reinícios)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from esteira.banco import conexao

log = logging.getLogger("esteira.auditoria")


def agora_iso() -> str:
    """Horário UTC ISO-8601 com milissegundos e sufixo "Z"."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json(valor: Any) -> str:
    return json.dumps(valor, ensure_ascii=False, default=str)


def registrar(pedido_id: str, etapa: str, detalhe: dict[str, Any] | None = None) -> dict[str, Any]:
    """Grava um item na trilha do pedido e devolve o item gravado."""
    texto = _json(detalhe or {})
    item = {"horario": agora_iso(), "etapa": etapa, "detalhe": json.loads(texto)}
    with conexao(imediata=True) as con:
        con.execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, item["horario"], etapa, texto),
        )
    log.info("pedido=%s etapa=%s detalhe=%s", pedido_id, etapa, texto)
    return item


def listar(pedido_id: str) -> list[dict[str, Any]]:
    """Itens da trilha do pedido, na ordem de inserção."""
    with conexao() as con:
        linhas = con.execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY id",
            (pedido_id,),
        ).fetchall()
    return [
        {"horario": l["horario"], "etapa": l["etapa"], "detalhe": json.loads(l["detalhe"])}
        for l in linhas
    ]



# ---------------------------------------------------------------- plugin do ADK

from google.adk.plugins.base_plugin import BasePlugin  # noqa: E402


def _resumo(valor: Any, limite: int = 2000) -> Any:
    texto = _json(valor)
    return json.loads(texto) if len(texto) <= limite else texto[:limite] + "..."


class AuditoriaPlugin(BasePlugin):
    """Hooks do Runner que alimentam a trilha: saída de cada nó, pausas humanas e resposta do modelo.

    A saída do agente não chega aqui como saída de nó (o ADK a trata como mensagem), por isso o
    pedido estruturado também é gravado explicitamente pelo nó `validar` do workflow.
    """

    def __init__(self) -> None:
        super().__init__(name="auditoria")

    async def on_event_callback(self, *, invocation_context, event):
        pedido_id = invocation_context.session.state.get("pedido_id")
        if not pedido_id:
            return None
        no = (event.node_info.path if event.node_info else "") or event.author
        for chamada in event.get_function_calls() or []:
            if chamada.name == "adk_request_input":
                registrar(pedido_id, "pausa_humana", {"no": no, "interrupt_id": chamada.id,
                                                       "mensagem": (chamada.args or {}).get("message"),
                                                       "payload": (chamada.args or {}).get("payload")})
        if event.output is not None:
            registrar(pedido_id, "no_concluido", {"no": no, "saida": _resumo(event.output)})
        return None

    async def after_model_callback(self, *, callback_context, llm_response):
        pedido_id = callback_context.state.get("pedido_id")
        if pedido_id and llm_response.content and llm_response.content.parts:
            texto = "".join(p.text or "" for p in llm_response.content.parts if not p.thought)
            chamadas = [p.function_call.name for p in llm_response.content.parts if p.function_call]
            registrar(pedido_id, "resposta_do_modelo", {"agente": callback_context.agent_name,
                                                         "texto": texto, "chamadas": chamadas})
        return None
