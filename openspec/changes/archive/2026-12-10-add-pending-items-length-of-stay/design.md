# Design

## Context

Ver motivação e escopo em `proposal.md`. Este design é necessário para fixar a
semântica da duração e da ordenação compartilhada antes da implementação.

Estado observado no repositório:

- `queries.resolve_current_cut` escolhe a última foto, deduplica ocupações e
  resolve uma única internação canônica aberta por paciente; `CurrentOccupation`
  ainda não transporta duração.
- `CensusSnapshot.tempo_internacao` já é inteiro opcional e
  `Admission.admission_date` já é um instante opcional.
- `services_portal.views._build_censo_context` prioriza a duração do censo e
  usa a entrada como fallback. É referência de convenção, não uma dependência
  que o módulo de pendências deva importar.
- As duas views GET usam `parse_aggregate_filters`, `base_current_items`,
  `apply_aggregate_filters` e `apply_time_bounds`. O link de exportação copia
  `request.GET.urlencode`; o XLSX deliberadamente ignora `view` e `page`.
- `tempo_asc` e `tempo_desc` medem a pendência. Grupos usam mínimo/máximo das
  durações correspondentes; a exportação usa a ordem por pendência.
- `export.py`, testes unitários, endpoints e jornadas browser fixam 23 colunas,
  e alguns testes identificam linhas pelos IDs que serão removidos.

A inspeção confirma o compartilhamento do filtro, mas não equivale a execução
atual dos testes ou verificação do portal implantado.

## Goals / Non-Goals

**Goals:** resolver a duração uma única vez por ocupação incluída; consumir o
mesmo inteiro opcional na página, ordenação e XLSX; preservar o pipeline de
filtros e tornar sua paridade verificável de ponta a ponta.

**Non-Goals:** ver `proposal.md`. Em particular, não unificar/refatorar o censo
com o portal de pendências, não redesenhar identidade/recorte e não criar
infraestrutura genérica de exportação ou verificação.

## Decisions

### D1 — Duração compartilhada, não persistida

Estender minimamente o recorte compartilhado em `queries.py` para carregar o
inteiro opcional de dias por internação atual. Resolver com os dados em lote já
consultados, incluindo os campos necessários nas seleções existentes; evitar
consultas por paciente ou por pendência. Uma pequena função determinística no
mesmo módulo pode isolar a precedência e o cálculo para teste.

Ordem de resolução, usando um único instante de referência por requisição:

1. Usar `tempo_internacao` não negativo da linha da foto atual já selecionada
   para a ocupação. Zero é um valor conhecido.
2. Se ausente ou negativo, calcular a diferença entre a data civil local do
   instante de referência e a data civil local de `admission_date` da única
   internação canônica aberta resolvida.
3. Se a entrada estiver ausente ou sua data civil local for posterior a hoje,
   usar `None`. Não normalizar para zero, não produzir duração negativa e não
   procurar episódio anterior.

Usar o fuso institucional do Django tanto para hoje quanto para a entrada;
fixar o relógio em testes próximos à meia-noite. Não incrementar a duração
informada pelo censo para compensar idade da foto: ela é o valor daquela foto,
cuja captura já aparece na página. Repetições equivalentes usam a primeira linha
por PK, como os demais campos do resolver, sem nova regra de elegibilidade.

**Alternativas rejeitadas:** calcular sempre pela entrada poderia divergir da
fonte já usada no censo; usar apenas a foto perderia fallback útil; derivar
em cada template/exportador duplicaria regra; persistir duração exigiria
atualização contínua e migração sem necessidade.

### D2 — Exibição junto à identificação nas duas visões

Nas visões por paciente e por pendência, transportar a duração em `_group_card`
e `_item_row`. Mostrar `Tempo de internação: N dias` junto ao registro ou na
linha anterior à unidade atual; para um dia usar `1 dia`. Mostrar
`Tempo de internação: Não informado` para `None`.

Não usar teste de truthiness para duração, pois zero não é ausência. Não
substituir a coluna de tempo em aberto nem alterar a entrada já exibida.
Manter o layout responsivo existente, sem impor uma nova coluna larga nas
tabelas HTML.

**Alternativa rejeitada:** exibir só no grupo deixaria a visão por pendência
sem o contexto solicitado.

### D3 — Duas opções novas, com ordenação estável

Acrescentar ao parâmetro GET `ordenar` os valores `internacao_asc` e
`internacao_desc`, com rótulos `Tempo de internação crescente` e
`Tempo de internação decrescente`. Não reutilizar `tempo_asc` ou `tempo_desc`.

- Ordenar numericamente os conhecidos; separar ausentes para deixá-los ao
  final nos dois sentidos, sem inverter os desempates por acidente.
- Empates preservam as chaves padrão existentes: unidade/leito/paciente e,
  conforme a visão, criação/PK da pendência ou ID da internação no grupo.
- Na visão por paciente, ordenar grupos pela duração da internação; manter
  pendências internas em ordem padrão de criação/PK.
- Na visão por pendência e no XLSX, ordenar itens pela duração da respectiva
  internação e desempatar pela chave padrão por item.
- Aplicar filtros antes de ordenar e ordenar antes de paginar. Links de modo,
  paginação e exportação preservam `ordenar` e os filtros aplicados.
- Não alterar ordenação padrão, regras das duas opções antigas, limites
  `min_dias`/`max_dias` ou indicadores.

