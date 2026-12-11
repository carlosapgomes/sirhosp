# S2 — Exportar duração e preservar o recorte filtrado

## Identity

- ID: `LOS-PEND-S2`.
- Change: `add-pending-items-length-of-stay`.
- Task: [2.1](../tasks.md#2-s2--xlsx-e-paridade-dos-filtros).
- Dependência: `LOS-PEND-S1` aceito.
- Estado: contrato proposto; executar somente após aprovação.

## Objective

Entregar o XLSX com duração numérica, sem IDs técnicos, e comprovar por download
real que a seleção exportada corresponde aos filtros aplicados no painel.

## Read first

- `AGENTS.md`, `PROJECT_CONTEXT.md` e `openspec/config.yaml` na raiz.
- [Proposal](../proposal.md) e [design D1 e D3–D6](../design.md).
- [Delta PP-08/PP-11/PP-12](../specs/pending-items-portal/spec.md).
- [Contrato S1](slice-001-tempo-internacao-no-painel.md) e seu relatório aceito,
  como evidência auxiliar, não substituto da inspeção do código.
- `openspec/specs/pending-items-portal/spec.md`, PP-02/04/05/09.
- `apps/pending_items/export.py`, `views_export.py`, `queries.py`,
  `views_aggregate.py` e `templates/pending_items/aggregate.html`.
- `tests/unit/test_pending_items_export.py`;
  `tests/integration/test_pending_items_export.py`,
  `test_pending_items_portal.py` e `test_pending_items_browser.py`.

## Requirements e evidência planejada

| ID  | Comportamento e fonte                                                                              | Evidência planejada                                                                                                              |
| --- | -------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| R1  | Exatos 22 cabeçalhos e duração entre Nome e Unidade atual, sem os dois IDs, PP-08/D4               | Teste unitário, endpoint e download aberto com openpyxl, comparando a sequência completa                                         |
| R2  | Duração inteira ou vazia, igual ao valor da página, PP-11/D1/D4                                    | Casos de fonte divergente, zero, fallback e desconhecido com relógio fixo                                                        |
| R3  | Todos os filtros aplicados preservados, uma linha por correspondência e todas as páginas, PP-08/D5 | Paridade exata painel/XLSX com marcadores sintéticos, modos e página variados e filtros isolados/combinados                      |
| R4  | Nova ordenação numérica do sorter por item, com ausentes/empates, PP-12/D3                         | Endpoints nos dois sentidos e download a partir da ordenação aplicada nas duas visões                                            |
| R5  | Filtros inválidos/vazios não ampliam resultado; botão usa GET aplicado, PP-08/D5                   | Integração com vazio/combinação incompatível e browser com alteração não submetida no formulário                                 |
| R6  | Proteções/tipos e usabilidade existentes preservados, PP-08/09                                     | Regressões de texto literal, datas, detalhes, autoria, cache, autorização, ausência de histórico/resíduos e AutoFiltro/cabeçalho |

## Expected blast radius

- `apps/pending_items/export.py` e `views_export.py`.
- Testes unitários, endpoints e browser de exportação; adaptar fixtures e
  helpers que dependam dos IDs e das 23 colunas antigas.
- Ajuste mínimo no link/template ou pipeline compartilhado somente se uma
  falha de paridade for demonstrada; registrar causa e justificativa.

Não mudar modelos, URLs/IDs internos, migrações, catálogo, histórico, FSM,
permissões, primeira unidade, semântica de tempo em aberto ou recorte clínico.
A única quebra de layout aprovada é D4. Não criar endpoint/layout paralelo.

## Failing-before plan

1. Antes de alterar o exportador, testar o cabeçalho novo completo e células
   de duração; registrar RED pela presença dos IDs/ausência da coluna ou do
   valor, não por erro artificial de fixture ou infraestrutura.
2. Caracterizar a seleção filtrada atual com marcadores sintéticos: os filtros
   já são compartilhados e podem passar antes da mudança. Registrar isso
   honestamente; corrigir somente defeito reproduzido dentro do contrato.
3. Executar RED → GREEN → REFACTOR nos testes de layout/tipagem; preservar a
   cobertura das proteções anteriores ao adaptar os identificadores de teste.

## Implementation constraints

Seguir a política de engenharia de `AGENTS.md` e preservar as convenções;
preferir a menor mudança correta, sem abstrações especulativas ou refactors
não relacionados.

Consumir a duração resolvida em S1; não recalculá-la no exportador. Usar as
mesmas funções de recorte/filtros/ordenação que o painel. Preservar os
parâmetros aplicados, ignorando somente a representação e paginação do XLSX.

Remover dependência dos IDs exportados nas fixtures sem reduzir cobertura:
comparar seleção e multiplicidade por marcadores públicos únicos, não apenas
quantidade de linhas. Atualizar expectativas e docstrings antigas de 23 colunas.

## Validation

### Focused validation

Executar os caminhos oficiais `unit` e `integration` de `AGENTS.md`, cobrindo
os testes de exportação e jornadas browser. Matriz mínima de paridade:

- Status padrão/selecionado/todos; unidade/leito e especialidade;
  categoria/tipo; criador; atualizador humano e Sistema; limites mínimo/máximo
  de tempo em aberto. Cobrir isolados e pelo menos uma combinação restritiva
  com distractores que falhem em cada critério, inclusive no mesmo paciente.
- Mesmos critérios em `view=patients` e `view=items`, `page=1` e outra página,
  com mais de `AGGREGATE_PER_PAGE` correspondências; comparar seleção exata.
- Categoria/tipo incompatíveis, ID inválido, limites negativos/invertidos e
  filtro válido sem resultado: somente cabeçalho, sem fallback irrestrito.
- Durações 0, 2, 10, 100, empates e ausentes nos dois sentidos; retorno numérico
  igual à página sob o mesmo dataset e relógio.
- Recorte sem censo, repetição equivalente, internação anterior, saída
  confirmada e casos ambíguos; manter os mesmos excluídos do painel/XLSX.

Para autoria Sistema, preservar a distinção entre fixture isolada de rótulo e
saída confirmada real, que retira a internação do recorte. Não reabrir episódio
artificialmente para fazê-lo entrar no download.

### Project-required gates

Aplicar os gates pertinentes, Markdown e revisão independente de `AGENTS.md`.
O controller executa o gate final transversal e integração separada no estado
final; não substituir esta validação por resultados anteriores a reparos.

### Runtime / verification evidence

Estender `TestExportJourney` ou cenário equivalente no harness existente:
login de leitor, aplicar filtros e nova ordenação, conferir correspondências,
navegar para outra página e baixar pelo botão real. Abrir o download com
openpyxl e comparar cabeçalho, seleção/multiplicidade, duração e sequência
esperada; repetir nas duas visões e nos dois sentidos de ordenação.

Demonstrar ainda que mudar um campo sem aplicar não altera o filtro do link,
e que um resultado vazio baixa somente o cabeçalho. Em viewport móvel,
confirmar identificação e acesso ao botão de exportação. Usar exclusivamente
fixtures sintéticas e `live_server`; não exige Microsoft Excel nem acesso ao
portal implantado.

## Acceptance criteria

- [ ] R1: download contém exatamente as 22 colunas especificadas, sem os dois IDs.
- [ ] R2: duração numérica/vazia coincide com a página, inclusive zero e fallback.
- [ ] R3: matriz demonstra seleção exata em ambos os modos e além da página visível.
- [ ] R4: nova ordenação do XLSX coincide com a visão por pendência nos dois sentidos.
- [ ] R5: inválidos/vazios não ampliam seleção; formulário não aplicado não muda GET.
- [ ] R6: datas, textos, detalhes, segurança e usabilidade continuam corretos.
- [ ] RED/GREEN, regressões e download real estão registrados no relatório.

## Escalation conditions

Parar com `BLOCKED_NEEDS_DECISION` diante de contradição, decisão nova de produto
ou arquitetura, expansão material de escopo, mudança de compatibilidade além
de D4, persistência/migração/FSM não prevista ou novo risco clínico, de
segurança, privacidade ou integridade. Impossibilidade de comprovar o download
real é bloqueio de infraestrutura, não aceite parcial ou motivo para skip.

## Evidence report

Produzir `/tmp/sirhosp-slice-LOS-PEND-S2-report.md` conforme `AGENTS.md`: status,
R1–R6 → evidência, arquivos, RED/GREEN, caracterizações já verdes, comandos e
resultados, download/seleção verificados, desvios justificados, levers e riscos
reais. Incluir nota sobre a quebra do layout, sem copiar o Git diff.

## Worker handoff

Quando autorizado, implementar somente este slice aprovado com contexto
reconstruído das referências. Produzir failing-before, menor mudança correta,
validações e relatório. Não atualizar `tasks.md`, criar commit, push, merge,
archive, delegação aninhada ou iniciar outro slice. Se houver decisão nova,
retornar `BLOCKED_NEEDS_DECISION`; caso contrário, `READY_FOR_REVIEW` e
`REPORT_PATH=/tmp/sirhosp-slice-LOS-PEND-S2-report.md`.
