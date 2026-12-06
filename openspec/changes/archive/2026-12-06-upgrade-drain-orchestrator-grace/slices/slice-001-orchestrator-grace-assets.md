# UDG-S1 — Prazo de parada nos assets Compose, unit systemd e guia do orquestrador

## Identity e objetivo

- Change: `upgrade-drain-orchestrator-grace`.
- Tasks: [grupo 1](../tasks.md#1-udg-s1--prazo-de-parada-nos-assets-compose-unit-systemd-e-guia-do-orquestrador).
- Estado: aprovado para execução neste plano; sem dependência de slice.
- Entrega: `census_orchestrator` declara `stop_grace_period: 30m` em
  `compose.hospital.yml` e `compose.prod.yml`, `sirhosp-census-orchestrator.service`
  alinha `TimeoutStopSec=1860`, `deploy/README.md` (seção 5) documenta o prazo e
  motivo, e os testes de contrato de wiring fixam essas regras.

## Read first

- `AGENTS.md` e `PROJECT_CONTEXT.md` na raiz.
- [Proposal](../proposal.md) e [Design D1, D2](../design.md).
- [Delta runtime](../specs/production-census-orchestrator-runtime/spec.md).
- `compose.hospital.yml` (`census_orchestrator`), `compose.prod.yml`
  (`census_orchestrator`), `deploy/systemd/sirhosp-census-orchestrator.service`.
- `tests/unit/test_release_hospital_deploy.py`,
  `tests/unit/test_prod_orchestrator_runtime_io.py`,
  `tests/unit/test_deploy_orchestrator_dedicated_guidance.py`.

## Requirements e evidência

| ID  | Comportamento                                                                                | Evidência planejada                                                           |
| --- | -------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| R1  | `compose.hospital.yml` declara `stop_grace_period >= 30m` no `census_orchestrator`           | Asserção em `test_release_hospital_deploy.py` e `docker compose config`       |
| R2  | `compose.prod.yml` declara `stop_grace_period >= 30m` e unit alinha `TimeoutStopSec >= 1860` | Asserções em `test_prod_orchestrator_runtime_io.py` e `docker compose config` |
| R3  | Seção 5 de `deploy/README.md` documenta `stop_grace_period: 30m` e motivo                    | Asserção em `test_deploy_orchestrator_dedicated_guidance.py` e markdown lint  |

## Expected blast radius

- `compose.hospital.yml`
- `compose.prod.yml`
- `deploy/systemd/sirhosp-census-orchestrator.service`
- `deploy/README.md` (seção 5)
- `tests/unit/test_release_hospital_deploy.py`
- `tests/unit/test_prod_orchestrator_runtime_io.py`
- `tests/unit/test_deploy_orchestrator_dedicated_guidance.py`

Não alterar código Python do orquestrador, outros serviços Compose, migrations ou
outras units systemd. Arquivo adicional exige justificativa no relatório.

## Failing-before plan

TDD (RED antes de GREEN): adicionar primeiro os novos testes nos três arquivos de
unidade acima, executar `uv run --no-sync pytest -q ...` e registrar as falhas
de contrato antes de editar os assets e o README.

## Implementation constraints

Aplicar `AGENTS.md` (menor mudança correta, YAGNI, build the lever, sem dados
reais/credenciais). Não usar `uv run` ao invocar `docker compose config`; usar
variáveis sintéticas dummy apenas na linha de comando.

## Validation

- **Focused (diagnóstico rápido):**
  `uv run --no-sync pytest -q tests/unit/test_release_hospital_deploy.py tests/unit/test_prod_orchestrator_runtime_io.py tests/unit/test_deploy_orchestrator_dedicated_guidance.py`
- **Compose config:**
  `docker compose -f compose.hospital.yml config` e
  `docker compose -f compose.yml -f compose.prod.yml --profile orchestrator config`
  (com variáveis sintéticas).
- **Markdown:** `./scripts/markdown-lint.sh`.

## Acceptance criteria

- [ ] R1: `compose.hospital.yml` declara `stop_grace_period: 30m` e passa em `config` e teste.
- [ ] R2: `compose.prod.yml` e `sirhosp-census-orchestrator.service` alinhados e cobertos por teste.
- [ ] R3: Seção 5 de `deploy/README.md` atualizada e passando em teste e markdown lint.

## Escalation conditions

Retornar `BLOCKED_NEEDS_DECISION` se `docker compose config` rejeitar a chave
ou se houver conflito com testes existentes fora do escopo.

## Evidence report

Produzir `/tmp/sirhosp-slice-UDG-S1-report.md` conforme `AGENTS.md` §13.

## Worker handoff

Implementar somente este slice, sem alterar `tasks.md`, criar commit, push,
merge ou archive. Retornar `READY_FOR_REVIEW` com
`REPORT_PATH=/tmp/sirhosp-slice-UDG-S1-report.md`.
