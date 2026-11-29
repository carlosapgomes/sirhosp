# Slice UPA-DEDUP-001 — Deduplicação determinística por prontuário na foto upstream (v1.2)

## Identity

- Change: `deduplicate-upstream-photo-by-prontuario`.
- Slice: `UPA-DEDUP-001`.
- Tasks: grupo 1 de `tasks.md` (itens 1.1–1.4).
- Depende de: nenhuma dependência interna (baseado em `apps/upstream_api/` v1.1).

## Objective

Garantir que `GET /api/v1/inpatients/current` emita no máximo uma entrada por
`prontuario` por ciclo, aplicando a regra determinística aprovada em
`apps/upstream_api/photo.py` sem alterar `CensusSnapshot`, extração ou
consumidores internos, com observabilidade agregada sanitizada e documentação
v1.2 atualizada.

## Read first

- `AGENTS.md`.
- `openspec/changes/deduplicate-upstream-photo-by-prontuario/proposal.md`.
- `openspec/changes/deduplicate-upstream-photo-by-prontuario/design.md`.
- `openspec/changes/deduplicate-upstream-photo-by-prontuario/specs/upstream-read-api/spec.md`.
- `apps/upstream_api/photo.py` e `apps/upstream_api/views.py`.
- `tests/unit/test_upstream_api_photo_query.py` e
  `tests/integration/test_upstream_api_photo_http.py`.
- `docs/upstream-api.md` (Seção 4).

Follow the repository engineering policy in `AGENTS.md` and preserve existing
conventions. Prefer the smallest correct change; avoid speculative abstraction
and unrelated refactoring.

## Requirements

| ID  | Requisito                                                                                                                                                                                       | Evidência planejada                                             |
| --- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| R1  | Unicidade por `prontuario.strip()` com ordem de precedência: `occupied` → maior `source_movement_at` → maior `source_admission_at` → `leito` não vazio → `especialidade` não vazia → maior `pk` | Testes unitários de todas as ramificações + integração HTTP     |
| R2  | Opção A para `nome` divergente não vazio (colapsa pela mesma regra, responde `200`); validação D10 (`nome` vazio → `500`) roda antes da deduplicação sobre todas as linhas do ciclo             | Testes unitários e de integração HTTP                           |
| R3  | Ordenação final de wire `(setor, setor_codigo, leito, prontuario, pk)`, `row_count == len(patients)`, envelope JSON inalterado e nenhuma mutação em `CensusSnapshot`                            | Testes de integração HTTP (incluindo polls repetidos idênticos) |
| R4  | Log `INFO` em `apps.upstream_api` apenas quando `dropped_total > 0`, contendo somente `cycle_seq` e os contadores inteiros agregados, sem PHI (`prontuario`, `nome`, `leito`)                   | Teste com `caplog` verificando campos exatos e ausência de PHI  |
| R5  | `docs/upstream-api.md` atualizado para o contrato v1.2 e aprovado no lint de Markdown                                                                                                           | `./scripts/markdown-lint.sh` verde                              |

## Expected blast radius

Superfícies esperadas:

- `apps/upstream_api/photo.py`.
- `tests/unit/test_upstream_api_photo_query.py`.
- `tests/integration/test_upstream_api_photo_http.py`.
- `docs/upstream-api.md`.

Superfícies sensíveis / fora de escopo sem escalada:

- `automation/source_system/current_inpatients/extract_census.py`.
- `apps/census/models.py`, `apps/census/services.py`, `apps/census/occupancy.py`,
  `apps/census/management/commands/extract_census.py`.
- `apps/upstream_api/auth.py`, `apps/upstream_api/demographics.py`,
  `apps/upstream_api/access_log.py`, `apps/upstream_api/errors.py`.
- Migrations, settings, compose files ou gunicorn config.

Arquivo adicional só com justificativa no relatório.

## Failing-before plan

