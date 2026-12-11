# S1 — Consultar e ordenar o tempo de internação

## Identity

- ID: `LOS-PEND-S1`.
- Change: `add-pending-items-length-of-stay`.
- Task: [1.1](../tasks.md#1-s1--tempo-de-internação-no-painel).
- Dependência: nenhuma implementação anterior desta change.
- Estado: contrato proposto; executar somente após aprovação.

## Objective

Permitir consultar e ordenar numericamente a duração da internação em ambas as
visões de `/pendencias/`, preservando filtros e comportamentos existentes.

## Read first

- `AGENTS.md`, `PROJECT_CONTEXT.md` e `openspec/config.yaml` na raiz.
- [Proposal](../proposal.md) e [design D1–D3 e D6](../design.md).
- [Delta PP-11/PP-12](../specs/pending-items-portal/spec.md).
- `openspec/specs/pending-items-portal/spec.md`, PP-02/03/04/07/09.
- `apps/pending_items/queries.py` e `views_aggregate.py`.
- `apps/pending_items/templates/pending_items/aggregate.html`.
- `apps/pending_items/views_export.py`, consumidor do sorter compartilhado.
- `apps/census/models.py`, `CensusSnapshot.tempo_internacao`;
  `apps/patients/models.py`, `Admission.admission_date`.
- `apps/services_portal/views.py`, `_build_censo_context`, somente referência.
- `tests/unit/test_pending_items_queries.py`;
  `tests/integration/test_pending_items_portal.py`;
  `tests/integration/test_pending_items_browser.py` e
  `tests/integration/test_pending_items_export.py`.

## Requirements e evidência planejada

| ID  | Comportamento e fonte                                                                            | Evidência planejada                                                                                                        |
| --- | ------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------- |
| R1  | Duração única por ocupação, precedência/fallback/fuso e ausência conforme PP-11/D1               | Queries com relógio fixo, foto divergente/antiga, zero, fallback, entrada ausente/futura, negativo e repetição equivalente |
| R2  | Campo legível junto à identificação nas duas visões, sem confundir com tempo em aberto, PP-11/D2 | HTTP e browser desktop/celular com zero, um dia, vários dias e Não informado                                               |
| R3  | Duas opções novas, ordem numérica global, ausentes ao final e empates estáveis, PP-12/D3         | Queries/HTTP com 0, 2, 10, 100, empates, ausentes e mais de uma página nas duas visões                                     |
| R4  | Filtros/ordenação sobrevivem a troca de modo, paginação e link de exportação, PP-12              | Navegação real e inspeção dos parâmetros do link; sorter por item refletido no XLSX ainda antigo                           |
| R5  | Sem alteração do recorte, indicadores, opções antigas ou limites temporais, PP-02/04/07          | Regressões existentes e fixtures que separam idade da pendência e tempo de internação                                      |

## Expected blast radius

- `apps/pending_items/queries.py`, `views_aggregate.py` e
  `templates/pending_items/aggregate.html`.
- Testes de queries, portal, browser e uma regressão de ordenação no endpoint
  de exportação existente.
- Ajustes mínimos em consumidores/construtores do recorte caso o novo campo
  ou o instante de referência os afetem; justificar no relatório.

Não alterar banco, ingestão, permissões, FSM, identidade conservadora ou página
de censo. A exportação mantém as 23 colunas neste slice; sua nova ordenação
advém do sorter compartilhado, sem antecipar o layout de S2.

## Failing-before plan

Aplicar RED → GREEN → REFACTOR nas seams existentes:

1. Acrescentar casos ao teste de queries/HTTP para duração normalizada e
   aceitação de `internacao_asc`/`internacao_desc`; registrar falha pela ausência
   do valor ou pela ordenação antiga/padrão.
2. Registrar falha de cenário HTTP/browser por ausência do rótulo/opções na
   página, antes de alterar view/template.
3. Manter caracterizações já verdes do recorte e da ordenação por tempo em
   aberto; não fabricar falha nesses comportamentos preservados.

## Implementation constraints

Seguir a política de engenharia de `AGENTS.md` e as convenções existentes;
preferir a menor mudança correta, sem abstrações especulativas ou refactors
não relacionados.

Aplicar D1–D3 sem duplicar cálculo em templates/views. Obter dados em lote e
usar o mesmo instante de referência por requisição. O novo campo ausente não
pode excluir pacientes ou entrar nos indicadores de idade das pendências.
Não transformar `tempo_asc`/`tempo_desc` em duração da internação.

## Validation

### Focused validation

Cobrir R1–R5 nos arquivos referenciados, incluindo desempates nos dois sentidos,
mais de `AGGREGATE_PER_PAGE` grupos e itens e grupo com várias pendências
correspondentes sem split entre páginas. Executar os caminhos oficiais `unit`
e `integration` definidos em `AGENTS.md`; não aceitar execução host-only como
gate. Inspecionar a ausência de queries por paciente/pendência na resolução.

### Project-required gates

Aplicar gates pertinentes e revisão independente de `AGENTS.md`. O gate final
transversal é responsabilidade do controller, não substitui a validação de S1.

### Runtime / verification evidence

Estender o harness existente de Playwright com `live_server` e fixtures
sintéticas. Fazer login de leitor, visualizar as durações, aplicar cada nova
ordenação, trocar as visões, navegar entre páginas e conferir filtros/seleção.
Repetir a identificação em viewport móvel e verificar ausência de overflow
global novo. Não é necessário usar o portal implantado nem dados de produção.

## Acceptance criteria

- [ ] R1: regra de D1 demonstrada, inclusive zero, fallback local e desconhecido.
- [ ] R2: ambas as visões exibem duração junto à identificação em desktop/celular.
- [ ] R3: novas opções ordenam o conjunto completo com nulos/empates corretos.
- [ ] R4: navegação e exportação preservam filtros e a nova ordenação por item.
- [ ] R5: regressões de recorte, indicadores, opções antigas e limites passam.
- [ ] RED/GREEN, validações e jornada real estão registradas no relatório.

## Escalation conditions

Parar com `BLOCKED_NEEDS_DECISION` se houver contradição no contrato, nova decisão
de produto/arquitetura, expansão material de escopo, alteração de compatibilidade
não prevista, necessidade de migração/persistência/FSM ou nova implicação de
segurança, privacidade, integridade ou comportamento clínico. Impossibilidade
de obter a evidência runtime também bloqueia; não substituir por skip.

## Evidence report

Produzir `/tmp/sirhosp-slice-LOS-PEND-S1-report.md` conforme `AGENTS.md`, com
status, R1–R5 → evidência, arquivos alterados, RED/GREEN, comandos e resultados,
evidência runtime, desvios de blast radius, levers identificados e riscos ou
decisões pendentes reais. Não duplicar o Git diff.

## Worker handoff

Quando autorizado, implementar somente este slice aprovado a partir das
referências, sem depender da conversa anterior. Produzir failing-before,
menor mudança correta, validações e relatório. Não atualizar `tasks.md`, criar
commit, push, merge, archive, delegação aninhada ou iniciar outro slice.
Se surgir decisão nova, retornar `BLOCKED_NEEDS_DECISION` com evidências;
caso contrário, `READY_FOR_REVIEW` e
`REPORT_PATH=/tmp/sirhosp-slice-LOS-PEND-S1-report.md`.
