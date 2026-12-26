# Design

## Context

Veja [proposal.md](proposal.md) para motivação e escopo.

O SIRHOSP já possui:

- `CensusSnapshot` com leitos sem paciente (`prontuario=""`, rótulo em `nome`), `source_movement_at` extraído do tooltip de `Dt Mvt` e `data_movimentacao` como fallback (`apps/census/models.py`, `apps/census/services.py`).
- Normalização por leito físico `occupancy-v5`, ordenação natural (`apps/census/bed_ordering.py`) e catálogo oficial versionado (`apps/census/data/sector_capacity_catalog_v6.json`).
- Tabela `Specialty` (`apps/census/models.py`) usada em `/painel/altas/` e `/censo/`.
- `Patient.gender` (`apps/patients/models.py`) para consulta de gênero de ocupantes atuais.
- Padrão consolidado de autorização por grupo Django + revisões append-only em `apps/pending_items/` (`policy.py`, `models.py`).
- Contratos `import-linter` em `pyproject.toml` isolando Playwright em `apps/ingestion/` e proibindo imports de `apps.services_portal` ou `research`.

### Evidências confirmadas na Fase 0 (Laboratório)

Executado via [explore_transfer_requests.py](../../../../automation/lab/playwright_experiments/explore_transfer_requests.py) contra o AGHU real (proxy SOCKS5):

- **Menu DOM:** link exato `<a>Atender Solicitação de Transferência</a>` com `onclick='tab.addTab("20329", "Atender Solicitação de Transferência", "/aghu/pages/internacao/leitos/atenderTransferenciaPacienteList.xhtml...")'`.
- **Iframe:** `i_frame_atender_solicitação_de_transferência`.
- **Filtros padrão:** `select#situacao:situacao:inputId_input` já vem em `Pendente`; `select#tipoConvenio:tipoConvenio:inputId_input` em `Selecione`.
- **Pesquisa:** `button#bt_pesquisar:button`.
- **Paginador:** `.ui-paginator-current` (`Exibindo: X - Y de Z registros`).
- **Exportação:** botão `[title="Exportar para Arquivo"]` → clique JS em `a` com texto `xls (tudo)`, baixando `aghu_datatable_export.xlsx` (aba `resultList1`).
- **Colunas exatas (11, sem colunas ocultas):** `Situação`, `Data Solicitação`, `Acomod.`, `Infecção`, `Esp`, `Professor`, `Unidade Solicitante`, `Leito atual`, `Leito concedido`, `Paciente`, `Sexo`.
- **Formatos observados:** `Data Solicitação` em `DD/MM/YYYY HH:MM`; `Paciente` em `<dígitos>/<dígito>- <nome>`.

## Goals / Non-Goals

**Goals:**

- Isolar o novo domínio em `apps/bed_management/` sem crescer `apps/census/` nem tocar `/beds/`.
- Reaproveitar ao máximo os ativos existentes (`CensusSnapshot`, `Specialty`, catálogo oficial, `Patient.gender`, `natural_bed_key`, `openpyxl`, bootstrap de sessão Playwright).
- Manter simplicidade operacional da fase 1 (PostgreSQL + comando Django + agendamento `systemd`/ciclo adaptativo, sem Celery/Redis).
- Garantir higiene estrita de PHI/PII (temp `.xlsx` apagado em `finally`, logs sanitizados, zero dados reais em testes/fixtures).

**Non-Goals:**

- Modificar `occupancy-v5` ou `bed-status-capacity-view`.
- Enviar qualquer mutação de volta ao AGHU.
- Introduzir fila assíncrona ou worker persistente dedicado apenas para transferências.

## Decisions

### 1. Novo app modular `apps/bed_management/`

- **Escolha:** criar `apps/bed_management/` com `models.py`, `sectors.py`, `available_beds.py`, `transfer_parser.py`, `reconciliation.py`, `suggestions.py`, `policy.py`, `admin.py`, `views.py`, `urls.py`, `management/commands/extract_transfer_requests.py` e `templates/bed_management/`.
- **Alternativa rejeitada:** adicionar views e modelos em `apps/census/`, cujo `occupancy.py` já ultrapassa 5.000 linhas e tem contrato estável para `/beds/`.
- **Contratos `import-linter`:** incluir `apps.bed_management` na lista `source_modules` de apps de domínio em `pyproject.toml` (não pode importar `apps.services_portal`, `apps.upstream_api`, `playwright`, `openai` nem `research`).

### 2. Extrator Playwright isolado em `automation/source_system/transfer_requests/`

