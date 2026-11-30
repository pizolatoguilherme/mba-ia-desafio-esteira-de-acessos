"""Regras de identidade: geração do e-mail corporativo."""

from __future__ import annotations

import re
import unicodedata

from esteira import config


def _normalizar(parte: str) -> str:
    """Minúsculas, sem acentos e só [a-z0-9]."""
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFKD", parte) if not unicodedata.combining(c)
    )
    return re.sub(r"[^a-z0-9]", "", sem_acento.lower())


def gerar_email(nome_completo: str) -> str:
    """Primeiro nome + último sobrenome: "Maria da Silva Conceição" -> maria.conceicao@<domínio>."""
    partes = [p for p in (_normalizar(x) for x in nome_completo.split()) if p]
    if len(partes) < 2:
        raise ValueError(f"nome precisa de nome e sobrenome: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@{config.DOMINIO_EMAIL}"