A nova ordenação por item é entregue já no primeiro slice pelo sorter
compartilhado, inclusive ao exportar no layout antigo durante essa etapa.
O layout definitivo e a evidência completa do XLSX pertencem ao segundo slice.

**Alternativas rejeitadas:** ordenar texto causaria 100 antes de 2; inverter a
lista inteira moveria ausentes para o início e inverteria empates; ordenar
só a página produziria resultado global incorreto.

### D4 — Layout do XLSX de 22 colunas

Atualizar `EXPORT_HEADERS` e a montagem das linhas em `views_export.py`
conjuntamente, conforme a ordem completa de PP-08 no delta. Remover somente os
dois IDs do arquivo, sem remover IDs de modelos, URLs, histórico ou logs.

A duração vai entre Nome e Unidade atual como inteiro nativo ou célula vazia.
As demais células mantêm tipos e proteções existentes: registro textual com
zeros iniciais, textos literais contra fórmulas, datas nativas, detalhes por
aplicabilidade, autoria e horário institucional. AutoFiltro deve cobrir
`A:V` e o cabeçalho permanecer fixo em `A2`, inclusive com resultado vazio.
Atualizar comentários/docstrings que ainda prometem 23 colunas.

**Alternativas rejeitadas:** manter IDs ocultos não atende à remoção; exportar
`12 dias` como texto prejudica análise numérica; manter dois layouts aumenta
escopo e não foi solicitado.

### D5 — Filtro vigente é o aplicado via GET

Preservar a seleção compartilhada; não criar segunda lógica de filtragem no
exportador. O botão usa a URL aplicada e não campos alterados sem submissão.
O XLSX contém todos os itens correspondentes, sem agrupar várias pendências em
uma célula e sem restringir à página visível.

A igualdade da seleção independe da representação visual. O XLSX segue a ordem
da visão por pendência, não promete reproduzir a sequência visual do modo
agrupado. Cada download refaz o recorte sobre o estado atual, sem snapshot
persistido e sem promessa de atomicidade entre duas requisições.

Na implementação, caracterizar o comportamento existente antes de modificar o
layout. A ausência de defeito atual nos filtros não exige teste artificialmente
RED: registrar a caracterização passando. Produzir RED real para o campo,
novas opções de ordenação e novo layout.

**Alternativas rejeitadas:** serializar somente o HTML visível perderia outras
páginas; filtrar por campos não submetidos diverge da listagem; congelar estado
entre requisições exigiria persistência e contrato novos.

### D6 — Dois slices verticais e evidência existente

1. `LOS-PEND-S1`: resolver, apresentar e ordenar a duração nas duas visões,
   com teste de queries/HTTP e jornada browser de leitura e ordenação.
2. `LOS-PEND-S2`: entregar o XLSX de 22 colunas e comprovar filtros e nova
   ordenação pelo link real e download com dataset sintético multipágina.

A decomposição é por comportamento utilizável, não por camada. Não criar slice
isolado só de testes ou backend. `tasks.md` aponta para cada contrato.

Usar `tests/integration/test_pending_items_browser.py`: já oferece
`live_server`, PostgreSQL de teste, login real, Playwright, assets locais e
leitura de download por openpyxl. Estender esse harness, sem novo framework e
sem depender do portal implantado. Verificar desktop e celular.

Os testes que usam IDs exportados deverão identificar registros por marcadores
sintéticos únicos ou tuplas públicas das fixtures, preservando verificações de
seleção exata, exclusão de outro episódio e ausência de duplicatas. Não reduzir
asserts a meras contagens nem apagar cobertura para acomodar o layout.

## Risks / Trade-offs

- [Mudança incompatível do layout] → declarar quebra na proposta e validar a
  ordem completa dos 22 cabeçalhos, não só a presença do novo campo.
- [Valores da foto e cálculo local diferem] → D1 fixa precedência; testar foto
  divergente, zero, fallback, virada de data e ausência/futuro.
- [Campos nulos afetam ordem ou desaparecem] → testar conhecidos e ausentes
  misturados em ambos os sentidos e assegurar ausência de exclusão nova.
- [Paridade aparente só por contagem] → comparar seleção exata com marcadores
  únicos e combinar filtros que excluem outras pendências do mesmo paciente.
- [Estado muda entre tela e download] → D5 limita a garantia ao mesmo estado;
  testes controlam dataset e relógio, sem alegar snapshot de produção.
- [Browser indisponível] → registrar bloqueio de infraestrutura conforme
  `AGENTS.md`; não substituir evidência runtime por testes unitários ou skips.

## Migration Plan

Sem migração de schema/dados, mudanças de scraping, FSM, jobs ou configuração
operacional. O efeito clínico é apenas a exposição/ordenação explícita da duração
já disponível; não há recomendação clínica automatizada ou reclassificação de
pendências. Permissões, auditabilidade e recorte conservador ficam inalterados.

Após aprovação do plano, executar e revisar S1 e S2 em sequência. Os gates de
`AGENTS.md` aplicam-se, com integração separada obrigatória para endpoints,
persistência consultada e browser; o gate final não a substitui.

Publicação e deploy exigem autorização própria. Na comunicação de entrega,
registrar a remoção dos IDs e a nova ordem de colunas. Rollback de código retorna
ao comportamento/layout anterior sem reversão de dados. Nenhuma nova
infraestrutura, serviço ou dependência é necessária na fase 1.