1. Teste unitário em `tests/unit/test_upstream_api_photo_query.py` com duas
   linhas de mesmo `prontuario` e `source_admission_at` divergente falha porque
   `build_current_photo()` hoje retorna ambas as linhas.
2. Teste de transferência (mesmo `prontuario`, dois leitos,
   `source_movement_at` divergente) falha pelo mesmo motivo.
3. Teste de log agregado sanitizado falha porque nenhum log de deduplicação é
   emitido.

## Implementation constraints

- Não alterar o schema JSON da resposta (`captured_at`, `cycle_seq`,
  `row_count`, `patients`).
- Não mutar nem filtrar `CensusSnapshot` no banco; a deduplicação ocorre em
  memória sobre o conjunto de linhas de paciente do run servido.
- Comparar datetimes sempre como timezone-aware (ex.: sentinel
  `datetime.min.replace(tzinfo=timezone.utc)`).
- Não registrar `prontuario`, `nome`, `leito`, `setor` ou timestamps no log de
  deduplicação.
- Nenhuma migration e nenhuma dependência nova.

## Validation

### Focused validation

```bash
./scripts/test-in-container.sh check
./scripts/test-in-container.sh unit
./scripts/test-in-container.sh integration
./scripts/test-in-container.sh lint
./scripts/test-in-container.sh typecheck
./scripts/markdown-lint.sh
```

Diagnóstico local opcional (não substitui o gate em container):

```bash
uv run pytest -q tests/unit/test_upstream_api_photo_query.py
```

### Project-required gates

Seguir `AGENTS.md`; o gate final (`./scripts/test-in-container.sh quality-gate`
e `integration`) será executado pelo controller após o aceite deste slice.

### Runtime/verification evidence

Testes de integração HTTP através da stack real de middlewares do Django
(`Client`) em container comprovando: resposta `200` com prontuários únicos,
`row_count` consistente, estabilidade entre polls repetidos, `500` em `nome`
vazio mesmo com duplicata válida, e log sanitizado sem PHI. Sem Playwright; sem
dados clínicos reais.

## Acceptance criteria

- [x] R1: todas as regras de precedência cobertas por testes unitários e
      integração verdes.
- [x] R2: `nome` divergente não vazio colapsa com `200`; `nome` vazio ainda
      falha fechado com `500`.
- [x] R3: ordem de wire estável, `row_count == len(patients)`, payload
      inalterado em repeats e `CensusSnapshot` intacto.
- [x] R4: log agregado sanitizado emitido somente quando `dropped_total > 0` e
      comprovadamente sem PHI.
- [x] R5: `docs/upstream-api.md` atualizado e `./scripts/markdown-lint.sh`
      passando sem erros.

## Escalation conditions

Retornar `BLOCKED_NEEDS_DECISION` se:

- for necessário alterar `CensusSnapshot`, extração, ocupação ou envelope JSON;
- algum teste fora de `upstream_api` quebrar por efeito colateral inesperado;
- surgir requisito adicional de contrato ou privacidade não previsto no design.

## Evidence report

Caminho: `/tmp/sirhosp-slice-UPA-DEDUP-001-report.md`. Seguir relatório
obrigatório de `AGENTS.md` (requirements → evidence, RED/GREEN, arquivos,
comandos/exit, verification, desvios, riscos). Sem dados reais.

## Worker handoff

Implement only this approved slice.
Treat the slice and referenced OpenSpec artifacts as the implementation contract.
Reconstruct context from the listed files; do not rely on prior conversation.
Follow the repository engineering policy.
Produce failing-before evidence, implement the smallest correct change, run focused validation, and produce the required evidence report.
Do not update `tasks.md`, commit, push, merge, archive, or start another slice.
If a new decision is required, stop with `BLOCKED_NEEDS_DECISION` and evidence.
Otherwise finish with `READY_FOR_REVIEW` and `REPORT_PATH=/tmp/sirhosp-slice-UPA-DEDUP-001-report.md`.
