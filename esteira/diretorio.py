"""Cliente do diretório da Nimbus, consultado exclusivamente pelo servidor MCP.

O diretório nunca é lido do arquivo em `dados/`: toda consulta passa pelas
ferramentas MCP (listar_times, consultar_time, listar_cargos,
consultar_colaborador), que deixam evidência em var/diretorio-consultas.log.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from esteira import config

log = logging.getLogger("esteira.diretorio")


class DiretorioIndisponivel(Exception):
    """O servidor MCP do diretório não respondeu."""


async def _chamar(ferramenta: str, tentativas: int = 3, **argumentos: Any) -> dict[str, Any]:
    ultimo: Exception | None = None
    for tentativa in range(1, tentativas + 1):
        try:
            async with streamable_http_client(config.DIRETORIO_URL) as (leitura, escrita, _):
                async with ClientSession(leitura, escrita) as sessao:
                    await sessao.initialize()
                    resultado = await sessao.call_tool(ferramenta, argumentos)
            if resultado.isError:
                raise DiretorioIndisponivel(f"{ferramenta}: {resultado.content}")
            dados = resultado.structuredContent
            if dados is None:
                dados = json.loads(resultado.content[0].text)
            if set(dados) == {"result"} and isinstance(dados["result"], dict):
                dados = dados["result"]
            log.info("MCP %s %s -> %s", ferramenta, argumentos, json.dumps(dados, ensure_ascii=False)[:200])
            return dados
        except Exception as exc:  # noqa: BLE001 - qualquer falha de transporte é retentada
            ultimo = exc
            log.warning("MCP %s falhou (tentativa %d): %s", ferramenta, tentativa, exc)
            await asyncio.sleep(0.5 * tentativa)
    raise DiretorioIndisponivel(f"{ferramenta}: {ultimo}")


async def listar_times() -> list[dict[str, Any]]:
    return (await _chamar("listar_times"))["times"]


async def consultar_time(nome_ou_id: str) -> dict[str, Any] | None:
    dados = await _chamar("consultar_time", nome_ou_id=nome_ou_id)
    return dados if dados.get("encontrado") else None


async def listar_cargos() -> dict[str, Any]:
    """Devolve {"cargos": [{id, nome}], "niveis": [...]}."""
    return await _chamar("listar_cargos")


async def consultar_colaborador(nome_ou_email: str) -> dict[str, Any] | None:
    dados = await _chamar("consultar_colaborador", nome_ou_email=nome_ou_email)
    return dados if dados.get("encontrado") else None
