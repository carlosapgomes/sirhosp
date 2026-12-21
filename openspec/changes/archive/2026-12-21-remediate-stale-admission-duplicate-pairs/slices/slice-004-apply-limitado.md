# RSDP-S4 — Apply limitado com canário e rollback de lote

## Identity e objetivo

- Change: `remediate-stale-admission-duplicate-pairs`.
- Tasks: [grupo 4](../tasks.md#4-rsdp-s4--apply-limitado-e-protocolo-operacional).
- Estado: proposto; depende de RSDP-S1–S3 aceitos e deste contrato aprovado.
- Entrega: a CLI aplica o subconjunto confirmado em lote atômico com gates
  de canário, audit identificável, reversão e runbook operacional completo.

## Read first

- `AGENTS.md`, `PROJECT_CONTEXT.md` e `openspec/config.yaml` na raiz.
- [Proposal](../proposal.md), [design D1–D7](../design.md), integralmente.
- [Delta backfill](../specs/admission-reconciliation-backfill/spec.md),
  [delta duplicatas](../specs/admission-duplicate-resolution/spec.md) e
  [delta stale](../specs/stale-admission-detection/spec.md).
- [S1](slice-001-planejamento-local.md), [S2](slice-002-confirmacao-fonte.md),
  [S3](slice-003-merge-casos-reversivel.md) e os serviços/comando efetivamente
  aceitos; integrar essas entregas em vez de reimplementá-las.
- `apps/patients/backfill.py`: contexto de lote, caps, coleta/reversão;
  `apps/patients/reconciliation.py`: `backfill_batch_payload`.
- `apps/ingestion/management/commands/reconcile_admission_history.py` e
  `rollback_admission_reconciliation.py`; `apps/patients/admission_merge.py`.
- `tests/unit/test_admission_reconciliation_backfill.py`,
  `tests/integration/test_admission_reconciliation_backfill_commands.py`.
- `compose.hospital.yml`: serviço Playwright-capable; `deploy/README.md`:
  operação de produtores/workers; runbook incremental de S1–S3.

## Requirements e evidência

| ID  | Comportamento                                                         | Evidência planejada                                                  |
| --- | --------------------------------------------------------------------- | -------------------------------------------------------------------- |
| R1  | Apply valida modo, limit, backup, label e manutenção antes de efeitos | CLI com argumentos ausentes/incompatíveis e spy de login/writer      |
| R2  | Cap cinco; até vinte só com canário desta operação íntegro e atestado | CLI: 5/6/20/21, UUID inexistente/alheio/vazio/revertido              |
| R3  | Recaptura fora de transação, limite de inspeções, lock e revalidação  | Banco transacional + provedor sintético; trabalho ativo, TTL e drift |
| R4  | Subconjunto elegível aplica em um lote ou reverte integralmente       | Sucesso misto com recusas; erro no segundo item; zero elegíveis      |
| R5  | Audit identifica lote/ordem/referências e rollback inclui casos       | CLI apply → audit → rollback real por lote e por operação            |
| R6  | Caps/fluxos históricos, cohorts excluídos e privacidade preservados   | Regressões e sentinelas sintéticas em output/logs                    |
| R7  | Runbook descreve deploy e execução separadamente autorizados          | Exemplos conferidos contra `--help` e verification sintética         |

## Expected blast radius

CLI/serviço da remediação, integração com `backfill.py` e contexto de audit,
testes de comando/transação/regressão e finalização de
`docs/operations/stale-admission-pair-remediation.md`.

Sem timer novo, mudança de Compose/systemd para execução automática,
migração, coleta real ou alterações de matching/sweep. O runtime operacional
existente deve ser referenciado no runbook; mudança de infraestrutura
material requer escalada. Justificar arquivos adicionais necessários.

## Failing-before plan

RED pela CLI real: apply ainda não é oferecido por S1–S3; exigir um lote
sintético elegível com merge+casos auditados. Cobrir antes da implementação
as recusas de autorização/cap, recaptura obrigatória e falha no segundo item
sem escrita parcial. Não usar ausência de import de API nova como único RED.

## Implementation constraints

Seguir `AGENTS.md` e preservar convenções; menor mudança correta.
O limite é de candidatos inspecionados, sem refill. Source-check anterior
não autoriza apply: recapturar e revalidar paciente/data/período/TTL de D3.
Aplicar somente o subconjunto elegível; falha sistêmica impede o lote.

Advisory lock específico não substitui manutenção dos outros writers.
Playwright fora da transação clínica; travar/revalidar todas as linhas e
casos do subconjunto antes dos merges, segundo D4. Detectar terceiro
canônico/estado concorrente, não apenas alterações nos dois PKs originais.

Validar referência ao canário antes do login e escrita. UUID de lote
histórico, vazio ou revertido não libera o cap; não implementar aprovação
humana implícita. Lotes desta operação não elevam o cap geral existente.
Audit nasce com identificação fixa da operação e referências de D4, sem
inserir chave superior que quebre o registry de relações.

Não executar deploy, pause/drain, backup, login real ou apply em produção
para demonstrar este slice. O comando não deve automatizar essas ações.
Nenhum sumário/follow-up é iniciado dentro do lote.

## Validation

- **Focused:** comando real com banco sintético e provedor DOM de S2:
  dry-run → conferência → apply → audit → rollback. Cobrir ambas as ordens
  canônicas e preservação de eventos, aliases e demais relações.
- **Project gates:** `AGENTS.md` §4 e tarefa 4.5: unit e integração completas
  oficiais; markdown lint e validações focadas de lint/types afetadas.
- **Runtime/verification:** executar o percurso CLI acima com fixtures,
  incluindo canário, lote posterior e conflito de reversão. Demonstrar
  redução da fila ativa e restauração integral sem usar produção. Runbook
  explicita imagem imutável, backup conferido, manutenção, checkpoints,
  retomada e limites das afirmações de saúde global.
- **Fechamento da change:** o controller executa o gate final do grupo 5 de
  `tasks.md` no estado final; não confundir gates deste slice com esse aceite.

## Acceptance criteria

- [ ] R1: argumentos inválidos recusam antes de fonte/writes.
- [ ] R2: caps 5/20 e referência ao canário operam sem bypass.
- [ ] R3: recaptura, limite, contenção, active work, TTL e drift provados.
- [ ] R4: atomicidade do lote e sucesso vazio honestos, sem audit fictício.
- [ ] R5: audit e reversão reais incluem todos os casos modificados.
- [ ] R6: caps/fluxos legados e dados excluídos intactos, sem vazamentos.
- [ ] R7: runbook conferido e verification exclusivamente sintética entregue.

## Escalation conditions

Retornar `BLOCKED_NEEDS_DECISION` se houver conflito de spec/design,
necessidade de relaxar identidade/completude/TTL, alteração de persistência,
rollback parcial, nova política clínica/segurança, mudança pública não
prevista, nova arquitetura ou expansão material de escopo. Falta de prova
sintética não autoriza testar em produção ou assumir que o canário passou.

## Evidence report

`/tmp/sirhosp-slice-RSDP-S4-report.md`, conforme `AGENTS.md` §13: status,
R1–R7 → evidência, arquivos/motivos, RED/GREEN, comandos/exit status,
verification CLI/banco, desvios, levers, riscos e decisões. Distinguir o que
foi provado em fixtures do que fica para o operador em produção.

## Worker handoff

Implementar somente este slice aprovado a partir das referências. Produzir
RED, menor mudança correta, gates e relatório. Não atualizar tasks, criar
commit/push/merge/archive, delegar ou executar produção/outro slice.
Retornar `BLOCKED_NEEDS_DECISION` com evidência se necessário; senão,
`READY_FOR_REVIEW` e
`REPORT_PATH=/tmp/sirhosp-slice-RSDP-S4-report.md`.
