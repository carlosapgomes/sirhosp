# Slice 002: Extrator `Atender Solicitação de Transferência`, persistência e reconciliação

## Identity

- **Slice:** 002 — Extrator `Atender Solicitação de Transferência`, persistência e reconciliação
- **Change:** `add-bed-management-portal`
- **Task:** `../tasks.md` -> S2

## Objective

Implementar os modelos de persistência (`SpecialtyWardMapping`, `TransferRequest`, `TransferRequestRevision`), o parser `.xlsx` e a reconciliação atômica, o extrator Playwright isolado com management command `extract_transfer_requests` e a execução periódica isolada na cadência do censo.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/add-bed-management-portal/design.md` — seções 2, 3 e 7
- `openspec/changes/add-bed-management-portal/specs/bed-management-portal/spec.md`
- `automation/lab/playwright_experiments/explore_transfer_requests.py`
- `automation/source_system/current_inpatients/extract_census.py` — `_click_export_button`, `_click_xls_tudo`
- `apps/ingestion/extractors/subprocess_utils.py`
- `apps/census/orchestration.py`

## Requirements

- **R1** Modelos `SpecialtyWardMapping`, `TransferRequest` e `TransferRequestRevision` criados em `apps/bed_management/models.py` com constraints/índices do design, registrados no Django Admin, com data migration idempotente criando o grupo Django `Gestão de Leitos`.
- **R2** `apps/bed_management/transfer_parser.py` parseia `.xlsx` (aba `resultList1`) via `openpyxl`, valida exatamente as 11 colunas obrigatórias e coerência com o total do paginador, converte `Data Solicitação` (`DD/MM/YYYY HH:MM` em `America/Bahia`) e `Paciente` (`<prontuario>- <nome>`), e gera `natural_key` SHA-256 determinística de `(prontuario_normalizado, requested_at_iso, especialidade_code, acomodacao_norm, unidade_solicitante_norm)`.
- **R3** `apps/bed_management/reconciliation.py` executa em transação atômica: novas → `pending` + revisão `created`; vistas `pending` → atualiza metadados e limpa `missing_since_at`; `attended`/`cancelled` → preserva status e observação locais (atualiza apenas `last_seen_at`); `pending` ausentes em extração **completa e validada** → `closed_in_source` + revisão de sistema (`actor=None`); extração inválida/incompleta nunca fecha pendentes.
- **R4** Extrator Playwright standalone em `automation/source_system/transfer_requests/extract_transfer_requests.py` (usando `tab.addTab("20329", ...)`, iframe `i_frame_atender_solicitação_de_transferência`, `button#bt_pesquisar:button`, `[title="Exportar para Arquivo"]` → `XLS (Tudo)`, remoção do `.xlsx` temporário em `finally`) + management command `extract_transfer_requests`, com saída estritamente sanitizada (zero PHI em logs/stdout/erros).
- **R5** Execução periódica de `extract_transfer_requests` integrada à cadência do censo (`apps/census/orchestration.py` ou hook isolado em `try/except`) garantindo que falhas na extração de transferências jamais interrompam ciclos de censo ou materialização de ocupação.

## Requirement -> Evidence Matrix

| Requirement | Primary evidence                                                                                   | Secondary evidence (if needed)                                                                                 |
| ----------- | -------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| R1          | `uv run python manage.py makemigrations --check --dry-run` + teste de migração/constraints         | Registro em `apps/bed_management/admin.py` e idempotência da criação do grupo `Gestão de Leitos`               |
| R2          | `uv run pytest -q tests/unit/test_transfer_parser.py`                                              | Casos de cabeçalho ausente, divergência paginador vs. linhas, parse `DD/MM/YYYY HH:MM` e `Paciente` sintéticos |
| R3          | `./scripts/test-in-container.sh integration` (`tests/integration/test_transfer_reconciliation.py`) | Prova de preservação de `attended`/`cancelled`, fechamento `closed_in_source` e rollback em falha              |
| R4          | `./scripts/test-in-container.sh unit` (contrato CLI/parser/limpeza de tempfile sem rede)           | `uv run lint-imports` provando isolamento do Playwright fora de `apps/bed_management/`                         |
| R5          | `./scripts/test-in-container.sh unit` (teste simulando exceção no hook de transferências)          | Ciclo de censo continua concluindo com sucesso                                                                 |

