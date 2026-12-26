# Slice 001: Fundação `bed_management` e aba `Leitos Disponíveis`

## Identity

- **Slice:** 001 — Fundação `bed_management` e aba `Leitos Disponíveis`
- **Change:** `add-bed-management-portal`
- **Task:** `../tasks.md` -> S1

## Objective

Criar o app modular `apps/bed_management/`, adicionar o item `Gestão de Leitos` (`/gestao-leitos/`) na sidebar com toggle `Materno-Infantil` vs. `Adulto` e entregar a aba `Leitos Disponíveis` alimentada exclusivamente pelo último censo aceito, preservando `/beds/`.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/add-bed-management-portal/design.md` — seções 1, 4 e 6
- `openspec/changes/add-bed-management-portal/specs/bed-management-portal/spec.md`
- `apps/census/models.py` — `CensusSnapshot`, `BedStatus`, `CapacityCatalogVersion`, `CapacitySectorMembership`
- `apps/census/occupancy.py` — `resolve_exact_measurement`, `_OPERATIONAL_MARKERS`
- `apps/census/bed_ordering.py` — `natural_bed_key`
- `templates/includes/sidebar.html`
- `pyproject.toml` — `[tool.importlinter]`

## Requirements

- **R1** App `apps/bed_management/` criado, registrado em `config/settings.py` e `config/urls.py`, e incluído nos contratos `import-linter` de `pyproject.toml` (sem importar `apps.services_portal`, `apps.upstream_api`, `playwright`, `openai` ou `research`).
- **R2** `apps/bed_management/sectors.py` particiona explicitamente por `stable_key`/`source_code`: `Materno-Infantil` inclui `CO` (códigos `20`, `1110`, `1112`, `1114`, `1116`), `EM-PED-AMAR`, `EM-PED-LAR`, `EM-PED-VERM`, `EM-PED-OBS`, `UNRATED-MED-PED`, `UTI-PED`, `UTI-NEO`, `UCINCA`, `UCINCO`, toda a `3A` (`OBST-3A-ADULTO` + `OBST-3A-INFANTIL`, código `654`), `OBST-3B` e `ENF-4C`; demais setores (e códigos sem mapeamento) pertencem a `Adulto`.
- **R3** `apps/bed_management/available_beds.py` lê exclusivamente o último `IngestionRun` aceito de `census_extraction`, deduplica por leito físico, lista apenas leitos não ocupados preservando rótulo exato (`DESOCUPADO`/`VAZIO`, `RESERVA INTERNA`/reservas, `LIMPEZA`, `ISOLAMENTO`), ordena com `natural_bed_key`, exibe `source_movement_at` (fallback para `data_movimentacao` ou `—`, sem inventar horário), e sinaliza leitos divergentes sem apresentá-los como inequivocamente vagos.
- **R4** `templates/includes/sidebar.html` exibe link `Gestão de Leitos` para `/gestao-leitos/`; usuários anônimos são redirecionados ao login; usuários autenticados acessam o toggle `Materno-Infantil`/`Adulto` (preservado entre abas e filtros) e a aba `Leitos Disponíveis` com filtros por situação e unidade/enfermaria.
- **R5** `/beds/` (`bed-status-capacity-view`) permanece inalterada e o carregamento da aba `Leitos Disponíveis` mantém contagem fixa de queries SQL (sem N+1 por setor ou leito).

## Requirement -> Evidence Matrix

| Requirement | Primary evidence                                                                                         | Secondary evidence (if needed)                                                                                   |
| ----------- | -------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| R1          | `uv run lint-imports` + `./scripts/test-in-container.sh check`                                           | `rg "apps\\.bed_management" config/settings.py config/urls.py pyproject.toml`                                    |
| R2          | `uv run pytest -q tests/unit/test_bed_management_sectors.py`                                             | Cobertura explícita de todos os `stable_key` Materno-Infantil e código `654` (3A)                                |
| R3          | `./scripts/test-in-container.sh integration` (`tests/integration/test_bed_management_available_beds.py`) | Cenários de fallback `source_movement_at -> data_movimentacao -> —`, leito divergente e ausência de censo aceito |
| R4          | `./scripts/test-in-container.sh integration` (HTTP GET anônimo 302, autenticado 200, filtros e toggle)   | `rg "@login_required" apps/bed_management/views.py`                                                              |
| R5          | `./scripts/test-in-container.sh integration` (budget de queries + regressão de `/beds/`)                 | `git diff --stat apps/census/` vazio                                                                             |

## Expected blast radius

```yaml
expected_files:
  - apps/bed_management/**
  - config/settings.py
  - config/urls.py
  - templates/includes/sidebar.html
  - pyproject.toml
  - tests/unit/test_bed_management_sectors.py
  - tests/integration/test_bed_management_available_beds.py
out_of_scope:
  - apps/census/
  - apps/services_portal/
  - automation/
  - Modelos TransferRequest / TransferRequestRevision / SpecialtyWardMapping
```

Preserved behavior: `/beds/` (`bed-status-capacity-view`), `occupancy-v5`, sidebar existente e demais apps continuam funcionando sem alteração de contrato.

## Failing-before plan

- **Surface:** TDD (`pytest` unit + integration)
- **Target:** `tests/unit/test_bed_management_sectors.py` e `tests/integration/test_bed_management_available_beds.py`
- **Expected failure:** `ModuleNotFoundError: apps.bed_management` / `NoReverseMatch` para `/gestao-leitos/` antes da criação do app e das rotas.

## Implementation constraints

- Reutilizar `natural_bed_key` e a classificação de estados operacionais existente (sem duplicar regras de ordenação ou alterar `apps/census/occupancy.py`).
- Usar exclusivamente dados sintéticos nos testes.
- Políticas globais e comandos de gate seguem `AGENTS.md`.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_bed_management_sectors.py` e `uv run lint-imports`
- **Project gates:** conforme `AGENTS.md` (`check`, `unit`, `integration`, `lint`, `typecheck`).
- **Runtime / UI verification:** `rg "@login_required" apps/bed_management/views.py` deve confirmar proteção da rota; renderização da sidebar e filtros coberta nos testes de integração HTTP.

## Acceptance criteria

- [ ] **R1:** `apps/bed_management` registrado em `config/settings.py`, `config/urls.py` e `pyproject.toml`, e `uv run lint-imports` sai com código 0.
- [ ] **R2:** Testes unitários provam a classificação exata de `Materno-Infantil` (incluindo `654`/3A completa, `CO`, `UCINCA`, `UCINCO`, `EM-PED-OBS`, `UNRATED-MED-PED`) e `Adulto`.
- [ ] **R3:** Testes de integração provam uso exclusivo do último censo aceito, deduplicação por leito físico, preservação do rótulo exato, ordenação natural, fallback de `source_movement_at` e sinalização de leito divergente.
- [ ] **R4:** Anônimo recebe redirect para login; autenticado visualiza `Gestão de Leitos` na sidebar, alterna `Materno-Infantil`/`Adulto` mantendo o estado entre abas/filtros e filtra por situação/unidade.
- [ ] **R5:** `/beds/` permanece inalterada, orçamento fixo de queries SQL validado e todos os gates aplicáveis verdes; estado final é `READY_FOR_REVIEW` ou `BLOCKED_NEEDS_DECISION`.

## Escalation conditions

Parar e retornar `BLOCKED_NEEDS_DECISION` se houver contradição no contrato, necessidade de alterar `apps/census/` ou `/beds/`, ou decisão de produto/arquitetura/segurança não aprovada.
