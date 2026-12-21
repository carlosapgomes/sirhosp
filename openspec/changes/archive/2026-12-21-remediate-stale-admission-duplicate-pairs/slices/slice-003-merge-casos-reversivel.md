# RSDP-S3 — Merge confirmado com casos reversíveis

## Identity e objetivo

- Change: `remediate-stale-admission-duplicate-pairs`.
- Tasks: [grupo 3](../tasks.md#3-rsdp-s3--merge-e-conclusão-reversível-dos-casos).
- Estado: proposto; depende de RSDP-S2 aceito e aprovação deste contrato.
- Entrega: um merge opt-in resolve os casos do par e sua reversão restaura
  casos, internações e relações como uma operação transacional verificável.

## Read first

- `AGENTS.md`, `PROJECT_CONTEXT.md` e `openspec/config.yaml` na raiz.
- [Proposal](../proposal.md), [design D1, D3, D5 e D6](../design.md).
- [Delta stale](../specs/stale-admission-detection/spec.md), integralmente.
- [Delta duplicatas](../specs/admission-duplicate-resolution/spec.md):
  propriedade canônica, confirmação e privacidade.
- [Delta backfill](../specs/admission-reconciliation-backfill/spec.md):
  audit reversível e compatibilidade histórica.
- [S2](slice-002-confirmacao-fonte.md) e o provedor/decisão entregues:
  não confundir objeto `AdmissionSourceConfirmation` com prova suficiente.
- `apps/patients/admission_merge.py`: merge, registry KEEP/REPOINT, criação
  de audit, precondições de rollback e reversão.
- `apps/patients/models.py`: `StaleAdmissionCase`, `AdmissionMergeOperation`.
- `apps/census/stale_admissions.py`: resolução atual e freeze de merged.
- `apps/patients/backfill.py`,
  `apps/ingestion/management/commands/rollback_admission_reconciliation.py`,
  `tests/unit/test_admission_merge.py`, `test_stale_admission_detection.py`
  e `tests/integration/test_admission_reconciliation_backfill_commands.py`.

## Requirements e evidência

| ID  | Comportamento                                                          | Evidência planejada                                                       |
| --- | ---------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| R1  | Opt-in resolve casos abertos das duas linhas como `exit_confirmed`     | Merge real no banco nos dois sentidos de escolha canônica                 |
| R2  | Menor PK, registry/aliases, FKs KEEP e casos já resolvidos preservados | Antes/depois com eventos e relações reais sintéticas                      |
| R3  | Audit nasce com transições versionadas sob `stale_cases`               | Conteúdo estrutural no audit; erro injetado prova atomicidade             |
| R4  | Rollback restaura casos e merge juntos; drift recusa integralmente     | Operação e CLI de rollback reais; caso novo/removido/reparentado/alterado |
| R5  | Callers sem opt-in e payloads antigos mantêm comportamento             | Regressões do merge/rollback legado e do sweep normal                     |

## Expected blast radius

`apps/patients/admission_merge.py`, serviço restrito de remediação se
necessário, testes de merge/rollback e comando de reversão, runbook com a
fronteira de reversibilidade. Ajustes pontuais em `backfill.py` somente para
integrar a reversão sem mudar a seleção/caps históricos.

Não alterar schema, razões do enum, FK dos casos, registry global KEEP,
política de pending items ou matching. Não fazer alterações cosméticas no
worker/sweep. Justificar arquivos adicionais; escalar expansão material.

## Failing-before plan

TDD: executar merge com confirmação sintética válida e exigir conclusão dos
casos de ambas as linhas; o comportamento atual deixa casos abertos.
Registrar esse RED, não somente a inexistência de um argumento opt-in.
Depois, exigir restauração dos casos e recusa por drift no rollback antes
de implementar a extensão. Nenhum dado real é necessário.

## Implementation constraints

Seguir `AGENTS.md`, preservando convenções e menor mudança correta.
O opt-in é explícito; o modo default não muda. Usar a razão existente
`exit_confirmed`, sem apagar casos ou mudar suas FKs. Casos já resolvidos
ficam intocados. Casos fora do par não são abrangidos.

Transições integram o audit na criação, dentro da transação do merge, sob a
entrada existente `stale_cases`; não adicionar chave superior incompatível
com o registry nem editar o audit depois. Rollback verifica propriedade,
estado e conjunto de casos do par, com locks, antes de reversão; preserva
as regras legadas de alias e payloads sem a extensão.

Usar a confirmação validada por S2 no cenário integrado sintético; não
fabricar frescor com timestamps de internação. Pares excluídos por D1 não
podem ser usados para contornar as precondições de remediação. A CLI nova
continua sem apply até S4; a entrega deste slice é a operação de domínio
completa e reversível, não um batch parcial liberado ao operador.

## Validation

- **Focused:** provedor sintético de S2 → validação → merge real → audit →
  rollback real, com conteúdo clínico sintético e ambos os sentidos do par.
  Provar conservação de vínculos, conclusão da fila e restauração.
- **Project gates:** `AGENTS.md` §4 e tarefa 3.4: unit oficial, integração
  transacional/comando no container e markdown lint. Incluir regressões do
  registry, aliases, payloads antigos e ausência de opt-in.
- **Runtime/verification:** CLI existente de reversão em fixtures, conforme
  `uv run python manage.py rollback_admission_reconciliation --batch UUID`;
  nenhuma execução em produção. Falha de um item não deixa reversão parcial.

## Acceptance criteria

- [ ] R1: casos das duas linhas resolvidos no mesmo commit do merge.
- [ ] R2: relações, aliases, FK KEEP e casos anteriores preservados.
- [ ] R3: audit completo na criação; falha deixa zero mutações parciais.
- [ ] R4: reversão íntegra ou recusa por drift, incluindo o conjunto de casos.
- [ ] R5: comportamento legado confirmado e apply da nova CLI não liberado.

## Escalation conditions

Retornar `BLOCKED_NEEDS_DECISION` se for necessário novo estado/razão,
migração, mudar ownership KEEP, enfraquecer rollback, encerrar pendência
clínica excluída ou alterar semântica clínica/segurança. Também parar por
conflito de contrato, nova decisão arquitetural/compatibilidade ou expansão
material. Não prometer reversão que o estado registrado não suporta.

## Evidence report

`/tmp/sirhosp-slice-RSDP-S3-report.md`, conforme `AGENTS.md` §13: status,
R1–R5 → evidência, arquivos/motivos, RED/GREEN, comandos/exit status,
verification transacional, desvios, levers, riscos/decisões. Sem dados reais
ou repetição do diff.

## Worker handoff

Implementar somente este slice aprovado a partir das referências. Produzir
failing-before, menor mudança correta, gates e relatório. Não atualizar
tasks, criar commit/push/merge/archive, delegar ou avançar outro slice.
Retornar `BLOCKED_NEEDS_DECISION` com evidência se necessário; senão,
`READY_FOR_REVIEW` e
`REPORT_PATH=/tmp/sirhosp-slice-RSDP-S3-report.md`.