- **Escolha:** script standalone `automation/source_system/transfer_requests/extract_transfer_requests.py`, chamado via subprocesso pelo management command Django (`apps/ingestion/extractors/subprocess_utils.py`), exatamente como `extract_census.py`.
- **Reaproveitamento:** `bootstrap_legacy_session`, `fechar_dialogos_iniciais`, `get_playwright_proxy`, padrão de clique JS para `[title="Exportar para Arquivo"]` → `XLS (Tudo)` e `wait_ajax_idle`.
- **Validação de completude antes da persistência:**
  - Verifica presença das 11 colunas obrigatórias na aba `resultList1`.
  - Compara o total lido no `.xlsx` com o total reportado no paginador (`.ui-paginator-current`), aceitando também zero registros quando o paginador/tabela indicar lista vazia.
  - Em caso de divergência ou erro, sai com código não zero e razão sanitizada; nenhum registro `pending` é fechado como `closed_in_source`.
- **Higiene PHI:** download gravado em diretório temporário fora do repositório (`tempfile.mkdtemp`) e removido em `finally`. O comando entrega apenas metadados agregados no stdout (total lido, criadas, atualizadas, preservadas, encerradas na origem).

### 3. Modelo de dados e reconciliação

Três tabelas em `apps/bed_management/models.py`:

- **`SpecialtyWardMapping`**:
  - `specialty_code` (`CharField`, indexado; referenciado contra `Specialty.code`)
  - `accommodation` (`CharField`, ex.: `ENFERMARIA`, `UTI`, normalizado em caixa alta; vazio = qualquer acomodação)
  - `target_group_key` (`CharField`, `stable_key` do catálogo oficial, ex.: `ENF-4B`, `ENF-2B-NEURO`, `ENF-4C`)
  - `priority` (`PositiveSmallIntegerField`, default `1`)
  - `is_active` (`BooleanField`, default `True`)
  - Constraint única `(specialty_code, accommodation, target_group_key)`.
  - Inicia vazia (sem data migration de seed automático) e é populada/ajustada operacionalmente no Django Admin pela equipe de Gestão de Leitos, sem necessidade de deploy.

- **`TransferRequest`**:
  - `natural_key` (`CharField(max_length=64, unique=True)`) — SHA-256 canônico de `(prontuario_normalizado, requested_at_iso, especialidade_code, acomodacao_norm, unidade_solicitante_norm)`.
  - Campos de origem: `source_status`, `requested_at` (`DateTimeField` aware em `America/Bahia`), `accommodation`, `has_infection` (`BooleanField`), `specialty_code`, `professor`, `origin_unit_name`, `origin_group_key` (resolvido via catálogo quando possível), `current_bed`, `granted_bed`, `patient_record`, `patient_name`, `patient_sex` (`M`, `F`, ou vazio).
  - Campos locais de gestão: `local_status` (`pending`, `attended`, `cancelled`, `closed_in_source`), `observation` (`TextField(blank=True)`), `first_seen_at`, `last_seen_at`, `missing_since_at` (nullable), `updated_by` (FK `AUTH_USER_MODEL`, nullable), `updated_at`.
  - Índices: `(local_status, requested_at)`, `(specialty_code)`, `(patient_record)`.

- **`TransferRequestRevision`** (append-only):
  - `transfer_request` (FK `CASCADE`, `related_name="revisions"`)
  - `action` (`created`, `refreshed_closed_in_source`, `status_changed`, `observation_updated`, `reopened`)
  - `previous_status`, `new_status`
  - `observation` (snapshot da observação no momento da ação)
  - `actor` (FK `AUTH_USER_MODEL`, nullable — nulo para transições automáticas de sistema)
  - `created_at` (`auto_now_add=True`).

**Regras de reconciliação (transação atômica):**

1. Nova `natural_key` → cria `TransferRequest(local_status="pending")` + revisão `created`.
2. Existente + `pending` → atualiza campos mutáveis de origem e `last_seen_at` (limpa `missing_since_at`).
3. Existente + `attended` ou `cancelled` → preserva `local_status` e `observation`; atualiza apenas `last_seen_at`.
4. Existente + `closed_in_source` que volta a aparecer na fila pendente → reabre para `pending` + revisão `reopened` (actor=`None`, sistema) ou preserva se já tratada manualmente.
5. `pending` no banco ausente de uma extração **completa e validada** → transita para `closed_in_source`, define `missing_since_at` e grava revisão `refreshed_closed_in_source` (actor=`None`).

### 4. Particionamento `Materno-Infantil` vs. `Adulto` (`sectors.py`)

Conjunto explícito de `stable_key` do catálogo oficial (sem heurística textual frágil):

