"""Agente que LÊ o pedido do RH e devolve um pedido estruturado (output_schema).

O agente só extrai o que está escrito. Ele não decide acesso nenhum: a lista de
acessos sai da política em código (esteira/politica.py) e a conferência dos
valores contra o diretório é feita em código, pelo MCP (esteira/interpretacao.py).
"""

from __future__ import annotations

from typing import Literal

from google.adk.agents import LlmAgent
from google.adk.models import Gemini
from google.genai import types
from pydantic import BaseModel, Field

from esteira import config


class PedidoExtraido(BaseModel):
    """Saída estruturada do agente. Campos ausentes no texto ficam null."""

    tipo: Literal["admissao", "desligamento"] | None = Field(
        None, description="admissao ou desligamento; null se o texto não deixar claro")
    pessoa: str | None = Field(None, description="Nome completo da pessoa, como escrito no texto")
    time_mencionado: str | None = Field(None, description="Time exatamente como escrito pelo RH; null se não citado")
    time: str | None = Field(None, description="id do time no catálogo que corresponde ao mencionado; null se não citado ou sem correspondência")
    cargo_mencionado: str | None = Field(None, description="Cargo exatamente como escrito; null se não citado")
    cargo: str | None = Field(None, description="id do cargo no catálogo; null se não citado ou sem correspondência")
    nivel_mencionado: str | None = Field(None, description="Nível exatamente como escrito; null se não citado")
    nivel: str | None = Field(None, description="id do nível no catálogo; null se não citado ou sem correspondência")


# Sem chaves no texto: a instrução não usa templating de state do ADK.
INSTRUCAO = """Você lê pedidos do RH da Nimbus, escritos em português, e extrai os dados em JSON.
A mensagem traz o CATÁLOGO do diretório (times, cargos e níveis válidos), o PEDIDO original
e, quando houver, PERGUNTAS feitas ao RH com as RESPOSTAS. Considere tudo junto; uma resposta
do RH completa ou corrige o pedido.

Regras:
- tipo: admissao (entrada, contratação) ou desligamento (saída, último dia).
- pessoa: nome completo da pessoa que entra ou sai, como escrito.
- Para time, cargo e nível preencha o campo *_mencionado copiando literalmente o trecho que o RH
  escreveu (o código confere que ele aparece no texto) e o campo
  sem sufixo com o id do catálogo que corresponde a ele. Ignore gênero e flexão
  (engenheira = engenheiro, plena = pleno, sênior = senior, júnior = junior).
- Se o RH citou algo que não existe no catálogo, preencha *_mencionado e deixe o id null.
- Nunca deduza nem invente: se o dado não foi dito, os dois campos ficam null.
- No desligamento, time, cargo e nível ficam null.
- Datas de início ou de último dia não importam."""


def criar_agente() -> LlmAgent:
    return LlmAgent(
        name="interpretar",
        model=Gemini(
            model=config.MODELO,
            retry_options=types.HttpRetryOptions(attempts=4, initial_delay=2, max_delay=20),
        ),
        description="Extrai o pedido estruturado do texto livre do RH.",
        instruction=INSTRUCAO,
        include_contents="none",
        output_schema=PedidoExtraido,
        output_key="extraido",
        generate_content_config=types.GenerateContentConfig(temperature=0),
    )
