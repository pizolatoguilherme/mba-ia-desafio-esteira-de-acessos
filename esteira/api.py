"""API da esteira (contrato do enunciado) sobre Runner + App + DatabaseSessionService.

Cada pedido é uma sessão do ADK (session_id = pedido_id) persistida em SQLite. Uma chamada
devolve quando o pedido conclui ou quando o workflow pausa esperando uma resposta humana
(RequestInput). Depois de um reinício, a resposta retoma a mesma sessão de onde parou.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from google.adk import Runner
from google.adk.apps import App
from google.adk.sessions import DatabaseSessionService
from google.genai import types

from esteira import auditoria, config, repositorio
from esteira.workflow import criar_workflow

log = logging.getLogger("esteira.api")

NOME_APP = "esteira"
USUARIO = "rh"

_trava = asyncio.Lock()  # o avaliador abre um pedido por vez; serializa execuções do workflow
_runner: Runner | None = None
_sessoes: DatabaseSessionService | None = None


@asynccontextmanager
async def _ciclo_de_vida(_: FastAPI):
    global _runner, _sessoes
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    _sessoes = DatabaseSessionService(f"sqlite+aiosqlite:///{config.DB_SESSOES}")
    app_adk = App(name=NOME_APP, root_agent=criar_workflow(), plugins=[auditoria.AuditoriaPlugin()])
    _runner = Runner(app=app_adk, session_service=_sessoes)
    yield
    await _runner.close()


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=_ciclo_de_vida)


# ---------------------------------------------------------------- execução do workflow

def _pendencias_abertas(eventos) -> list[dict[str, Any]]:
    """adk_request_input sem function_response correspondente = pausa pendente."""
    chamadas: dict[str, dict] = {}
    respondidas: set[str] = set()
    for ev in eventos:
        if not ev.content or not ev.content.parts:
            continue
        for parte in ev.content.parts:
            if parte.function_call and parte.function_call.name == "adk_request_input":
                chamadas[parte.function_call.id] = dict(parte.function_call.args or {})
            if parte.function_response and parte.function_response.name == "adk_request_input":
                respondidas.add(parte.function_response.id)
    return [{"id": i, **a} for i, a in chamadas.items() if i not in respondidas]


def _pendencia_do_contrato(aberta: dict[str, Any]) -> dict[str, Any]:
    payload = aberta.get("payload") or {}
    pendencia = {"id": aberta["id"], "tipo": payload.get("tipo", "dado_faltante"),
                 "mensagem": aberta.get("message") or payload.get("mensagem")}
    if pendencia["tipo"] == "aprovacao":
        pendencia["gestor"] = payload.get("gestor")
        pendencia["acessos_sensiveis"] = payload.get("acessos_sensiveis")
    return pendencia


async def _executar(pedido_id: str, mensagem: types.Content) -> None:
    """Roda o workflow até concluir ou pausar e sincroniza o estado do pedido."""
    try:
        async for _ in _runner.run_async(user_id=USUARIO, session_id=pedido_id, new_message=mensagem):
            pass
    except Exception as exc:  # noqa: BLE001
        log.exception("workflow falhou para o pedido %s", pedido_id)
        auditoria.registrar(pedido_id, "erro", {"tipo": type(exc).__name__, "mensagem": str(exc)})
        repositorio.atualizar(pedido_id, situacao="falhou", pendencia=None)
        return

    sessao = await _sessoes.get_session(app_name=NOME_APP, user_id=USUARIO, session_id=pedido_id)
    abertas = _pendencias_abertas(sessao.events)
    if abertas:
        pendencia = _pendencia_do_contrato(abertas[0])
        repositorio.atualizar(pedido_id, situacao="aguardando_resposta", pendencia=pendencia)
        etapa = "aprovacao_solicitada" if pendencia["tipo"] == "aprovacao" else "pergunta_ao_rh"
        auditoria.registrar(pedido_id, etapa, pendencia)
    elif sessao.state.get("concluido"):
        repositorio.atualizar(pedido_id, situacao="concluido", pendencia=None)
        auditoria.registrar(pedido_id, "pedido_concluido", repositorio.obter(pedido_id)["acessos"])
    else:
        repositorio.atualizar(pedido_id, situacao="falhou", pendencia=None)
        auditoria.registrar(pedido_id, "erro", {"mensagem": "workflow terminou sem concluir"})


SITUACOES_DO_CONTRATO = ("aguardando_resposta", "concluido", "falhou")


def _resposta(pedido_id: str, status: int = 200) -> JSONResponse:
    corpo = repositorio.resposta_api(pedido_id)
    # Estado interno (em_andamento) só sobra se o processo morreu no meio da execução.
    if corpo["situacao"] not in SITUACOES_DO_CONTRATO:
        corpo["situacao"] = "falhou"
    return JSONResponse(corpo, status_code=status)


def _exigir_pedido(pedido_id: str) -> dict[str, Any]:
    registro = repositorio.obter(pedido_id)
    if registro is None:
        raise HTTPException(status_code=404, detail="pedido não encontrado")
    return registro


# ---------------------------------------------------------------- rotas

@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: dict = Body(...)):
    texto = corpo.get("texto")
    if not isinstance(texto, str) or not texto.strip():
        raise HTTPException(status_code=422, detail="campo 'texto' obrigatório")
    async with _trava:
        pedido_id = uuid.uuid4().hex
        repositorio.criar(pedido_id, texto)
        auditoria.registrar(pedido_id, "pedido_recebido", {"texto": texto})
        await _sessoes.create_session(app_name=NOME_APP, user_id=USUARIO, session_id=pedido_id,
                                      state={"pedido_id": pedido_id, "texto": texto})
        await _executar(pedido_id, types.Content(role="user", parts=[types.Part(text=texto)]))
        return _resposta(pedido_id, 201)


@app.post("/pedidos/{pedido_id}/respostas")
async def responder(pedido_id: str, corpo: dict = Body(...)):
    _exigir_pedido(pedido_id)
    async with _trava:
        registro = repositorio.obter(pedido_id)
        pendencia = registro["pendencia"]
        if not pendencia or pendencia["id"] != corpo.get("pendencia_id"):
            raise HTTPException(status_code=409, detail="não existe pendência com esse id nesse pedido")

        resposta = corpo.get("resposta")
        if pendencia["tipo"] == "aprovacao":
            if not isinstance(resposta, dict) or not isinstance(resposta.get("aprovado"), bool):
                raise HTTPException(status_code=422, detail='resposta deve ser {"aprovado": true|false}')
            resposta = {"aprovado": resposta["aprovado"]}
            auditoria.registrar(pedido_id, "decisao_do_gestor",
                                {"pendencia_id": pendencia["id"], "gestor": pendencia.get("gestor"), **resposta})
        else:
            if not isinstance(resposta, dict) or not isinstance(resposta.get("texto"), str) \
                    or not resposta["texto"].strip():
                raise HTTPException(status_code=422, detail='resposta deve ser {"texto": "..."}')
            resposta = {"texto": resposta["texto"]}
            auditoria.registrar(pedido_id, "resposta_do_rh",
                                {"pendencia_id": pendencia["id"], "pergunta": pendencia["mensagem"], **resposta})

        # Consome a pendência ANTES de retomar: a mesma resposta repetida cai no 409.
        repositorio.atualizar(pedido_id, situacao="em_andamento", pendencia=None)
        mensagem = types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            id=pendencia["id"], name="adk_request_input", response=resposta))])
        await _executar(pedido_id, mensagem)
        return _resposta(pedido_id)


@app.get("/pedidos/{pedido_id}")
async def consultar(pedido_id: str):
    _exigir_pedido(pedido_id)
    async with _trava:  # espera a execução em curso: nunca expõe um estado intermediário
        return _resposta(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def trilha(pedido_id: str):
    _exigir_pedido(pedido_id)
    return auditoria.listar(pedido_id)