- `CO` (códigos `20`, `1110`, `1112`, `1114`, `1116`)
- `EM-PED-AMAR`, `EM-PED-LAR`, `EM-PED-VERM`, `EM-PED-OBS`, `UNRATED-MED-PED`
- `UTI-PED`, `UTI-NEO`, `UCINCA`, `UCINCO`
- `OBST-3A-ADULTO`, `OBST-3A-INFANTIL` (toda a enfermaria `3A`, código `654`)
- `OBST-3B`, `ENF-4C`

Demais `stable_key` (ou códigos sem mapeamento) pertencem a `Adulto`. Na aba de solicitações, o modo `Materno-Infantil` inclui a solicitação se `origin_group_key` **ou** qualquer `target_group_key` mapeado pertencer ao conjunto acima.

### 5. Inferência de quarto e gênero comum (`suggestions.py`)

- **Filtro primário de candidato:** leitos não ocupados do último censo aceito cujo rótulo `nome` normalizado (trim + collapse spaces + upper) seja exatamente `RESERVA INTERNA`, pertencentes às unidades destino mapeadas para `(specialty_code, accommodation)`.
- **Extração de quarto:** a partir do código do leito (`leito`), remove o sufixo de posição/leito dentro do quarto (ex.: `101AA`/`101AB` ou `CV01A`/`CV01B` → prefixo comum do quarto) com uma função pura testável em `suggestions.py`. Quando o código não permitir agrupar leitos do mesmo quarto com segurança, o quarto é tratado como individual/indeterminado.
- **Compatibilidade de gênero:**
  - Busca `Patient.gender` em bulk para os `prontuario` ocupando outros leitos do mesmo setor + quarto no último censo aceito.
  - Se todos os ocupantes com gênero identificado forem do sexo oposto ao da solicitação → **exclui** o candidato.
  - Se houver ocupantes identificados do mesmo sexo (e nenhum do oposto) → **inclui** com indicador `Compatível (quarto <sexo>)`.
  - Se quarto vazio, individual, misto ou sem gênero identificado → **inclui** com indicador neutro `Gênero do quarto não determinado / livre`.

### 6. Autorização e UI (`policy.py`, `views.py`)

- Mesmo padrão de `apps/pending_items/policy.py`: constante `GROUP_NAME = "Gestão de Leitos"`, verificação `user.groups.filter(name=GROUP_NAME).exists()` sem usar `has_perm` (evitando bypass por `is_superuser`).
- Leitura autenticada em `/gestao-leitos/`; ações POST/HTMX exigem o grupo `Gestão de Leitos` (retornando HTTP 403 para não-membros).
- Templates Django + HTMX + Bootstrap seguindo o layout de `base_sidebar.html`.

### 7. Operação na fase 1 (simplicidade operacional)

- Comando único: `uv run python manage.py extract_transfer_requests`.
- Execução na mesma frequência do censo via `systemd` timer dedicado (ou passo opcional e isolado ao final do ciclo adaptativo em `apps/census/orchestration.py`, sempre envolvido em `try/except` com log sanitizado para nunca bloquear o censo).
- Nenhuma fila Celery/Redis, nenhum serviço extra.

## Risks / Trade-offs

- **[Semântica de `source_movement_at` em leitos vazios não confirmada no banco local]** → Durante a Fase 0 o Docker/DB local estava desligado; a query já usa `source_movement_at` com fallback seguro para `data_movimentacao` e `—`. Confirmar em dev/staging após deploy.
- **[Padrão real de códigos de quarto (`leito`) variando entre setores]** → Função pura `extract_room_key()` testável e conservadora; casos ambíguos caem no estado neutro (não escondem leitos válidos).
- **[Mapeamentos `SpecialtyWardMapping` incompletos inicialmente]** → UI exibe aviso explícito `Sem mapeamento de unidade destino` e permite ajuste imediato pelo Django Admin sem deploy.
- **[Crescimento da tabela `TransferRequestRevision`]** → Volume esperado baixo (dezenas de solicitações/dia); índices em `(local_status, requested_at)` mantêm consultas rápidas.

## Migration Plan

1. Aplicar migrations aditivas (`apps/bed_management/migrations/0001_initial.py` e `0002_create_bed_management_group.py`, criando as 3 tabelas e o grupo Django `Gestão de Leitos` de forma idempotente; `SpecialtyWardMapping` inicia vazia para cadastro via Admin).
2. Associar os usuários da equipe ao grupo `Gestão de Leitos` via Django Admin.
3. Ativar o comando `extract_transfer_requests` no agendamento periódico (`systemd` ou ciclo adaptativo).
4. **Rollback:** desativar o agendamento e remover o link da sidebar; as tabelas novas são totalmente independentes das tabelas clínicas e do censo.
