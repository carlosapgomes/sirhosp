# RSDP-S1 — Planejamento local sem efeitos colaterais

## Identity e objetivo

- Change: `remediate-stale-admission-duplicate-pairs`.
- Tasks: [grupo 1](../tasks.md#1-rsdp-s1--cohort-simples-e-planejamento-local).
- Estado: proposto; executar somente após aprovação. Sem dependência de slice.
- Entrega: a CLI identifica e conta pares simples elegíveis no banco, sem
  login, escrita ou jobs.

## Read first

- `AGENTS.md`, `PROJECT_CONTEXT.md` e `openspec/config.yaml` na raiz.
- [Proposal](../proposal.md), [design D1, D2 e D7](../design.md).
- [Delta backfill](../specs/admission-reconciliation-backfill/spec.md):
  "Stale-pair remediation selects only the simple cohort" e os cenários
  default/argumentos de "Stale-pair execution is dry-run by default and
  canary bounded".
- `apps/patients/models.py`: managers canônicos, aliases e casos.
- `apps/patients/admission_merge.py`: registry/disposições de relações.
- `apps/patients/backfill.py`: `_duplicate_candidates`, contagem/caps atuais.
- `apps/ingestion/management/commands/reconcile_admission_history.py` e
  `tests/integration/test_admission_reconciliation_backfill_commands.py`:
  convenções de CLI e testes; não reutilizar seu plano misto como apply.

## Requirements e evidência

| ID  | Comportamento                                                        | Evidência planejada                                                  |
| --- | -------------------------------------------------------------------- | -------------------------------------------------------------------- |
| R1  | Cohort exato de D1, ordenado pelo menor PK, com limite de candidatos | Queries em fixtures: par simples e fronteiras de data/sistema/estado |
| R2  | Recusas por complexidade e relações incompatíveis são explícitas     | Fixtures triplas, singleton, alias, merged e pendência ativa         |
| R3  | Default e `--dry-run` entregam contadores sem mutação/login          | Management command real; antes/depois de linhas, timestamps e filas  |
| R4  | Ajuda e documentação descrevem somente a capacidade disponível       | `--help` executável e seção inicial do runbook                       |

## Expected blast radius

Novo serviço restrito em `apps/patients/`, novo comando
`apps/ingestion/management/commands/remediate_stale_admission_pairs.py`,
testes de planejamento/comando e início de
`docs/operations/stale-admission-pair-remediation.md`.

O registry existente pode ser consultado; não redesenhar suas disposições.
Preservar planner/caps históricos, matching e canary. Não mudar schema,
workers ou writers. Arquivo adicional necessário exige justificativa no
relatório; expansão material exige escalada.

## Failing-before plan

TDD de comportamento na superfície CLI: um par sintético e exclusões devem
produzir as contagens esperadas; inicialmente o comando está ausente.
Registrar essa falha executável de comando, não apenas `ImportError` de API
nova. Para regras determinísticas, RED de seleção/limite antes da solução.

## Implementation constraints

Aplicar `AGENTS.md` e preservar convenções; menor mudança correta, sem
abstração especulativa. Não usar os números investigados como allowlist.
O limite não mede somente merges bem-sucedidos. Nenhuma tentativa de reparo
de vínculos, escrita de audit ou alteração de frescor cabe neste slice.

Até S2/S4, modos de fonte/apply não podem executar nem simular sucesso:
permanecem indisponíveis ou explicitamente recusados antes de efeitos.
Não implementar stubs que aceitem apply e retornem um dry-run como sucesso.

## Validation

- **Focused:** testes da seleção, exclusões, ordering e comando, com
  comparação dos estados persistidos e defesa contra login acidental.
- **Project gates:** `AGENTS.md` §4 e tarefas 1.4; unit oficial, integração
  do comando no container e markdown lint são obrigatórios.
- **Runtime/verification:** CLI Django real em banco de teste sintético e
  `uv run python manage.py remediate_stale_admission_pairs --help`;
  host-only é diagnóstico, não substitui o gate oficial.

## Acceptance criteria

- [ ] R1: apenas pares de D1 aparecem, deterministicamente e sob o limite.
- [ ] R2: todas as exclusões são contadas sem reparar ou mutar seus alvos.
- [ ] R3: default/dry-run não alteram dados, timestamps, filas ou fonte.
- [ ] R4: ajuda e runbook correspondem ao comando entregue e seus limites.

## Escalation conditions

Retornar `BLOCKED_NEEDS_DECISION` se o contrato contradisser o código, exigir
nova decisão clínica/produto/arquitetura, migração, mudança pública não
prevista, relaxamento de segurança ou expansão material de escopo. Não
reinterpretar D1 para aumentar o número de elegíveis.

## Evidence report

Produzir `/tmp/sirhosp-slice-RSDP-S1-report.md`, conforme `AGENTS.md` §13:
status, R1–R4 → evidência, arquivos/motivos, RED e GREEN, comandos/exit status,
verification, desvios de blast radius, levers, riscos e decisões pendentes.
Não duplicar o diff nem incluir dados reais.

## Worker handoff

Implementar somente este slice quando aprovado. Reconstruir contexto pelas
referências; produzir failing-before, menor implementação correta, gates e
relatório. Não atualizar tasks, criar commit/push/merge/archive, delegar ou
iniciar outro slice. Se bloquear, retornar `BLOCKED_NEEDS_DECISION`; senão,
`READY_FOR_REVIEW` e
`REPORT_PATH=/tmp/sirhosp-slice-RSDP-S1-report.md`.
