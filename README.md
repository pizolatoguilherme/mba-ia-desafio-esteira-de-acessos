# Esteira de acessos da Nimbus

API em Python com **Google ADK 2** (`google-adk==2.15.1`) que transforma um pedido de admissão ou de desligamento, escrito pelo RH em texto livre, nos acessos exatos da política. Os acessos são criados nos quatro sistemas da Nimbus (e-mail, GitHub, chat e nuvem) uma única vez, em paralelo, e os sensíveis só depois da aprovação do gestor.

A divisão de responsabilidades é esta:

- **O modelo lê o pedido.** É o único ponto do fluxo em que um LLM é chamado: uma chamada por pedido e uma por resposta do RH.
- **A política decide o acesso.** O cálculo é feito em código, a partir de `dados/politica.json`.
- **O código garante que cada escrita aconteça uma vez só.** Ele confere o sistema antes de escrever, usa chaves de idempotência e repete a chamada quando o sistema falha.

```
esteira/
  api.py            contrato HTTP + Runner/App/DatabaseSessionService (retomada após reinício)
  workflow.py       grafo do ADK: rotas, ramos paralelos, junções, RequestInput
  agente.py         LlmAgent "interpretar" com output_schema (único uso do modelo)
  interpretacao.py  conferência determinística do pedido extraído, via MCP
  diretorio.py      cliente MCP do diretório (listar_times, consultar_time, listar_cargos, consultar_colaborador)
  politica.py       cálculo dos acessos a partir de dados/politica.json
  sistemas.py       cliente idempotente dos 4 sistemas, com retentativa
  auditoria.py      trilha por pedido (SQLite) + AuditoriaPlugin do ADK
  repositorio.py    estado de cada pedido (SQLite)
  identidade.py     regra do endereço de e-mail
  banco.py, config.py, __main__.py
scripts/validar_fluxo.py   reproduz os passos 1 a 11 do fluxo do avaliador
```

O código da solução não importa nada de `nimbus/` e não lê `dados/diretorio.json`. As pastas `dados/`, `nimbus/` e `testes/` estão idênticas às do repositório base.

---

## Arquitetura

### Grafo do workflow

```mermaid
flowchart TD
    START((START)) --> carregar_diretorio
    carregar_diretorio --> montar_contexto
    montar_contexto --> interpretar[["interpretar (LlmAgent + output_schema)"]]
    interpretar --> validar
    validar -- incompleto --> perguntar_rh{{"perguntar_rh (RequestInput)"}}
    perguntar_rh --> registrar_resposta --> montar_contexto
    validar -- reextrair --> montar_contexto
    validar -- admissao --> planejar_admissao
    validar -- desligamento --> planejar_desligamento
    validar -- cancelado --> concluir

    planejar_admissao --> provisionar_email & provisionar_github & provisionar_chat & provisionar_nuvem & aprovacao_gestor
    aprovacao_gestor{{"aprovacao_gestor (RequestInput)"}} --> provisionar_sensiveis
    provisionar_email & provisionar_github & provisionar_chat & provisionar_nuvem & aprovacao_gestor & provisionar_sensiveis --> juncao_admissao[/JoinNode juncao_admissao/]

    planejar_desligamento --> revogar_email & revogar_github & revogar_chat & revogar_nuvem
    revogar_email & revogar_github & revogar_chat & revogar_nuvem --> juncao_desligamento[/JoinNode juncao_desligamento/]

    juncao_admissao --> concluir
    juncao_desligamento --> concluir
```

