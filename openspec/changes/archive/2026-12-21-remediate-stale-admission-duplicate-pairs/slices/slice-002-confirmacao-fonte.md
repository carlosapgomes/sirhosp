# RSDP-S2 — Conferência fresca sem persistência

## Identity e objetivo

- Change: `remediate-stale-admission-duplicate-pairs`.
- Tasks: [grupo 2](../tasks.md#2-rsdp-s2--confirmação-na-fonte-sem-persistência).
- Estado: proposto; executar após RSDP-S1 aceito e este contrato aprovado.
- Entrega: `--confirm-source --limit N` confere pares na fonte e apresenta
  decisões sanitizadas, sem persistir dados nem habilitar apply.

## Read first

- `AGENTS.md`, `PROJECT_CONTEXT.md` e `openspec/config.yaml` na raiz.
- [Proposal](../proposal.md), [design D2, D3, D4 e D7](../design.md).
- [Delta duplicatas](../specs/admission-duplicate-resolution/spec.md):
  confirmação sem ingestão, evidência completa/compatível e privacidade.
- [Delta backfill](../specs/admission-reconciliation-backfill/spec.md):
  limite de candidatos e contenção da operação.
- [S1](slice-001-planejamento-local.md) e o serviço/comando efetivamente
  entregues por ele; localizar seus testes no commit aceito.
- `apps/ingestion/extractors/legacy_navigation.py`: leitura de tabela,
  normalização e `_read_and_build_snapshot`.
- `apps/ingestion/extractors/real_handle_bridge.py`,
  `persistent_extraction_adapter.py`, `legacy_session_bootstrap.py` e
  `playwright_session_handle.py` no mesmo diretório: navegação e lifecycle.
- `apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py`:
  montagem operacional de sessão como referência, não API privada reutilizável.
- `tests/unit/test_admission_snapshot.py`, `test_persistent_extraction_adapter.py`
  e `test_persistent_worker_command.py`: fixtures/doubles existentes.

## Requirements e evidência

| ID  | Comportamento                                                     | Evidência planejada                                                                   |
| --- | ----------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| R1  | A CLI chama provedor one-shot com perfil exclusivo e cleanup      | Integração do comando e doubles de sessão, incluindo erro de bootstrap                |
| R2  | Identidade e completude precedem a decisão de unicidade           | DOM sintético: tabela inteira, páginas adicionais, total divergente e linhas perdidas |
| R3  | Um episódio fechado na data e período exatos, com frescor válido  | Testes da decisão com zero/um/vários episódios, precisão e relógio controlado         |
| R4  | Conferência não persiste, não usa writer/fallback nem agenda jobs | Banco e filas intactos; fronteiras de persistência protegidas no teste                |
| R5  | Limite, lock e erros impedem trabalho ilimitado ou vazamento      | Contenção real no banco, contagem de candidatos e sentinelas sintéticas no output/log |

## Expected blast radius

Comando/serviço de S1, novo provedor em `apps/ingestion/extractors/`,
ajustes pontuais de extração necessários para atestar completude, testes de
DOM/decisão/comando e runbook incremental. O domínio recebe resultado
normalizado; não deve depender de seletores ou objetos Playwright.

Não alterar extração regular, políticas de matching, workers, schema,
`conclusive_no_exit` ou backfill geral. Reuso de helpers é permitido;
refactor amplo ou novo framework de navegação não é. Justificar arquivos
adicionais no relatório; escalar expansão material.

## Failing-before plan

RED pela CLI: `--confirm-source` deve conferir um par sintético pelo provedor
injetado, mas S1 ainda não oferece esse modo. Acrescentar RED comportamental
para lista parcial que parece única, paciente errado, período divergente,
captura expirada/futura/anterior à inspeção e erro contendo sentinela privada.
Não aceitar como única evidência falha de importação de símbolo novo.

## Implementation constraints

Seguir `AGENTS.md`, preservando convenções e menor mudança correta.
Completude não decorre de `len(snapshot)`; a política de D3 recusa páginas
adicionais em vez de implementar paginação. Não preencher precisão ausente.

Captura e dados de paciente vivem apenas na memória do runtime autorizado.
Os testes usam DOMs sintéticos e não fazem login real. Não criar JSONs,
screenshots, traces ou dumps de pacientes. Falhas sistêmicas abortam;
recusas por candidato não provocam refill além de N. Não instanciar o
command do worker nem chamar `persist_admissions_snapshot`.

`--apply` continua indisponível/recusado antes de login e escrita. S3/S4 não
podem ser antecipados para provar o modo read-only.

## Validation

- **Focused:** CLI → provedor → validação → contadores, com parsing real e
  DOM sintético; não mockar a própria decisão de completude/unicidade.
- **Project gates:** `AGENTS.md` §4 e tarefa 2.4: unit oficial, integração do
  comando no container e markdown lint; regressões do extrator se alterado.
- **Runtime/verification:** invocação Django em banco de teste, provedor
  exercitado com DOM/sessão sintéticos; comprovar zero mudanças persistidas
  e zero follow-ups. Nenhuma verificação no portal real é autorizada.

## Acceptance criteria

- [ ] R1: perfil/lifecycle corretos também em caminhos de erro.
- [ ] R2: captura parcial, paginada ou de identidade incerta nunca confirma.
- [ ] R3: somente o episódio compatível e fresco confirma; sem hora inventada.
- [ ] R4: dados, timestamps, audits e filas permanecem inalterados.
- [ ] R5: contenção/limite e sanitização demonstrados por execução.

## Escalation conditions

Retornar `BLOCKED_NEEDS_DECISION` ante conflito entre contrato e navegação
real, necessidade de nova decisão de produto/arquitetura/compatibilidade,
migração, nova implicação clínica/privacidade ou expansão material. Não
reduzir a prova de identidade/completude para obter uma confirmação verde.

## Evidence report

`/tmp/sirhosp-slice-RSDP-S2-report.md`, segundo `AGENTS.md` §13: status,
R1–R5 → evidência, arquivos/motivos, RED/GREEN, comandos/exit status,
verification, desvios, levers e riscos/decisões. Sem dados reais ou diff
copiado para o relatório.

## Worker handoff

Implementar somente este slice quando aprovado, a partir das referências.
Produzir RED, menor mudança correta, validações e relatório. Não atualizar
tasks, criar commit/push/merge/archive, delegar ou iniciar outro slice.
Retornar `BLOCKED_NEEDS_DECISION` com evidência se necessário; caso contrário,
`READY_FOR_REVIEW` e
`REPORT_PATH=/tmp/sirhosp-slice-RSDP-S2-report.md`.