## Expected blast radius

```yaml
expected_files:
  - apps/bed_management/models.py
  - apps/bed_management/admin.py
  - apps/bed_management/migrations/**
  - apps/bed_management/transfer_parser.py
  - apps/bed_management/reconciliation.py
  - apps/bed_management/management/commands/extract_transfer_requests.py
  - automation/source_system/transfer_requests/extract_transfer_requests.py
  - apps/census/orchestration.py
  - tests/unit/test_transfer_parser.py
  - tests/integration/test_transfer_reconciliation.py
out_of_scope:
  - UI da aba Solicitações de Transferência Interna
  - Motor de sugestões RESERVA INTERNA
  - apps/census/models.py
  - Qualquer escrita/ação no sistema legado AGHU
```

Preserved behavior: extração e processamento de censo (`extract_census`, `occupancy-v5`, `run_adaptive_census_cycles`) permanecem íntegros mesmo quando `extract_transfer_requests` falhar.

## Failing-before plan

- **Surface:** TDD (`pytest` unit + integration)
- **Target:** `tests/unit/test_transfer_parser.py` e `tests/integration/test_transfer_reconciliation.py`
- **Expected failure:** `ModuleNotFoundError` / `ImportError` para `transfer_parser`, `reconciliation` e modelos `TransferRequest`.

## Implementation constraints

- Nunca importar `playwright` dentro de `apps/bed_management/` (invocar o script em `automation/source_system/transfer_requests/` via subprocesso, seguindo `extract_census.py`).
- Nunca versionar `.xlsx` reais nem imprimir nome, prontuário ou professor em stdout/stderr/logs.
- Criar apenas `.xlsx` sintético em memória/tempfile dentro dos testes.
- Políticas globais e comandos de gate seguem `AGENTS.md`.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_transfer_parser.py`, `uv run python manage.py makemigrations --check --dry-run` e `uv run lint-imports`
- **Project gates:** conforme `AGENTS.md` (`check`, `unit`, `integration`, `lint`, `typecheck`).
- **Runtime / UI verification:** execução real contra AGHU fica fora do CI; validar limpeza de tempfile e sanitização de saída via testes automatizados.

## Acceptance criteria

- [ ] **R1:** Migrations limpas (`makemigrations --check --dry-run` exit 0), constraints/índices presentes, modelos no Admin e grupo `Gestão de Leitos` criado de forma idempotente.
- [ ] **R2:** `transfer_parser.py` rejeita arquivos inválidos/incompletos/divergentes do paginador e parseia corretamente `.xlsx` sintético com chave natural SHA-256 determinística.
- [ ] **R3:** Reconciliação testada em PostgreSQL cobrindo criação, atualização, preservação de `attended`/`cancelled`, `closed_in_source` automático e ausência de fechamento em extração inválida.
- [ ] **R4:** Extrator standalone e management command removem `.xlsx` temporário em `finally`, emitem zero PHI e `uv run lint-imports` passa sem violação de fronteira Playwright.
- [ ] **R5:** Exceção na extração de transferências não impede a execução do ciclo de censo; todos os gates aplicáveis verdes; estado final é `READY_FOR_REVIEW` ou `BLOCKED_NEEDS_DECISION`.

## Escalation conditions

Parar e retornar `BLOCKED_NEEDS_DECISION` se o formato de `Paciente`, `Data Solicitação` ou colunas do AGHU divergir do contrato da Fase 0, ou se houver necessidade de alterar `apps/census/models.py` ou criar infraestrutura externa (Celery/Redis).