O grafo é montado em [`esteira/workflow.py`](esteira/workflow.py#L255) (`criar_workflow`).

### Nós e o motivo de cada um

| Nó | Tipo | O que faz e por quê |
|---|---|---|
| `carregar_diretorio` | código | Chama `listar_times` e `listar_cargos` no **servidor MCP** e guarda o catálogo no state. O catálogo vai pronto no prompt, e por isso o agente não precisa de ferramentas: são menos chamadas ao modelo (custo e cota) e não há o problema de resposta vazia depois de uma chamada de ferramenta. |
| `montar_contexto` | código | Junta o catálogo, o texto do pedido e as perguntas e respostas trocadas com o RH. É a entrada do agente. |
| `interpretar` | **agente** (`LlmAgent`, [`agente.py`](esteira/agente.py#L53)) | Converte o texto livre em `PedidoExtraido` (`output_schema`), com o tipo do pedido, a pessoa e, para time, cargo e nível, tanto o texto que o RH usou quanto o id do catálogo. A instrução manda deixar `null` o que não foi dito. Usa `temperature=0`, `include_contents="none"` (só vê a entrada montada) e retentativa HTTP para erros 429/5xx. |
| `validar` | código ([`interpretacao.py`](esteira/interpretacao.py#L144)) | Confere cada valor **no diretório, pelo MCP** (`consultar_time`, `consultar_colaborador`) e no catálogo. Duas travas contra valor inventado: (1) pessoa, time, cargo e nível só são aceitos se a menção devolvida pelo agente **aparece no que o RH escreveu** (pedido + respostas, comparados sem acento e sem flexão: "engenheira" ≈ "engenheiro", "plena" ≈ "pleno"); se o modelo "chutar" um nível que o texto não diz, o código pergunta ao RH ([`base_textual`/`_dito`](esteira/interpretacao.py#L35)); (2) o id do time escolhido precisa corresponder ao time mencionado: "Jurídico" nunca vira "dados"; (3) cargo e nível são resolvidos **em código a partir do trecho que o RH escreveu** ([`_resolver`](esteira/interpretacao.py#L116)): se o modelo disser `pleno` para um texto que diz "sênior", vale `senior`, e a troca fica registrada em `correcoes` na trilha; um nível que não corresponde a nenhum do diretório gera pergunta ao RH. Gera o e-mail, confere homônimos (veja abaixo) e grava o pedido estruturado na trilha. Encaminha para `incompleto`, `reextrair` (quando o modelo devolve saída vazia, até 2 vezes), `admissao`, `desligamento` ou `cancelado` (o RH cancelou o pedido diante de um e-mail já em uso). |
| `perguntar_rh` | código + `RequestInput` | Pausa o fluxo com uma pendência do tipo `dado_faltante`. Nada é criado antes da resposta. |
| `registrar_resposta` | código | Acrescenta a pergunta e a resposta à conversa e volta para o agente. Esse laço se repete até os dados ficarem completos e válidos. |
| `planejar_admissao` | código | **Política em código:** `calcular_acessos(time, nivel)` separa os acessos normais dos sensíveis e agrupa por sistema. |
| `provisionar_email`, `provisionar_github`, `provisionar_chat`, `provisionar_nuvem` | código, **ramos paralelos** | Cada ramo atende um sistema com o cliente idempotente. Os quatro rodam ao mesmo tempo. Cada nó tem `RetryConfig` como segunda camada de retentativa. |
| `aprovacao_gestor` | código + `RequestInput` | Quinto ramo paralelo. Se o perfil tem acessos sensíveis, pausa com uma pendência do tipo `aprovacao` que identifica o gestor do time e os acessos. **Só este ramo pausa**: os quatro irmãos terminam antes de a API responder. |
| `provisionar_sensiveis` | código | Cria os sensíveis (GitHub e nuvem em paralelo) apenas com `{"aprovado": true}`. Com uma recusa, termina sem eles e sem erro. |
| `planejar_desligamento` | código | Monta o alvo da revogação: o e-mail confirmado no diretório, **todos** os times do GitHub e **todos** os canais citados na política. |
| `revogar_email`, `revogar_github`, `revogar_chat`, `revogar_nuvem` | código, **ramos paralelos** | Revogam tudo o que é da pessoa e insistem até concluir. Só tocam recursos do e-mail dela. |
| `juncao_admissao`, `juncao_desligamento` | `JoinNode` | O pedido só conclui quando todos os ramos terminam. |
| `concluir` | código | Marca `concluido` no state, que a API usa para fechar o pedido. |

### API, sessões e retomada

- [`esteira/api.py`](esteira/api.py#L37) cria `App(root_agent=workflow, plugins=[AuditoriaPlugin()])` e `Runner` com `DatabaseSessionService` (SQLite em `var/esteira-sessoes.db`). Cada pedido é uma sessão, com `session_id = pedido_id`.
- Uma chamada consome o `run_async` até o fim. Se sobra um `adk_request_input` sem resposta nos eventos da sessão ([`_pendencias_abertas`](esteira/api.py#L52)), o pedido fica `aguardando_resposta` e a pendência é o `interrupt_id` do ADK. Se o nó `concluir` rodou, o pedido fica `concluido`; qualquer outro caso vira `falhou`. O `GET /pedidos/{id}` espera a execução em curso terminar, então a `situacao` devolvida é sempre um dos três valores do contrato.
- Para responder uma pendência, a API envia `FunctionResponse(id=pendencia_id, name="adk_request_input", response=...)` para a mesma sessão. O ADK reconstrói o progresso a partir dos eventos persistidos: os nós já concluídos não rodam de novo, e só o ramo pausado continua. Isso funciona também depois de reiniciar a API, como o passo 7 comprova.
- O estado do pedido e a trilha ficam em `var/esteira.db`, gravados por [`repositorio.py`](esteira/repositorio.py) e [`auditoria.py`](esteira/auditoria.py).

### Escolha do modelo

Os modelos disponíveis foram listados com `models.list()` e medidos com uma chamada de extração cada:

| Modelo | Latência | Extração |
|---|---|---|
| `gemini-3.5-flash-lite` | ~1,0 s | correta |
| `gemini-3.5-flash` | ~3,8 s | correta |

O flash-lite foi usado no desenvolvimento e o flash na validação final, para não esgotar a cota de um só modelo. O modelo é configurado por `ESTEIRA_MODELO`. O fluxo completo do avaliador gasta **9 chamadas** ao modelo.

---

## Garantias

Em todas as cinco garantias o modelo entra apenas como leitor do texto. O que ele devolve é conferido no diretório e, a partir daí, só o código decide e executa.

### Garantia 1: quem decide acesso é a política

- **Cálculo em código:** [`esteira/politica.py` → `calcular_acessos`](esteira/politica.py#L42) lê `dados/politica.json` a cada chamada, soma as camadas `todos`, `por_time[time]` e `por_nivel[nivel]`, remove repetições e marca os sensíveis a partir do bloco `sensiveis`.
- **Ponto de uso no workflow:** [`esteira/workflow.py` → `planejar_admissao`](esteira/workflow.py#L131), o único lugar de onde sai a lista de acessos:
  ```python
  acessos = politica.calcular_acessos(pedido["time"], pedido["nivel"])
  normais, sensiveis = politica.separar(acessos)
  ```
- **Por que não depende do modelo:** o `PedidoExtraido` ([`agente.py`](esteira/agente.py#L20)) nem tem campo de acesso. O agente só devolve time, cargo e nível, e esses valores ainda passam por `validar`, que exige que tenham sido escritos pelo RH e que existam no diretório, antes de chegar à política. O id que o modelo escolhe também não decide: time e nível, que mudam o acesso, são conferidos contra o trecho escrito pelo RH ([`_conferir_time`](esteira/interpretacao.py#L86) e [`_resolver`](esteira/interpretacao.py#L116)). Se o modelo trocar "sênior" por `pleno`, o código usa `senior`, e a pessoa recebe `deploy-producao` mediante aprovação, como manda a política. Os ramos de provisionamento só recebem o `plano` produzido por esse nó de código.

### Garantia 2: nada sensível sem o gestor

- **Ramo paralelo de aprovação:** [`esteira/workflow.py` → `aprovacao_gestor`](esteira/workflow.py#L176). Ele faz `yield RequestInput(...)` com o payload `{"tipo": "aprovacao", "gestor": ..., "acessos_sensiveis": ...}`. O gestor vem do diretório, via MCP, em `validar`.
- **Os sensíveis nunca entram nos ramos normais:** `planejar_admissao` repassa a eles apenas os `normais`. [`provisionar_sensiveis`](esteira/workflow.py#L189) é o único nó que cria um acesso sensível, e só quando `decisao.get("aprovado") is True`. Com uma recusa, ele devolve `{"sensiveis": "recusados"}` e o pedido conclui normalmente.
- **Retomada e 409:** em [`esteira/api.py` → `responder`](esteira/api.py#L139), a pendência é conferida pelo id e consumida **antes** de retomar ([linha 163](esteira/api.py#L163)). Por isso a mesma resposta enviada de novo recebe 409 e não muda nada. A sessão e a pendência estão em SQLite, e a pendência sobrevive ao reinício.
- **Por que não depende do modelo:** a aprovação é uma resposta humana estruturada (`{"aprovado": bool}`), validada pela API. O modelo não participa dessa etapa.

### Garantia 3: cada acesso acontece uma vez só

O cliente fica em [`esteira/sistemas.py`](esteira/sistemas.py). O [`_tentar`](esteira/sistemas.py#L126) repete a chamada em 5xx, timeout e erro de conexão, com espera exponencial, e **antes de cada tentativa confere o estado real do sistema** (o `verificar`). A regra de cada sistema:

| Sistema | Como evita duplicar | Trecho |
|---|---|---|
| E-mail | Consulta `GET /email/contas` antes do POST. Um 409 numa nova tentativa (depois de um 504 que já gravou) é sucesso. | [`_garantir_email`](esteira/sistemas.py#L235) |
| GitHub | Consulta os membros antes do PUT; o PUT já é idempotente. | [`_garantir_github`](esteira/sistemas.py#L255) |
| Chat | Consulta os membros antes de cada tentativa e envia `Idempotency-Key: esteira:{email}:{canal}`, **a mesma em toda tentativa**. Depois de um 504 que gravou, a nova tentativa recebe 200 com o registro anterior. | [`_garantir_chat`](esteira/sistemas.py#L275) |
| Nuvem | Não tem chave de idempotência. Por isso faz `GET /nuvem/papeis?email=` **antes de todo POST** e só posta se o papel não existe. Isso cobre tanto o 503 (sem efeito) quanto o 504 (efeito aplicado). | [`_garantir_nuvem`](esteira/sistemas.py#L297) |

```python
async def verificar(tentativa: int) -> str | None:
    atribuicoes = await self._atribuicoes_nuvem(email, tentativas, papel)
    if any(a.get("papel") == papel for a in atribuicoes):
        return "ja_existia" if tentativa == 1 else "criado"
    return None
```

Outras proteções:

- Uma trava por (sistema, pessoa, recurso) em [`garantir`](esteira/sistemas.py#L210) impede que duas tarefas intercalem a sequência consulta → POST.
- Se o cliente esgotar as tentativas, o `RetryConfig` do nó ([`workflow.py`](esteira/workflow.py#L33)) roda o nó de novo, o que é seguro porque toda escrita é precedida de conferência.
- Nada é "criado e limpo depois": uma escrita duplicada nunca é enviada.

**Por que não depende do modelo:** o modelo não chama nenhum sistema. As chamadas saem só dos nós de código, com o plano da Garantia 1.

### Garantia 4: os quatro sistemas em paralelo

- [`esteira/workflow.py` → `criar_workflow`](esteira/workflow.py#L281): a tupla `(n_plan_adm, (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, aprovacao_gestor), juncao_adm)` faz o fan-out para ramos paralelos e o `JoinNode` faz a junção. Com isso o pedido só conclui quando todos os ramos terminam.
- Dentro de um sistema, os itens vão em sequência; entre sistemas, as chamadas acontecem ao mesmo tempo. No `GET /admin/registro`, as escritas de sistemas diferentes aparecem com intervalos sobrepostos, já que cada uma leva ~800 ms.
- O desligamento usa o mesmo padrão ([linha 286](esteira/workflow.py#L286)).
- **Por que não depende do modelo:** a topologia do grafo é fixa em código.

### Garantia 5: desligamento não deixa sobra

- **Pessoa e alvo:** em `validar`, a pessoa é confirmada no diretório via `consultar_colaborador` (MCP) e o e-mail vem de lá. [`planejar_desligamento`](esteira/workflow.py#L212) monta o alvo com `times_github_da_politica()` e `canais_da_politica()` ([`politica.py`](esteira/politica.py#L91)), ou seja, **todos** os times e canais da política, inclusive os sensíveis (`infraestrutura`).
- **Revogação por sistema** (em [`sistemas.py`](esteira/sistemas.py#L324)):
  - Cada sistema consulta antes de remover e só envia DELETE para recursos do e-mail da pessoa. Os acessos de outras pessoas nunca são tocados.
  - Na nuvem, `revogar_nuvem` repete consulta e remoção até não sobrar nenhuma atribuição.
  - Um 404 depois de um 504 conta como removido.
  - A revogação **repete até concluir**: `tentativas_revogacao=None` em [`ClienteSistemas`](esteira/sistemas.py#L62) não tem limite de tentativas, só uma proteção de prazo de 15 min por operação. O `RetryConfig` do nó soma mais uma camada. Testado com o e-mail indisponível por 40 chamadas seguidas: o desligamento concluiu sem sobra.
- **Por que não depende do modelo:** o modelo só identifica o nome. A confirmação de quem é a pessoa vem do diretório, e o que revogar vem da política.

### Regra do e-mail e homônimos

O endereço segue a regra do enunciado ([`identidade.py`](esteira/identidade.py#L19)): primeiro nome + último sobrenome, sem acento, em minúsculas, `@nimbus.dev`. Dois homônimos cairiam no mesmo endereço. Sem tratamento, o 409 do e-mail seria lido como "já existia" e a pessoa nova receberia acessos na conta de outra.

Por isso, antes de qualquer escrita, [`_resolver_homonimo`](esteira/workflow.py#L95) confere se o endereço já está em uso, olhando só o estado ao vivo:
- o diretório, pelo MCP (`consultar_colaborador(email)`);
- o sistema de e-mail (`GET /email/contas`, que não sofre as falhas simuladas).

O histórico de pedidos da API não é consultado de propósito. Ele persiste entre execuções, e um `/admin/reset` não o limpa.

Se houver colisão, o pedido para numa pendência `dado_faltante`, sem criar nada, e o RH tem duas saídas:
- **nome incorreto:** o RH informa o nome completo correto. O agente relê o pedido, o e-mail é gerado de novo **pela regra** e conferido outra vez;
- **cancelar:** o pedido conclui sem nenhum acesso (`pedido_cancelado_pelo_rh`).

Qualquer outra resposta, inclusive um e-mail digitado pelo RH, gera a mesma pergunta de novo. A regra do e-mail do enunciado nunca é contornada: um homônimo exato não recebe outro endereço, e o pedido só termina cancelado.

### Trilha de auditoria

`GET /pedidos/{id}/trilha` lê de [`auditoria.py`](esteira/auditoria.py#L37), que fica em SQLite e sobrevive a reinícios. As entradas vêm de três fontes:

- **API:** `pedido_recebido`, `pergunta_ao_rh`, `resposta_do_rh`, `aprovacao_solicitada`, `decisao_do_gestor`, `pedido_concluido`.
- **Nós do workflow:** `diretorio_consultado`, `pedido_estruturado` (a extração do agente e o resultado da conferência), `colisao_de_email`, `pedido_cancelado_pelo_rh`, `plano_de_acessos`, `decisao_aplicada`, `plano_de_revogacao` e uma `chamada_sistema` para **cada** tentativa HTTP, com sistema, operação, recurso, status e resultado.
- **[`AuditoriaPlugin`](esteira/auditoria.py#L61) (hooks do Runner):** `no_concluido` (a saída de cada nó, via `on_event_callback`), `pausa_humana` e `resposta_do_modelo` (via `after_model_callback`).

### Limitações do framework e contornos

| O que encontrei | Como contornei |
|---|---|
| A saída do agente não chega ao plugin como saída de nó. | O pedido estruturado é gravado explicitamente pelo nó `validar`. O plugin registra a resposta bruta do modelo em `after_model_callback`. |
| A documentação não mostra como responder uma pausa fora do `adk web`. | A API envia um `FunctionResponse` com `name="adk_request_input"` e o `id` da pendência. O ADK casa a resposta pelo id, inclusive num processo novo, porque reconstrói o estado a partir dos eventos persistidos. Isso foi comprovado num teste antes da implementação e pelo passo 7. |
| O ADK não tem nó de "retentativa com efeito colateral seguro". O `RetryConfig` só reexecuta o nó. | A idempotência está no cliente (conferência antes de cada escrita). O `RetryConfig` fica como segunda camada, segura justamente por causa dessa conferência. |
| Instruções de agente com `{...}` passam por templating de state. | A instrução não usa chaves; o contexto entra como entrada do nó. |
| Modelos pequenos às vezes devolvem saída vazia. | O nó `validar` reencaminha para o agente até 2 vezes antes de perguntar ao RH. |

Admitir quem já está ativo no diretório é fora do escopo do enunciado, mas cai no mesmo tratamento de homônimos: o fluxo pergunta ao RH em vez de reaproveitar a conta existente. No desligamento, o diretório só permite consultar por nome ou e-mail, e um homônimo ativo seria resolvido pelo primeiro nome que bate. O diretório atual não tem homônimos.

---

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior e [uv](https://docs.astral.sh/uv/)
- Chave do Google AI Studio ([aistudio.google.com/apikey](https://aistudio.google.com/apikey))

### Variáveis do `.env`

```bash
cp .env.example .env   # e preencha a chave
```

| Variável | Obrigatória | Padrão | Uso |
|---|---|---|---|
| `GOOGLE_API_KEY` | sim | — | chave do Google AI Studio |
| `ESTEIRA_MODELO` | não | `gemini-3.5-flash` | modelo Gemini do agente `interpretar` |
| `NIMBUS_SISTEMAS_URL` | não | `http://localhost:8100` | sistemas simulados |
| `NIMBUS_DIRETORIO_URL` | não | `http://localhost:8765/mcp` | servidor MCP do diretório |

O `.env` está no `.gitignore`. O `.env.example` só tem os nomes das variáveis.

### Subir tudo

Os três comandos rodam em terminais separados, a partir da raiz do projeto:

```bash
uv sync

uv run nimbus-sistemas      # terminal 1: sistemas simulados em http://localhost:8100
uv run nimbus-diretorio     # terminal 2: diretório MCP em http://localhost:8765/mcp
uv run python -m esteira    # terminal 3: API da esteira em http://localhost:8000
```

Para parar a API, use Ctrl+C. Ela pode subir de novo com o mesmo comando: pedidos, pendências e trilhas ficam em `var/` (SQLite).

### Exemplo

```bash
curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'

curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'content-type: application/json' \
  -d '{"pendencia_id": "<id>", "resposta": {"aprovado": true}}'

curl -s localhost:8000/pedidos/<pedido_id>
curl -s localhost:8000/pedidos/<pedido_id>/trilha
```

### Reproduzir o fluxo do avaliador

Com os dois serviços da Nimbus no ar e a porta 8000 livre, o script abaixo sobe a API, executa os passos 1 a 11 (inclusive o reinício da API no passo 7) e confere verificador, registro, estado e trilha:

```bash
uv run python scripts/validar_fluxo.py
```
