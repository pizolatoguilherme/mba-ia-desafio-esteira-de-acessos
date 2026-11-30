"""Garantia 1: quem decide o acesso é a política (cálculo determinístico)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Literal

from esteira import config

Sistema = Literal["email", "github", "chat", "nuvem"]

SISTEMAS: tuple[Sistema, ...] = ("email", "github", "chat", "nuvem")
# Chave da política -> sistema correspondente.
CHAVE_SISTEMA: dict[str, Sistema] = {
    "times_github": "github",
    "canais": "chat",
    "papeis_nuvem": "nuvem",
}


@dataclass(frozen=True)
class Acesso:
    sistema: Sistema
    recurso: str  # email -> "conta"; github -> time; chat -> canal; nuvem -> papel
    sensivel: bool

    def as_dict(self) -> dict[str, Any]:
        return {"sistema": self.sistema, "recurso": self.recurso, "sensivel": self.sensivel}


def carregar_politica() -> dict[str, Any]:
    """Lê a política do disco a cada chamada (fonte única da verdade)."""
    with open(config.POLITICA_PATH, encoding="utf-8") as f:
        return json.load(f)


def _sem_repetir(itens: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(itens))


def calcular_acessos(time: str, nivel: str) -> list[Acesso]:
    """Aplica as camadas todos -> por_time -> por_nivel e marca os sensíveis."""
    politica = carregar_politica()
    por_time = politica.get("por_time", {})
    por_nivel = politica.get("por_nivel", {})
    if time not in por_time:
        raise ValueError(f"time desconhecido na política: {time!r}")
    if nivel not in por_nivel:
        raise ValueError(f"nível desconhecido na política: {nivel!r}")

    camadas = (politica.get("todos", {}), por_time[time], por_nivel[nivel])
    sensiveis = politica.get("sensiveis", {})

    acessos: list[Acesso] = []
    if any(c.get("email", False) for c in camadas):
        acessos.append(Acesso("email", "conta", False))
    for chave, sistema in CHAVE_SISTEMA.items():
        marcados = set(sensiveis.get(chave, []))
        for recurso in _sem_repetir(r for c in camadas for r in c.get(chave, [])):
            acessos.append(Acesso(sistema, recurso, recurso in marcados))
    return acessos


def separar(acessos: Iterable[Acesso]) -> tuple[list[Acesso], list[Acesso]]:
    """Divide em (normais, sensíveis), preservando a ordem."""
    normais: list[Acesso] = []
    sensiveis: list[Acesso] = []
    for a in acessos:
        (sensiveis if a.sensivel else normais).append(a)
    return normais, sensiveis


def por_sistema(acessos: Iterable[Acesso]) -> dict[Sistema, list[Acesso]]:
    """Agrupa por sistema; as 4 chaves estão sempre presentes."""
    grupos: dict[Sistema, list[Acesso]] = {s: [] for s in SISTEMAS}
    for a in acessos:
        grupos[a.sistema].append(a)
    return grupos


def _uniao(chave: str) -> list[str]:
    politica = carregar_politica()
    camadas: list[dict[str, Any]] = [politica.get("todos", {})]
    camadas += list(politica.get("por_time", {}).values())
    camadas += list(politica.get("por_nivel", {}).values())
    camadas.append(politica.get("sensiveis", {}))
    return _sem_repetir(r for c in camadas for r in c.get(chave, []))


def times_github_da_politica() -> list[str]:
    """Todos os times do GitHub citados na política (ordem de aparição)."""
    return _uniao("times_github")


def canais_da_politica() -> list[str]:
    """Todos os canais de chat citados na política (ordem de aparição)."""
    return _uniao("canais")
