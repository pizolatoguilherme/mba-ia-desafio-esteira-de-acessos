"""Grafo do workflow (Google ADK 2): interpretar -> validar -> política -> sistemas em paralelo.

    START -> carregar_diretorio -> montar_contexto -> interpretar (agente) -> validar
    validar --incompleto--> perguntar_rh (RequestInput) -> registrar_resposta -> montar_contexto
    validar --reextrair--> montar_contexto            (saída vazia do modelo, até 2 vezes)
    validar --admissao--> planejar_admissao
        -> (provisionar_email | provisionar_github | provisionar_chat | provisionar_nuvem
            | aprovacao_gestor -> provisionar_sensiveis) -> juncao_admissao -> concluir
    validar --desligamento--> planejar_desligamento
        -> (revogar_email | revogar_github | revogar_chat | revogar_nuvem) -> juncao_desligamento -> concluir

O modelo só aparece no nó `interpretar`. Quem decide os acessos é `planejar_admissao`
(política em código); quem garante "uma vez só" é `esteira/sistemas.py`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from google.adk import Event, Workflow
from google.adk.events import RequestInput
from google.adk.workflow import FunctionNode, JoinNode, RetryConfig

from esteira import auditoria, interpretacao, politica, repositorio
from esteira.agente import criar_agente
from esteira.sistemas import ClienteSistemas, FalhaSistema

MAX_REEXTRACOES = 2

# Segunda camada de retentativa: se o cliente esgotar as tentativas, o nó inteiro roda
# de novo. É seguro porque toda escrita é precedida de conferência (check-before-write).
RETENTATIVA_SISTEMAS = RetryConfig(max_attempts=4, initial_delay=2.0, max_delay=10.0, exceptions=[FalhaSistema])


def _cliente(pedido_id: str) -> ClienteSistemas:
    return ClienteSistemas(registrar=lambda ev: auditoria.registrar(pedido_id, "chamada_sistema", ev))


def _como_dict(valor: Any) -> dict[str, Any] | None:
    if valor is None:
        return None
    if hasattr(valor, "model_dump"):
        return valor.model_dump()
    return dict(valor) if isinstance(valor, dict) else None


# ---------------------------------------------------------------- leitura do pedido

async def carregar_diretorio(pedido_id: str) -> Event:
    """Busca no diretório (MCP) os times, cargos e níveis válidos."""
    catalogo = await interpretacao.carregar_catalogo()
    auditoria.registrar(pedido_id, "diretorio_consultado", {"catalogo": catalogo})
    return Event(state={"catalogo": catalogo, "conversa": [], "reextracoes": 0})


def montar_contexto(texto: str, catalogo: dict, conversa: list | None = None) -> str:
    """Entrada do agente: catálogo + pedido + perguntas/respostas do RH."""
    return interpretacao.montar_mensagem(texto, conversa or [], catalogo)


async def validar(node_input: Any, pedido_id: str, catalogo: dict, texto: str,
                  conversa: list | None = None, reextracoes: int = 0) -> Event:
    """Confere a extração no diretório (MCP). Falta ou valor inexistente => pergunta ao RH."""
    extraido = _como_dict(node_input)
    if not extraido and reextracoes < MAX_REEXTRACOES:
        auditoria.registrar(pedido_id, "extracao_vazia", {"tentativa": reextracoes + 1})
        return Event(route="reextrair", state={"reextracoes": reextracoes + 1})

    v = await interpretacao.validar(extraido, catalogo, interpretacao.base_textual(texto, conversa))
    auditoria.registrar(pedido_id, "pedido_estruturado", {
        "extraido_pelo_agente": extraido,
        "completo": v.completo,
        "pedido": v.pedido or None,
        "email": v.email,
        "problemas": v.problemas,
    })
    if not v.completo:
        return Event(route="incompleto", output={"mensagem": v.mensagem},
                     state={"ultima_pergunta": v.mensagem, "reextracoes": 0})

    email = v.email
    if v.pedido["tipo"] == "admissao":
        resolucao = await _resolver_homonimo(pedido_id, v.pedido["pessoa"], email, conversa)
        if isinstance(resolucao, Event):
            return resolucao
        email = resolucao

    repositorio.atualizar(pedido_id, pedido=v.pedido)
    estado = {"pedido": v.pedido, "email": email, "gestor": v.gestor}
    return Event(route=v.pedido["tipo"], output=estado, state=estado)


async def _resolver_homonimo(pedido_id: str, pessoa: str, email: str, conversa: list | None) -> str | Event:
    """Homônimo: a regra do e-mail daria um endereço que já é de outra pessoa.

    Nada é criado na conta alheia: o fluxo pergunta ao RH, que informa o e-mail a usar
    ou cancela. Consulta só o estado ao vivo (diretório via MCP + sistema de e-mail).
    """
    async with _cliente(pedido_id) as cliente:
        dono = await interpretacao.dono_do_email(email, await cliente.conta_existe(email))
        if not dono:
            return email
        auditoria.registrar(pedido_id, "colisao_de_email", {"email": email, "dono": dono})
        if interpretacao.rh_cancelou(conversa):
            auditoria.registrar(pedido_id, "pedido_cancelado_pelo_rh", {"motivo": "mesma pessoa", "email": email})
            return Event(route="cancelado", output={"cancelado": True})
        alternativo = interpretacao.email_do_rh(conversa)
        if alternativo and alternativo != email:
            dono_alt = await interpretacao.dono_do_email(alternativo, await cliente.conta_existe(alternativo))
            if not dono_alt:
                auditoria.registrar(pedido_id, "email_definido_pelo_rh",
                                    {"email_da_regra": email, "email_usado": alternativo})
                return alternativo
            email, dono = alternativo, dono_alt
    mensagem = interpretacao.mensagem_colisao(pessoa, email, dono)
    return Event(route="incompleto", output={"mensagem": mensagem},
                 state={"ultima_pergunta": mensagem, "reextracoes": 0})


def perguntar_rh(node_input: dict):
    """Pausa o fluxo até o RH responder; nada é criado antes disso."""
    yield RequestInput(
        message=node_input["mensagem"],
        payload={"tipo": "dado_faltante", "mensagem": node_input["mensagem"]},
    )


def registrar_resposta(node_input: Any, ultima_pergunta: str, conversa: list | None = None) -> Event:
    resposta = node_input.get("texto") if isinstance(node_input, dict) else str(node_input)
    conversa = [*(conversa or []), {"pergunta": ultima_pergunta, "resposta": resposta}]
    return Event(state={"conversa": conversa})


# ---------------------------------------------------------------- admissão

def planejar_admissao(pedido_id: str, pedido: dict, email: str, gestor: dict) -> Event:
    """Garantia 1: a lista de acessos sai da política, em código, a partir de time e nível."""
    acessos = politica.calcular_acessos(pedido["time"], pedido["nivel"])
    normais, sensiveis = politica.separar(acessos)
    grupos = politica.por_sistema(normais)
    plano = {
        "email": email,
        "normais": {s: [a.recurso for a in itens] for s, itens in grupos.items()},
        "sensiveis": [a.as_dict() for a in sensiveis],
        "gestor": gestor,
    }
    auditoria.registrar(pedido_id, "plano_de_acessos", {
        "time": pedido["time"], "nivel": pedido["nivel"],
        "normais": plano["normais"], "sensiveis": plano["sensiveis"],
    })
    return Event(output=plano, state={"plano": plano})


async def _provisionar(sistema: str, plano: dict, pedido_id: str) -> list[dict]:
    recursos = plano["normais"].get(sistema, [])
    if not recursos:
        return []
    async with _cliente(pedido_id) as cliente:
        itens = await cliente.provisionar(sistema, recursos, plano["email"])
    for item in itens:
        repositorio.adicionar_acesso(pedido_id, "criados", item)
    return itens


async def provisionar_email(node_input: dict, pedido_id: str) -> list[dict]:
    return await _provisionar("email", node_input, pedido_id)


async def provisionar_github(node_input: dict, pedido_id: str) -> list[dict]:
    return await _provisionar("github", node_input, pedido_id)


async def provisionar_chat(node_input: dict, pedido_id: str) -> list[dict]:
    return await _provisionar("chat", node_input, pedido_id)


async def provisionar_nuvem(node_input: dict, pedido_id: str) -> list[dict]:
    return await _provisionar("nuvem", node_input, pedido_id)


def aprovacao_gestor(node_input: dict):
    """Garantia 2: sensíveis esperam o gestor do time. Só este ramo pausa; os irmãos seguem."""
    if not node_input["sensiveis"]:
        yield {"necessaria": False}
        return
    gestor = node_input["gestor"]
    recursos = ", ".join(f"{s['sistema']}:{s['recurso']}" for s in node_input["sensiveis"])
    yield RequestInput(
        message=f"{gestor['nome']}, você aprova os acessos sensíveis ({recursos}) para {node_input['email']}?",
        payload={"tipo": "aprovacao", "gestor": gestor, "acessos_sensiveis": node_input["sensiveis"]},
    )


async def provisionar_sensiveis(node_input: Any, pedido_id: str, plano: dict) -> dict:
    """Cria os sensíveis só com aprovação explícita; recusa termina sem eles e sem erro."""
    decisao = _como_dict(node_input) or {}
    if decisao.get("necessaria") is False:
        return {"sensiveis": "nenhum"}
    aprovado = decisao.get("aprovado") is True
    auditoria.registrar(pedido_id, "decisao_aplicada", {"aprovado": aprovado, "gestor": plano["gestor"]})
    if not aprovado:
        return {"sensiveis": "recusados"}
    grupos: dict[str, list[str]] = {}
    for s in plano["sensiveis"]:
        grupos.setdefault(s["sistema"], []).append(s["recurso"])
    async with _cliente(pedido_id) as cliente:
        resultados = await asyncio.gather(
            *(cliente.provisionar(sistema, recursos, plano["email"]) for sistema, recursos in grupos.items()))
    for itens in resultados:
        for item in itens:
            repositorio.adicionar_acesso(pedido_id, "criados", {**item, "sensivel": True})
    return {"sensiveis": "criados"}


# ---------------------------------------------------------------- desligamento

def planejar_desligamento(pedido_id: str, email: str) -> dict:
    """Garantia 5: varre todos os times e canais que aparecem na política."""
    alvo = {"email": email, "times": politica.times_github_da_politica(), "canais": politica.canais_da_politica()}
    auditoria.registrar(pedido_id, "plano_de_revogacao", alvo)
    return alvo


async def _revogar(pedido_id: str, chamada) -> list[dict]:
    async with _cliente(pedido_id) as cliente:
        itens = await chamada(cliente)
    for item in itens:
        if item["resultado"] == "removido":
            repositorio.adicionar_acesso(pedido_id, "revogados", item)
    return itens


async def revogar_email(node_input: dict, pedido_id: str) -> list[dict]:
    return await _revogar(pedido_id, lambda c: c.revogar_email(node_input["email"]))


async def revogar_github(node_input: dict, pedido_id: str) -> list[dict]:
    return await _revogar(pedido_id, lambda c: c.revogar_github(node_input["email"], node_input["times"]))


async def revogar_chat(node_input: dict, pedido_id: str) -> list[dict]:
    return await _revogar(pedido_id, lambda c: c.revogar_chat(node_input["email"], node_input["canais"]))


async def revogar_nuvem(node_input: dict, pedido_id: str) -> list[dict]:
    return await _revogar(pedido_id, lambda c: c.revogar_nuvem(node_input["email"]))


# ---------------------------------------------------------------- fim

def concluir(node_input: Any, pedido_id: str) -> Event:
    auditoria.registrar(pedido_id, "ramos_concluidos", {"ramos": list((node_input or {}).keys())})
    return Event(output={"concluido": True}, state={"concluido": True})


def _sistema(func) -> FunctionNode:
    return FunctionNode(func=func, retry_config=RETENTATIVA_SISTEMAS)


def criar_workflow() -> Workflow:
    interpretar = criar_agente()
    n_validar = FunctionNode(func=validar)
    n_montar = FunctionNode(func=montar_contexto)
    n_perguntar = FunctionNode(func=perguntar_rh)
    n_registrar = FunctionNode(func=registrar_resposta)
    n_plan_adm = FunctionNode(func=planejar_admissao)
    n_plan_desl = FunctionNode(func=planejar_desligamento)
    n_aprovacao = FunctionNode(func=aprovacao_gestor)
    n_sensiveis = _sistema(provisionar_sensiveis)
    n_concluir = FunctionNode(func=concluir)
    juncao_adm = JoinNode(name="juncao_admissao")
    juncao_desl = JoinNode(name="juncao_desligamento")
    return Workflow(
        name="esteira_de_acessos",
        edges=[
            ("START", carregar_diretorio, n_montar, interpretar, n_validar),
            (n_validar, {
                "incompleto": n_perguntar,
                "reextrair": n_montar,
                "admissao": n_plan_adm,
                "desligamento": n_plan_desl,
                "cancelado": n_concluir,
            }),
            (n_perguntar, n_registrar, n_montar),
            # Garantia 4: os quatro sistemas em ramos paralelos + o ramo da aprovação.
            (n_plan_adm,
             (_sistema(provisionar_email), _sistema(provisionar_github),
              _sistema(provisionar_chat), _sistema(provisionar_nuvem), n_aprovacao),
             juncao_adm),
            (n_aprovacao, n_sensiveis, juncao_adm),
            (n_plan_desl,
             (_sistema(revogar_email), _sistema(revogar_github), _sistema(revogar_chat), _sistema(revogar_nuvem)),
             juncao_desl),
            (juncao_adm, n_concluir),
            (juncao_desl, n_concluir),
        ],
    )
