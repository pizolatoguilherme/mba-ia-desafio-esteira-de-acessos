"""Acesso ao SQLite da esteira (var/esteira.db), compartilhado por auditoria e repositório."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from esteira import config

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS trilha (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL,
    horario TEXT NOT NULL,
    etapa TEXT NOT NULL,
    detalhe TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trilha_pedido ON trilha(pedido_id);
CREATE TABLE IF NOT EXISTS pedidos (
    pedido_id TEXT PRIMARY KEY,
    texto TEXT NOT NULL,
    situacao TEXT NOT NULL,
    pendencia TEXT,
    pedido TEXT,
    acessos TEXT NOT NULL,
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
"""

_lock_init = threading.Lock()
_iniciados: set[str] = set()


def _caminho() -> Path:
    # Lido a cada chamada para permitir trocar config.DB_ESTEIRA (ex.: testes).
    return Path(config.DB_ESTEIRA)


def _iniciar(caminho: Path) -> None:
    chave = str(caminho.resolve())
    if chave in _iniciados:
        return
    with _lock_init:
        if chave in _iniciados:
            return
        caminho.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(caminho, timeout=30, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(_ESQUEMA)
        finally:
            con.close()
        _iniciados.add(chave)


@contextmanager
def conexao(imediata: bool = False) -> Iterator[sqlite3.Connection]:
    """Conexão nova por uso, dentro de uma transação (BEGIN IMMEDIATE se `imediata`).

    Commit ao sair sem erro; rollback em exceção.
    """
    caminho = _caminho()
    _iniciar(caminho)
    con = sqlite3.connect(caminho, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("BEGIN IMMEDIATE" if imediata else "BEGIN")
        try:
            yield con
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.execute("COMMIT")
    finally:
        con.close()
