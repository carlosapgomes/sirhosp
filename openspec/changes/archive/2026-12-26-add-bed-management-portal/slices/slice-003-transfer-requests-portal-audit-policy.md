# Slice 003: Aba `Solicitações de Transferência Interna`, mutações com auditoria, histórico e grupo `Gestão de Leitos`

## Identity

- **Slice:** 003 — Aba `Solicitações de Transferência Interna`, mutações com auditoria, histórico e grupo `Gestão de Leitos`
- **Change:** `add-bed-management-portal`
- **Task:** `../tasks.md` -> S3

## Objective

Entregar a aba `Solicitações de Transferência Interna` com fila de pendentes, consulta de histórico, filtro `Materno-Infantil` vs. `Adulto` (origem ou destino mapeado), política de escrita estrita para o grupo `Gestão de Leitos` e mutações locais com trilha append-only em `TransferRequestRevision`.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/add-bed-management-portal/design.md` — seções 4 e 6
- `openspec/changes/add-bed-management-portal/specs/bed-management-portal/spec.md`
- `apps/pending_items/policy.py`
- `apps/services_portal/views.py` — resolução de `Specialty`
- `apps/bed_management/models.py`
- `apps/bed_management/sectors.py`
- `apps/bed_management/views.py`
- `apps/bed_management/urls.py`

## Requirements

- **R1** `apps/bed_management/policy.py` exige associação efetiva ao grupo Django `Gestão de Leitos` (`user.groups.filter(name=GROUP_NAME).exists()`), sem bypass para `is_staff`/`is_superuser` (sem uso de `has_perm`); não-membros recebem HTTP 403 em qualquer mutação.
- **R2** Aba `Solicitações de Transferência Interna` exibe apenas `pending` por padrão, resolve código → nome completo da especialidade via `apps.census.models.Specialty`, aplica o toggle `Materno-Infantil` quando origem **ou** destino mapeado pertencer ao grupo (e `Adulto` nos demais casos), e oferece filtros de histórico (`Todas`/status, período, unidade, especialidade e busca textual).
- **R3** Membros de `Gestão de Leitos` podem marcar solicitação como `Atendida` (observação = leito destino), `Cancelada` (observação = motivo), editar observação ou reabrir para `Pendente` via POST/HTMX, com zero write-back ao AGHU.
- **R4** Toda mutação de status, observação ou reabertura grava uma linha imutável em `TransferRequestRevision` (`previous_status`, `new_status`, `observation`, `actor`, `created_at`) e a interface exibe o histórico de revisões de cada solicitação.

## Requirement -> Evidence Matrix

| Requirement | Primary evidence                                                                                                                   | Secondary evidence (if needed)                                                                   |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| R1          | `./scripts/test-in-container.sh integration` (anônimo 302, autenticado fora do grupo 403, superuser fora do grupo 403, membro 200) | `rg "has_perm" apps/bed_management/policy.py` retorna zero ocorrências                           |
| R2          | `./scripts/test-in-container.sh integration` (`tests/integration/test_bed_management_transfers_portal.py`)                         | Cenários de modo `Materno-Infantil` por origem, por destino e `Adulto`; resolução de `Specialty` |
| R3          | `./scripts/test-in-container.sh integration` (POST `attended`, `cancelled`, edição de observação, reabertura `pending`)            | Zero chamadas de rede/subprocesso em mutações                                                    |
| R4          | `./scripts/test-in-container.sh integration` (verificação de `TransferRequestRevision` e renderização do histórico)                | Checagem de que revisões anteriores permanecem inalteradas                                       |

## Expected blast radius

```yaml
expected_files:
  - apps/bed_management/policy.py
  - apps/bed_management/forms.py
  - apps/bed_management/views.py
  - apps/bed_management/urls.py
  - apps/bed_management/templates/bed_management/**
  - tests/integration/test_bed_management_transfers_portal.py
out_of_scope:
  - Motor de sugestões RESERVA INTERNA e seed de SpecialtyWardMapping
  - Extrator Playwright
  - /beds/ e apps/pending_items/
```

Preserved behavior: aba `Leitos Disponíveis` (S1), reconciliação de extração (S2) e `/beds/` continuam funcionando sem regressão.

## Failing-before plan

- **Surface:** TDD (integration PostgreSQL + HTTP)
- **Target:** `tests/integration/test_bed_management_transfers_portal.py`
- **Expected failure:** 404/ausência da aba e das rotas de mutação/histórico e `ImportError` para `apps.bed_management.policy`.

## Implementation constraints

- Seguir o padrão de `apps/pending_items/policy.py` (nunca usar `has_perm`).
- Não enviar nenhuma ação ao AGHU nem acoplar chamadas Playwright em views.
- Políticas globais e comandos de gate seguem `AGENTS.md`.

## Validation

- **Focused:** `rg "has_perm" apps/bed_management/policy.py` (zero matches) e testes em `tests/integration/test_bed_management_transfers_portal.py`
- **Project gates:** conforme `AGENTS.md` (`check`, `unit`, `integration`, `lint`, `typecheck`).
- **Runtime / UI verification:** renderização das ações condicionada ao grupo `Gestão de Leitos` coberta em testes HTTP; verificação interativa em navegador realizada no gate final.

## Acceptance criteria

- [ ] **R1:** `policy.py` não usa `has_perm`; anônimo recebe 302, autenticado fora do grupo (incluindo `is_superuser=True`) recebe 403 e membro do grupo realiza mutações.
- [ ] **R2:** Aba exibe `pending` por padrão, resolve `Specialty`, aplica modo `Materno-Infantil` por origem **ou** destino mapeado e permite filtrar histórico por status, período, unidade, especialidade e busca.
- [ ] **R3:** Ações `Atendida`, `Cancelada`, editar observação e reabrir atualizam o banco local corretamente sem qualquer chamada ao AGHU.
- [ ] **R4:** Cada mutação gera `TransferRequestRevision` append-only visível no histórico da solicitação; todos os gates aplicáveis verdes; estado final é `READY_FOR_REVIEW` ou `BLOCKED_NEEDS_DECISION`.

## Escalation conditions

Parar e retornar `BLOCKED_NEEDS_DECISION` se houver ambiguidade sobre permissão de leitura, obrigatoriedade de campos adicionais nas transições ou necessidade de alterar `apps/pending_items/` ou o modelo de `TransferRequest`.
