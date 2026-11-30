"""Configuração da esteira: caminhos e variáveis do .env."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

POLITICA_PATH = RAIZ / "dados" / "politica.json"

VAR_DIR = RAIZ / "var"
VAR_DIR.mkdir(exist_ok=True)
DB_ESTEIRA = VAR_DIR / "esteira.db"
DB_SESSOES = VAR_DIR / "esteira-sessoes.db"

SISTEMAS_URL = os.getenv("NIMBUS_SISTEMAS_URL") or "http://localhost:8100"
DIRETORIO_URL = os.getenv("NIMBUS_DIRETORIO_URL") or "http://localhost:8765/mcp"
MODELO = os.getenv("ESTEIRA_MODELO") or "gemini-3.5-flash"

DOMINIO_EMAIL = "nimbus.dev"
