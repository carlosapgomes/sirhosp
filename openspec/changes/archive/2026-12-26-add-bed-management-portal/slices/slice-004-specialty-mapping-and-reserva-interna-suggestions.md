# Slice 004: Mapeamento `Especialidade + Acomodação → Setor` e sugestões `RESERVA INTERNA` + gênero do quarto

## Identity

- **Slice:** 004 — Mapeamento `Especialidade + Acomodação → Setor` e sugestões `RESERVA INTERNA` + gênero do quarto
- **Change:** `add-bed-management-portal`
- **Task:** `../tasks.md` -> S4

## Objective

Implementar o motor de sugestões que lista, para cada solicitação pendente, os leitos em `RESERVA INTERNA` na unidade destino compatíveis com o gênero comum do quarto, mantendo `SpecialtyWardMapping` inicialmente vazio (sem data migration de seed a partir de `distribuicaoLeitos .pdf`; o mapeamento real de `(especialidade, acomodação) -> target_group_key` será cadastrado operacionalmente depois via Django Admin/fixture validada pela Gestão de Leitos, e os testes usam apenas dados sintéticos).

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/add-bed-management-portal/design.md` — seções 3 e 5
- `openspec/changes/add-bed-management-portal/specs/bed-management-portal/spec.md`
- `apps/bed_management/models.py`
- `apps/bed_management/available_beds.py`
- `apps/bed_management/views.py`
- `apps/patients/models.py` — `Patient.gender`
- `apps/census/data/sector_capacity_catalog_v6.json`

## Requirements

- **R1** `SpecialtyWardMapping` inicia vazio (decisão humana aprovada: sem data migration de seed a partir de `distribuicaoLeitos .pdf`; cadastro/gestão permanece operacional via Django Admin e testes usam apenas dados sintéticos); especialidades sem mapeamento retornam lista vazia sem erro e exibem aviso explícito `Sem mapeamento de unidade destino`.
- **R2** `apps/bed_management/suggestions.py` seleciona exclusivamente leitos não ocupados do último censo aceito pertencentes às unidades destino mapeadas cujo rótulo exato normalizado (`strip` + espaços colapsados + `upper`) seja `RESERVA INTERNA`, excluindo `DESOCUPADO`, `LIMPEZA`, `ISOLAMENTO` e leitos divergentes.
- **R3** Compatibilidade de gênero comum no quarto usa função pura `extract_room_key()` e consulta em bulk a `Patient.gender` dos ocupantes atuais do mesmo setor+quarto: exclui quartos cujos ocupantes identificados sejam uniformemente do sexo oposto; marca quartos do mesmo sexo como compatíveis; mantém quartos vazios, individuais, mistos ou indeterminados como candidatos com indicador neutro explícito.
- **R4** Aba `Solicitações de Transferência Interna` exibe a lista de leitos candidatos `RESERVA INTERNA` por solicitação pendente dentro de orçamento fixo de queries SQL (sem N+1 por solicitação ou leito).

## Requirement -> Evidence Matrix

| Requirement | Primary evidence                                                                                                                            | Secondary evidence (if needed)                                                                                               |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| R1          | `./scripts/test-in-container.sh integration` (caso com `SpecialtyWardMapping` vazio/sem mapeamento + cadastro sintético e gestão via Admin) | `uv run python manage.py makemigrations --check --dry-run`                                                                   |
| R2          | `uv run pytest -q tests/unit/test_bed_management_suggestions.py`                                                                            | Exclusão explícita de `DESOCUPADO`, `RESERVA` genérica diferente de `RESERVA INTERNA`, `LIMPEZA`, `ISOLAMENTO` e divergentes |
| R3          | `uv run pytest -q tests/unit/test_bed_management_suggestions.py` + integração com `Patient.gender`                                          | Casos: oposto uniforme (excluído), mesmo sexo (compatível), vazio/individual/indeterminado (neutro)                          |
| R4          | `./scripts/test-in-container.sh integration` (`tests/integration/test_bed_management_suggestions.py` com budget de queries)                 | Renderização do aviso de ausência de mapeamento e badge de gênero do quarto                                                  |

## Expected blast radius

```yaml
expected_files:
  - apps/bed_management/suggestions.py
  - apps/bed_management/admin.py # apenas se necessário para usabilidade no Admin
  - apps/bed_management/views.py
  - apps/bed_management/templates/bed_management/**
  - tests/unit/test_bed_management_suggestions.py
  - tests/integration/test_bed_management_suggestions.py
out_of_scope:
  - Alteração de apps/patients/ ou /beds/
  - Reserva automática 1-para-1 ou bloqueio de leito
  - Write-back ao AGHU
```

Preserved behavior: S1 (`Leitos Disponíveis`), S2 (extração/reconciliação), S3 (ações/auditoria/permissão) e `/beds/` continuam sem regressão.

## Failing-before plan

- **Surface:** TDD (`pytest` unit + integration)
- **Target:** `tests/unit/test_bed_management_suggestions.py` e `tests/integration/test_bed_management_suggestions.py`
- **Expected failure:** `ModuleNotFoundError: apps.bed_management.suggestions` e ausência da lista de candidatos/aviso na UI.

## Implementation constraints

- Carregar `Patient.gender` e leitos do último censo aceito em bulk (uma consulta para candidatos/ocupantes e uma para gêneros — zero query dentro de loop de solicitação).
- Manter `extract_room_key()` pura e conservadora (códigos ambíguos caem no estado neutro).
- Políticas globais e comandos de gate seguem `AGENTS.md`.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_bed_management_suggestions.py` e `uv run python manage.py makemigrations --check --dry-run`
- **Project gates:** conforme `AGENTS.md` (`check`, `unit`, `integration`, `lint`, `typecheck`).
- **Runtime / UI verification:** UI de candidatos e aviso sem mapeamento validados via testes HTTP de integração e conferidos no gate final.

## Acceptance criteria

- [ ] **R1:** `SpecialtyWardMapping` inicia vazio sem migration de seed, mantendo gestão via Django Admin e dados sintéticos apenas em testes; especialidade sem mapeamento exibe aviso explícito `Sem mapeamento de unidade destino` sem erro.
- [ ] **R2:** Apenas leitos `RESERVA INTERNA` exatos e não divergentes das unidades destino mapeadas entram como candidatos.
- [ ] **R3:** Regra de gênero comum no quarto exclui apenas sexo oposto uniforme e distingue visual/textualmente compatibilidade confirmada vs. neutro/indeterminado.
- [ ] **R4:** Aba renderiza candidatos com contagem de queries SQL limitada (validada com teste comparando número pequeno vs. grande de solicitações); todos os gates aplicáveis verdes; estado final é `READY_FOR_REVIEW` ou `BLOCKED_NEEDS_DECISION`.

## Escalation conditions

Parar e retornar `BLOCKED_NEEDS_DECISION` se a regra de gênero do quarto exigir alteração no modelo `Patient`/`Bed` ou se houver ambiguidade não prevista no contrato.
