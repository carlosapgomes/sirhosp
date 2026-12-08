# PMDS-S2 — Atribuição histórica e comparação por setor

## Identidade e objetivo

Change: `add-post-medical-discharge-sector-indicators`.
Tasks: [grupo 2](../tasks.md#2-s2--setores-históricos-e-cobertura-reconciliável).
Entregar setor operacional, perdas de atribuição e comparação hospitalar na
página do mês anterior. Dependência: PMDS-S1 aceito.

## Ler primeiro

- `AGENTS.md`, `PROJECT_CONTEXT.md`, [proposal](../proposal.md).
- [Design D4–D6 e D9](../design.md).
- [Spec](../specs/post-medical-discharge-indicators/spec.md): atribuição
  histórica, setor operacional, cobertura e seleção setorial.
- Módulo e testes de indicadores entregues por S1.
- `apps/census/models.py`, `apps/census/services.py`:
  `validate_snapshot_completeness`, `resolve_single_census_run`.
- `apps/statistics_reports/events.py` e `selection.py`, apenas como
  referência de semântica; não reutilizar sua exigência de ocupação oficial.
- `tests/integration/test_pending_items_browser.py` e assets fixados.

## Requisitos e evidências planejadas

- **R1:** vínculo (`reconciled`/`already_reconciled`, não mesclado) e
  fotografia elegível (`bed_status=occupied`, normalizada com `strip()`)
  delimitam a última posição. Evidência: integração com paciente de outra
  internação, `reconciliation_status` fora da allowlist (ex.: `pending`,
  `conflict`, `invalid_exit_datetime`), internação mesclada, início ausente,
  execução falha, fotografia parcial e proveniência misturada.
- **R2:** última posição ambígua permanece desconhecida, sem recuo
  conveniente. Evidência: censo anterior único e último com duas posições.
- **R3:** código operacional é a chave, sem catálogo atual ou especialidade.
  Evidência: cadastro Bed vazio, censo atual divergente e códigos distintos
  com mesmo nome/grupo de capacidade; preservar linhas separadas.
- **R4:** N/V/S/A, desconhecidos e defasagem aparecem na página e reconciliam.
  Evidência: exemplo 10/8/9/7 e soma das linhas igual ao total hospitalar.
- **R5:** seleção setorial (inclusive `Setor não identificado` via chave
  dedicada distinta de hospital inteiro) não redefine hospital de referência
  nem requer leito do relatório. Evidência: duas unidades sintéticas,
  seleção de desconhecidos e saída sem leito.
- **R6:** solução valida elegibilidade e resolve posições em lote no SQL,
  não cria consultas por alta nem por fotografia (`O(fotografias)`), e não
  escreve nas fontes. Evidência: coortes 10/100 com fotografias
  compartilhadas e variação de número de fotografias distintas, queries
  registradas e planos PostgreSQL sintéticos.
- **R7:** usuário consegue selecionar setor e interpretar a cobertura.
  Evidência: jornada Playwright real, com login e dados inteiramente sintéticos.

## Expected blast radius

- Módulo de leitura de indicadores; se necessário, módulo coeso de atribuição
  ao lado dele, sem framework genérico.
- View/template dedicado, testes unitários/integração e novo
  `tests/integration/test_post_medical_discharge_browser.py`.
- Pequena extração/reutilização de seam pública em `apps/census/` somente
  se necessária para manter uma regra única; justificar no relatório.
- Sem alteração de catálogo, PatientMovement, relatórios materializados,
  reconciliação, modelos, índices ou produtores.

## Failing-before plan

Escrever regressões R1–R6 antes de atribuir setores; registrar resultado
ainda indisponível ou incorreto. O cenário de duas posições deve falhar
se a implementação escolher arbitrariamente uma. A jornada deve comprovar
a ausência dos controles setoriais antes da mudança.

## Constraints específicas

Aplicar D4 literalmente, sem cortes novos de 24/72h e sem mapeamento atual.
Aceitar apenas `reconciliation_status` em `{"reconciled", "already_reconciled"}`
e internação não mesclada (`merged_into` nulo). Normalizar `prontuario`,
`setor_codigo`, `setor` e `leito` com `strip()` e filtrar `bed_status = occupied`.
Verificar fotografia inteira em lote no SQL; nunca considerar completa apenas
a projeção filtrada por pacientes da coorte nem iterar fotografia a fotografia
em Python. Não importar helper privado estatístico. Linhas idênticas podem
colapsar; posições conflitantes não. Explicar inferência e transferências na
própria entrega. Persisted pre-calculation na captura do censo permanece fora
desta change somente leitura (apenas caminho de escalonamento futuro se a
escala exigir).

## Validation e runtime evidence

- Foco: R1–R6 em PostgreSQL e R7 em `live_server` + Playwright.
- Gates oficiais aplicáveis em `AGENTS.md`; integração inclui a jornada,
  sem transformar falta de browser/assets em skip aprovado.
- Assets e fixtures sintéticos; bloquear rede externa no browser.
- Evidência: filtro real, tabela, desconhecidos e limites metodológicos
  visíveis; anexar somente screenshot sintético se necessário.
- Demonstrar escala e leitura sem disparar extração/reconciliação.
- Lint Markdown para qualquer documentação alterada.

## Acceptance criteria

- [ ] R1–R3 cobrem cada bloqueio e independência de mapas atuais.
- [ ] R4 reconcilia totais, horas e duas dimensões de qualidade.
- [ ] R5 e R7 funcionam no produto com referência hospitalar preservada.
- [ ] R6 tem evidência de consultas em lote e nenhuma mutação.
- [ ] Metodologia identifica setor inferido, defasagem e não causalidade.

## Escalonamento

Retornar `BLOCKED_NEEDS_DECISION` se precisar de migração/materialização,
nova fonte, novo matching clínico ou mudança nas regras de setor/completude.
Gates ou browser indisponíveis são bloqueio de infraestrutura, não aceite.

## Relatório e handoff

Produzir `/tmp/sirhosp-slice-PMDS-S2-report.md` conforme `AGENTS.md`,
com R1–R7 → evidências, RED/GREEN, comandos/exit status, queries/plano
sintéticos, browser, arquivos/desvios, levers e pendências reais.

Implementar somente este slice aprovado, usando referências e não a conversa.
Não marcar tasks, commit, push, merge, archive ou iniciar S3. Finalizar com
`READY_FOR_REVIEW` e caminho do relatório, ou bloqueio documentado.
