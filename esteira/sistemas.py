"""Cliente dos quatro sistemas da Nimbus com retentativa e garantia de efeito único.

Cada acesso é criado ou removido exatamente uma vez, mesmo com 503 (sem efeito)
e 504 (efeito aplicado, resposta perdida):
- e-mail: o 409 numa retentativa confirma que a conta existe;
- GitHub: o PUT é idempotente por natureza;
- chat: consulta antes de cada tentativa e usa Idempotency-Key determinística;
- nuvem: sem idempotência no servidor, então consulta antes de cada tentativa.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

from esteira import config

logger = logging.getLogger("esteira.sistemas")

Registrador = Callable[[dict], None]

SISTEMAS = ("email", "github", "chat", "nuvem")
TIMEOUT_HTTP = 30.0


class FalhaSistema(Exception):
    """O sistema não concluiu a operação depois de esgotar as tentativas."""

    def __init__(self, sistema: str, recurso: str, ultimo_erro: str) -> None:
        self.sistema = sistema
        self.recurso = recurso
        self.ultimo_erro = ultimo_erro
        super().__init__(f"{sistema}/{recurso}: {ultimo_erro}")


def _seg(valor: str) -> str:
    """Escapa um segmento de caminho da URL."""
    return quote(valor, safe="@")


def _item(sistema: str, recurso: str, resultado: str) -> dict:
    return {"sistema": sistema, "recurso": recurso, "resultado": resultado}


# Decide o resultado de uma escrita a partir da resposta e do número da tentativa.
Interpretar = Callable[[httpx.Response, int], str]
# Verificação executada antes de cada tentativa; devolve um resultado para encerrar.
Verificar = Callable[[int], Awaitable[str | None]]


RODADAS_NUVEM = 30  # rodadas de consulta+remoção; cada DELETE já insiste até concluir
_TRAVAS: dict[tuple[str, str, str], asyncio.Lock] = {}


class ClienteSistemas:
    def __init__(
        self,
        base_url: str = config.SISTEMAS_URL,
        registrar: Registrador | None = None,
        tentativas_criacao: int | None = 30,
        tentativas_revogacao: int | None = None,
        espera_inicial: float = 0.3,
        espera_maxima: float = 3.0,
        prazo_sem_limite: float = 900.0,
    ) -> None:
        """tentativas=None: repete até concluir (o desligamento "insiste até concluir"),
        com uma proteção de prazo total de `prazo_sem_limite` segundos por operação."""
        self.base_url = base_url.rstrip("/")
        self.registrar = registrar
        self.tentativas_criacao = tentativas_criacao
        self.tentativas_revogacao = tentativas_revogacao
        self.espera_inicial = espera_inicial
        self.espera_maxima = espera_maxima
        self.prazo_sem_limite = prazo_sem_limite
        self._http: httpx.AsyncClient | None = None

    async def __aenter__(self) -> ClienteSistemas:
        self._http = httpx.AsyncClient(base_url=self.base_url, timeout=TIMEOUT_HTTP)
        return self

    async def __aexit__(self, *_: Any) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # Infraestrutura

    def _espera(self, tentativa: int) -> float:
        return min(self.espera_inicial * 2 ** (tentativa - 1), self.espera_maxima)

    def _emitir(self, evento: dict) -> None:
        nivel = logging.WARNING if evento["resultado"] in ("falha_temporaria", "erro") else logging.INFO
        logger.log(
            nivel,
            "%s %s %s %s tentativa=%s status=%s resultado=%s erro=%s (%d ms)",
            evento["sistema"], evento["operacao"], evento["metodo"], evento["caminho"],
            evento["tentativa"], evento["status"], evento["resultado"], evento["erro"], evento["duracao_ms"],
        )
        if self.registrar is not None:
            try:
                self.registrar(evento)
            except Exception:  # o registro nunca derruba a operação
                logger.exception("falha no callback de registro")

    async def _enviar(
        self, metodo: str, caminho: str, **kwargs: Any
    ) -> tuple[httpx.Response | None, str | None, int]:
        """Faz uma requisição; devolve (resposta, erro de transporte, duração em ms)."""
        if self._http is None:
            raise RuntimeError("use ClienteSistemas dentro de 'async with'")
        inicio = time.perf_counter()
        try:
            resposta = await self._http.request(metodo, caminho, **kwargs)
            erro = None
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            resposta, erro = None, f"{type(exc).__name__}: {exc}"
        return resposta, erro, int((time.perf_counter() - inicio) * 1000)

    async def _tentar(
        self,
        *,
        sistema: str,
        operacao: str,
        metodo: str,
        caminho: str,
        recurso: str,
        tentativas: int | None,
        interpretar: Interpretar,
        verificar: Verificar | None = None,
        **kwargs: Any,
    ) -> str:
        """Laço de retentativa com backoff exponencial; devolve o resultado interpretado."""
        ultimo_erro = "nenhuma tentativa"
        prazo = time.monotonic() + self.prazo_sem_limite
        contador = itertools.count(1) if tentativas is None else range(1, tentativas + 1)
        tentativa = 0
        for tentativa in contador:
            if verificar is not None:
                pronto = await verificar(tentativa)
                if pronto is not None:
                    return pronto
            resposta, erro, duracao = await self._enviar(metodo, caminho, **kwargs)
            status = resposta.status_code if resposta is not None else None
            evento = {
                "sistema": sistema, "operacao": operacao, "metodo": metodo, "caminho": caminho,
                "recurso": recurso, "tentativa": tentativa, "status": status,
                "resultado": "falha_temporaria", "erro": erro, "duracao_ms": duracao,
            }
            if resposta is not None and resposta.status_code >= 500:
                evento["erro"] = f"HTTP {resposta.status_code}: {resposta.text[:200]}"
            elif resposta is not None:
                try:
                    resultado = interpretar(resposta, tentativa)
                except FalhaSistema as exc:
                    evento["resultado"], evento["erro"] = "erro", exc.ultimo_erro
                    self._emitir(evento)
                    raise
                evento["resultado"] = resultado
                self._emitir(evento)
                return resultado
            ultimo_erro = evento["erro"] or "erro desconhecido"
            self._emitir(evento)
            if tentativas is None and time.monotonic() >= prazo:
                break
            if tentativas is None or tentativa < tentativas:
                await asyncio.sleep(self._espera(tentativa))
        raise FalhaSistema(sistema, recurso, f"{ultimo_erro} (após {tentativa} tentativas)")

    async def _consultar(
        self, sistema: str, caminho: str, recurso: str, tentativas: int | None, params: dict | None = None
    ) -> dict:
        """GET com retentativa; devolve o JSON da resposta."""
        dados: dict = {}

        def interpretar(resposta: httpx.Response, _: int) -> str:
            if resposta.status_code != 200:
                raise FalhaSistema(sistema, recurso, f"consulta inesperada HTTP {resposta.status_code}")
            dados.update(resposta.json())
            return "consulta"

        await self._tentar(
            sistema=sistema, operacao="consultar", metodo="GET", caminho=caminho, recurso=recurso,
            tentativas=tentativas, interpretar=interpretar, params=params,
        )
        return dados

    @staticmethod
    def _inesperado(sistema: str, recurso: str, resposta: httpx.Response) -> FalhaSistema:
        return FalhaSistema(sistema, recurso, f"resposta inesperada HTTP {resposta.status_code}: {resposta.text[:200]}")

    # Consultas de estado

    async def _membros_chat(self, canal: str, email: str, tentativas: int | None) -> list[dict]:
        dados = await self._consultar("chat", f"/chat/canais/{_seg(canal)}/membros", canal, tentativas)
        return [r for r in dados.get("registros", []) if r.get("email") == email]

    async def _atribuicoes_nuvem(self, email: str, tentativas: int | None, recurso: str = "*") -> list[dict]:
        dados = await self._consultar("nuvem", "/nuvem/papeis", recurso, tentativas, params={"email": email})
        return [a for a in dados.get("atribuicoes", []) if a.get("email") == email]

    # Criação

    async def garantir(self, sistema: str, recurso: str, email: str) -> dict:
        """Garante que o acesso existe exatamente uma vez."""
        # Serializa tentativas concorrentes do mesmo acesso: a pré-checagem GET -> POST
        # da nuvem não é atômica, então duas tarefas paralelas não podem intercalar.
        async with _TRAVAS.setdefault((sistema, email, recurso), asyncio.Lock()):
            return await self._garantir_sem_trava(sistema, recurso, email)

    async def _garantir_sem_trava(self, sistema: str, recurso: str, email: str) -> dict:
        if sistema == "email":
            resultado = await self._garantir_email(email)
            recurso = "conta"
        elif sistema == "github":
            resultado = await self._garantir_github(recurso, email)
        elif sistema == "chat":
            resultado = await self._garantir_chat(recurso, email)
        elif sistema == "nuvem":
            resultado = await self._garantir_nuvem(recurso, email)
        else:
            raise ValueError(f"sistema desconhecido: {sistema}")
        return _item(sistema, recurso, resultado)

    async def provisionar(self, sistema: str, recursos: list[str], email: str) -> list[dict]:
        """Garante os recursos de um sistema, em sequência e na ordem dada."""
        return [await self.garantir(sistema, recurso, email) for recurso in recursos]

    async def _garantir_email(self, email: str) -> str:
        async def verificar(tentativa: int) -> str | None:
            dados = await self._consultar("email", "/email/contas", "conta", self.tentativas_criacao)
            if email in dados.get("contas", []):
                return "ja_existia" if tentativa == 1 else "criado"
            return None

        def interpretar(resposta: httpx.Response, tentativa: int) -> str:
            if resposta.status_code == 201:
                return "criado"
            if resposta.status_code == 409:  # após um 504 nosso, a conta foi criada por nós
                return "ja_existia" if tentativa == 1 else "criado"
            raise self._inesperado("email", "conta", resposta)

        return await self._tentar(
            sistema="email", operacao="criar_conta", metodo="POST", caminho="/email/contas", recurso="conta",
            tentativas=self.tentativas_criacao, interpretar=interpretar, verificar=verificar,
            json={"email": email},
        )

    async def _garantir_github(self, time_: str, email: str) -> str:
        async def verificar(tentativa: int) -> str | None:
            dados = await self._consultar(
                "github", f"/github/times/{_seg(time_)}/membros", time_, self.tentativas_criacao)
            if email in dados.get("membros", []):
                return "ja_existia" if tentativa == 1 else "criado"
            return None

        def interpretar(resposta: httpx.Response, tentativa: int) -> str:
            if resposta.status_code == 200:
                ja_era = resposta.json().get("ja_era_membro") and tentativa == 1
                return "ja_existia" if ja_era else "criado"
            raise self._inesperado("github", time_, resposta)

        return await self._tentar(
            sistema="github", operacao="adicionar_membro", metodo="PUT",
            caminho=f"/github/times/{_seg(time_)}/membros/{_seg(email)}", recurso=time_,
            tentativas=self.tentativas_criacao, interpretar=interpretar, verificar=verificar,
        )

    async def _garantir_chat(self, canal: str, email: str) -> str:
        tentativas = self.tentativas_criacao

        async def verificar(tentativa: int) -> str | None:
            if await self._membros_chat(canal, email, tentativas):
                return "ja_existia" if tentativa == 1 else "criado"
            return None

        def interpretar(resposta: httpx.Response, tentativa: int) -> str:
            if resposta.status_code == 201:
                return "criado"
            if resposta.status_code == 200:
                return "ja_existia" if tentativa == 1 else "criado"
            raise self._inesperado("chat", canal, resposta)

        return await self._tentar(
            sistema="chat", operacao="adicionar_membro", metodo="POST",
            caminho=f"/chat/canais/{_seg(canal)}/membros", recurso=canal,
            tentativas=tentativas, interpretar=interpretar, verificar=verificar,
            json={"email": email}, headers={"Idempotency-Key": f"esteira:{email}:{canal}"},
        )

    async def _garantir_nuvem(self, papel: str, email: str) -> str:
        tentativas = self.tentativas_criacao

        async def verificar(tentativa: int) -> str | None:
            atribuicoes = await self._atribuicoes_nuvem(email, tentativas, papel)
            if any(a.get("papel") == papel for a in atribuicoes):
                return "ja_existia" if tentativa == 1 else "criado"
            return None

        def interpretar(resposta: httpx.Response, _: int) -> str:
            if resposta.status_code == 201:
                return "criado"
            raise self._inesperado("nuvem", papel, resposta)

        return await self._tentar(
            sistema="nuvem", operacao="atribuir_papel", metodo="POST", caminho="/nuvem/papeis",
            recurso=papel, tentativas=tentativas, interpretar=interpretar, verificar=verificar,
            json={"email": email, "papel": papel},
        )

    async def conta_existe(self, email: str) -> bool:
        """A conta de e-mail já existe? (usada para detectar homônimos antes de criar)."""
        dados = await self._consultar("email", "/email/contas", "conta", self.tentativas_criacao)
        return email in dados.get("contas", [])

    # Revogação

    async def revogar_email(self, email: str) -> list[dict]:
        tentativas = self.tentativas_revogacao
        dados = await self._consultar("email", "/email/contas", "conta", tentativas)
        if email not in dados.get("contas", []):
            return [_item("email", "conta", "nao_encontrado")]

        def interpretar(resposta: httpx.Response, tentativa: int) -> str:
            if resposta.status_code == 204:
                return "removido"
            if resposta.status_code == 404:  # após um 504 a conta já tinha sido removida
                return "removido" if tentativa > 1 else "nao_encontrado"
            raise self._inesperado("email", "conta", resposta)

        resultado = await self._tentar(
            sistema="email", operacao="remover_conta", metodo="DELETE",
            caminho=f"/email/contas/{_seg(email)}", recurso="conta",
            tentativas=tentativas, interpretar=interpretar,
        )
        return [_item("email", "conta", resultado)]

    async def revogar_github(self, email: str, times: list[str]) -> list[dict]:
        tentativas = self.tentativas_revogacao
        itens = []
        for time_ in times:
            dados = await self._consultar("github", f"/github/times/{_seg(time_)}/membros", time_, tentativas)
            if email not in dados.get("membros", []):
                itens.append(_item("github", time_, "nao_encontrado"))
                continue

            def interpretar(resposta: httpx.Response, _: int, time_: str = time_) -> str:
                if resposta.status_code == 204:
                    return "removido"
                raise self._inesperado("github", time_, resposta)

            resultado = await self._tentar(
                sistema="github", operacao="remover_membro", metodo="DELETE",
                caminho=f"/github/times/{_seg(time_)}/membros/{_seg(email)}", recurso=time_,
                tentativas=tentativas, interpretar=interpretar,
            )
            itens.append(_item("github", time_, resultado))
        return itens

    async def revogar_chat(self, email: str, canais: list[str]) -> list[dict]:
        tentativas = self.tentativas_revogacao
        itens = []
        for canal in canais:
            if not await self._membros_chat(canal, email, tentativas):
                itens.append(_item("chat", canal, "nao_encontrado"))
                continue

            def interpretar(resposta: httpx.Response, _: int, canal: str = canal) -> str:
                if resposta.status_code == 204:
                    return "removido"
                raise self._inesperado("chat", canal, resposta)

            resultado = await self._tentar(
                sistema="chat", operacao="remover_membro", metodo="DELETE",
                caminho=f"/chat/canais/{_seg(canal)}/membros/{_seg(email)}", recurso=canal,
                tentativas=tentativas, interpretar=interpretar,
            )
            itens.append(_item("chat", canal, resultado))
        return itens

    async def revogar_nuvem(self, email: str) -> list[dict]:
        """Remove todas as atribuições da pessoa, repetindo a consulta até não sobrar nenhuma."""
        tentativas = self.tentativas_revogacao
        removidos: dict[str, str] = {}
        for _ in range(RODADAS_NUVEM):
            atribuicoes = await self._atribuicoes_nuvem(email, tentativas)
            if not atribuicoes:
                return [_item("nuvem", papel, resultado) for papel, resultado in removidos.items()]
            for atribuicao in atribuicoes:
                papel, id_ = atribuicao["papel"], atribuicao["id"]

                def interpretar(resposta: httpx.Response, _: int, papel: str = papel) -> str:
                    if resposta.status_code in (204, 404):  # 404: já removida (ex.: após 504)
                        return "removido"
                    raise self._inesperado("nuvem", papel, resposta)

                removidos[papel] = await self._tentar(
                    sistema="nuvem", operacao="remover_atribuicao", metodo="DELETE",
                    caminho=f"/nuvem/papeis/{_seg(id_)}", recurso=papel,
                    tentativas=tentativas, interpretar=interpretar,
                )
        if not await self._atribuicoes_nuvem(email, tentativas):
            return [_item("nuvem", papel, resultado) for papel, resultado in removidos.items()]
        raise FalhaSistema("nuvem", "*", "atribuições continuam aparecendo após várias rodadas de remoção")
