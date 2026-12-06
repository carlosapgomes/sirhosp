# UDG-S3 — Disciplina de upgrade em `deploy/README.md` e fechamento

## Identity e objetivo

- Change: `upgrade-drain-orchestrator-grace`.
- Tasks: [grupo 3](../tasks.md#3-udg-s3--disciplina-de-upgrade-em-deployreadmemd-e-fechamento).
- Estado: aprovado para execução neste plano; após `UDG-S1` e `UDG-S2`.
- Entrega: subseção `### Disciplina de upgrade:` de `deploy/README.md` atualizada
  com `stop -t 1800`, espera de drenagem `0 0`, fallback limitado com explicitação
  do limite padrão de 120 min para `census_extraction`, parada humana para
  candidatos inesperados, registro no evidence pack e referência à lição `rc.52`
  (`3765376`), protegida por teste de seção.

## Read first

- `AGENTS.md` e `PROJECT_CONTEXT.md` na raiz.
- [Proposal](../proposal.md) e [Design D3, D4](../design.md).
- [Delta deploy](../specs/release-image-hospital-deploy/spec.md).
- `deploy/README.md` (subseção `### Disciplina de upgrade:`).
- `docs/releases/2026-12-05_v0.1.0-rc.52.md` (seção Execução).
- `tests/unit/test_deploy_historical_recovery_guidance.py` (padrão `_section()`).

## Requirements e evidência

| ID  | Comportamento                                                                                                    | Evidência planejada                                                        |
| --- | ---------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| R1  | Subseção `### Disciplina de upgrade:` exige `stop -t 1800` e drenagem `0 0`                                      | Teste com recorte de seção em `test_deploy_upgrade_discipline_guidance.py` |
| R2  | Fallback documenta dry-run, apply com limite padrão (120 min `census_extraction`), parada humana e evidence pack | Teste com recorte de seção em `test_deploy_upgrade_discipline_guidance.py` |
| R3  | Lição `rc.52` (`3765376`) referenciada e confirmada no evidence pack da `rc.52`                                  | Teste + inspeção + markdown lint                                           |

## Expected blast radius

- `deploy/README.md` (subseção `### Disciplina de upgrade:`)
- `tests/unit/test_deploy_upgrade_discipline_guidance.py`

Não alterar `docs/releases/2026-12-05_v0.1.0-rc.52.md` (apenas conferir) nem
scripts shell de `deploy/` ou workflows.

## Failing-before plan

TDD (RED antes de GREEN): criar `tests/unit/test_deploy_upgrade_discipline_guidance.py`
recortando estritamente `### Disciplina de upgrade:` via `_section()`, executar
`uv run --no-sync pytest -q tests/unit/test_deploy_upgrade_discipline_guidance.py`
e registrar o RED antes de editar `deploy/README.md`.

## Implementation constraints

Aplicar `AGENTS.md` §4 (Markdown sem `markdownlint-disable`, uso de
`./scripts/markdown-format.sh --changed` se necessário) e preservar texto
canônico único em `deploy/README.md`.

## Validation

- **Focused (diagnóstico rápido):**
  `uv run --no-sync pytest -q tests/unit/test_deploy_upgrade_discipline_guidance.py`
- **Markdown:** `./scripts/markdown-lint.sh`.

## Acceptance criteria

- [ ] R1–R3 cobertos na subseção `### Disciplina de upgrade:` e verificados pelo teste com recorte.
- [ ] `./scripts/markdown-lint.sh` passa com 0 erros.

## Escalation conditions

Retornar `BLOCKED_NEEDS_DECISION` se `markdownlint` exigir alteração de
`.markdownlint-cli2.yaml` ou se o evidence pack da `rc.52` não tiver o registro.

## Evidence report

Produzir `/tmp/sirhosp-slice-UDG-S3-report.md` conforme `AGENTS.md` §13.

## Worker handoff

Implementar somente este slice, sem alterar `tasks.md`, criar commit, push,
merge ou archive. Retornar `READY_FOR_REVIEW` com
`REPORT_PATH=/tmp/sirhosp-slice-UDG-S3-report.md`.
