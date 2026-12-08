# PMDS-S1 — Indicadores hospitalares na página dedicada

## Identidade e objetivo

Change: `add-post-medical-discharge-sector-indicators`.
Tasks: [grupo 1](../tasks.md#1-s1--indicadores-hospitalares-na-página-dedicada).
Entregar página autenticada com o mês anterior completo, indicadores
hospitalares verificáveis, cobertura temporal e explicação das unidades.
Dependências: nenhuma implementação anterior desta change.

## Ler primeiro

- `AGENTS.md` e `PROJECT_CONTEXT.md`.
- [Proposal](../proposal.md), [design D1–D3](../design.md), D8 e D9.
- [Spec](../specs/post-medical-discharge-indicators/spec.md): página,
  coorte, elegibilidade, unidades, quantis e leitura agregada.
- `apps/discharges/models.py` e `extraction_service.py`.
- `apps/services_portal/views.py`, `urls.py` e
  `templates/services_portal/discharge_chart.html` dentro dessa app.
- `tests/integration/test_discharge_indicators.py` e
  `test_portal_entry_auth.py`.

## Requisitos e evidências planejadas

- **R1:** selecionar saída por calendário Bahia, somando intervalo completo.
  Evidência: teste de virada de mês e saída às 00h05 local.
- **R2:** 4 × 6h = 24 horas-leito = 1 dia-leito; quantis e equivalência
  respeitam D3 (incluindo guarda `T <= 0` tornando `L` indisponível).
  Evidência: unitários numéricos, inclusive P90 interpolado e `T <= 0`.
- **R3:** zero válido, horário ausente e intervalo negativo têm tratamentos
  distintos. Evidência: partição de sete registros prevista na spec.
- **R4:** página exige login, mostra denominadores e metodologia sem payload
  nominal ou escrita. Evidência: integração HTTP e inspeção do HTML/contexto.
- **R5:** sem altas e sem intervalos válidos são estados diferentes de zero
  verdadeiro. Evidência: HTTP dos três estados com fixtures sintéticas.

## Expected blast radius

- Novo `apps/discharges/indicators.py`, view fina/rota e template dedicado
  em `apps/services_portal/`.
- `tests/unit/test_post_medical_discharge_indicators.py` e
  `tests/integration/test_post_medical_discharge_indicators.py`.
- Preservar modelos, scraping, reconciliação e página atual de altas.
  Não implementar antecipadamente atribuição setorial ou gráfico.
- Arquivos adicionais necessários devem ser justificados no relatório.

## Failing-before plan

Escrever testes do cálculo e HTTP antes da implementação; registrar RED
por comportamento ausente, incluindo rota ainda inexistente. O caso de
24 horas-leito deve tornar erro de unidade impossível de passar despercebido.
Executar GREEN após a menor mudança correta.

## Constraints específicas

Seguir as Engineering Policies em `AGENTS.md`. Toda regra analítica fica
fora de view/template; somente agregados atravessam a fronteira de renderização.
Neste slice, a página cobre o mês anterior, sem expor controles ainda não
implementados. Comparação e demais filtros são entregues em S3.
Sem migração, materialização, permissão nova, escrita clínica ou produção.

## Validation e runtime evidence

- Foco: testes R1–R5 em PostgreSQL e testes puros de unidades/quantis.
- Gate aplicável: check, unitários, lint, typecheck e integração pelos
  comandos oficiais de `AGENTS.md`.
- Verification: registrar respostas HTTP autenticadas renderizadas sobre
  os cenários sintéticos; metodologia e números devem concordar.
- Markdown alterado passa no lint do projeto.

## Acceptance criteria

- [ ] R1 e R2 demonstrados com valores esperados, sem arredondamento precoce.
- [ ] R3 e R5 distinguem ausência, exclusão, zero e cobertura.
- [ ] R4 demonstra autenticação, cache privado e contexto apenas agregado.
- [ ] As fontes permanecem inalteradas e a análise cabe no domínio de leitura.
- [ ] RED/GREEN e comandos oficiais constam do relatório.

## Escalonamento

Retornar `BLOCKED_NEEDS_DECISION` se o contrato contradisser o código,
se forem necessárias migração, nova fonte, mudança de autorização ou
ampliação material de arquitetura/escopo. Não escolher outra fórmula.

## Relatório e handoff

Produzir `/tmp/sirhosp-slice-PMDS-S1-report.md` conforme `AGENTS.md`,
com R1–R5 → evidências, arquivos, RED/GREEN, comandos/exit status, HTTP
renderizado, desvios de escopo, levers e pendências reais.

Implementar somente este slice após aprovação, reconstruindo o contexto
pelas referências. Não marcar tasks, commit, push, merge, archive ou iniciar
outro slice. Finalizar com `READY_FOR_REVIEW` e caminho do relatório,
ou com o bloqueio documentado.
