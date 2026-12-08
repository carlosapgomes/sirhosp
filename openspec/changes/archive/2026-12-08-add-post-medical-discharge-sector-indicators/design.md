# Design

## Context

Motivação e limites de produto: [proposal.md](proposal.md). Contrato:
[spec da capacidade](specs/post-medical-discharge-indicators/spec.md).

Fontes e convenções já verificadas:

- `apps/discharges/extraction_service.py`: colunas G (`Alta Medica`) e I
  (`Saida`) do XLS; persistência de `alta_em`, `saida_em` e `leito`.
- `apps/discharges/models.py`: horários opcionais; vínculo com `Admission`;
  não há setor no registro e não há versão histórica de sua extração.
- `apps/census/models.py`: fotografias com `setor_codigo`, `setor`, leito,
  prontuário, instante e execução; cadastro `Bed` não versiona sua lotação.
- `apps/census/services.py`: `validate_snapshot_completeness` e
  `resolve_single_census_run` são fronteiras públicas de cobertura/proveniência.
- `apps/statistics_reports/events.py`: saída pode ter setor inferido da
  última posição censitária, sem afirmar localização exata no evento.
- `apps/statistics_reports/selection.py`: sua aceitação exige também medição
  oficial de ocupação; isso é necessário ao relatório estatístico, mas
  não deve ser requisito novo para esta leitura de posições históricas.
- `apps/services_portal/views.py`, `urls.py` e `discharge_chart.html`:
  página de altas autenticada, Bootstrap e Chart.js, com análises existentes.
- `tests/integration/test_pending_items_browser.py`: precedente de
  `live_server`, login real, Playwright e assets locais fixados.

A investigação de produção foi somente leitura e agregada. Encontrou
horários ausentes, intervalos negativos, cadastro `Bed` vazio e posições
censitárias recentes úteis. A consulta exploratória não aplicou todos os
gates de completude/proveniência e não é certificação de cobertura futura.
Não copiar dados clínicos para fixtures nem depender daquela sessão remota.

## Goals / Non-Goals

**Goals:**

- Projeção reproduzível sobre fontes existentes, sem alterar seus estados.
- Fórmulas, seleção temporal e atribuição setorial testáveis fora da view.
- Separar perdas temporais de perdas de atribuição e preservar desconhecidos.

**Non-Goals:**

- Introduzir modelo persistido, migração, infraestrutura ou agendador.
- Reutilizar as fronteiras do dia estatístico como janela desta análise.
- Reinterpretar grupos oficiais de capacidade ou reconstruir trajetórias.

## Decisions

### D1. Serviço de leitura no domínio de altas

Adicionar um módulo coeso, inicialmente `apps/discharges/indicators.py`,
com cálculo puro sobre entradas normalizadas e composição de consultas
somente leitura. A view apenas valida a requisição, chama a projeção e
renderiza. DTOs ou dataclasses pequenos são aceitáveis; não criar framework
analítico, nova app ou API genérica.

Acesso igual às páginas operacionais de altas: `login_required`, GET e
resposta `private, no-store`. Como não haverá conteúdo nominal ou acesso
à fila de reconciliação, não criar permissão nem reutilizar uma permissão
administrativa como barreira incidental. O contexto entregue ao template
já deve ser agregado, sem objetos clínicos ou identificadores de paciente.

Alternativa rejeitada: computar tudo em `views.py`, misturando domínio e UI.

### D2. Coorte pela saída, não contabilidade de ocupação intramês

Uma requisição congela um único `as_of` timezone-aware. Converter datas
locais em limites `[início 00h, dia após fim 00h)` de `America/Bahia` e
limitar o fim a `as_of`. Incluir cada `DischargeRecord` pela sua `saida_em`,
independentemente do status de reconciliação para métricas temporais.
Ausência de saída não pertence à coorte e não recebe data inventada.

Somar o intervalo inteiro `saida_em - alta_em`, inclusive quando a alta
médica ocorreu antes do período selecionado. Não distribuir essa duração
entre meses, semanas ou setores: os resultados são da **coorte de saídas**.
O aviso deve acompanhar a metodologia e os leitos equivalentes.

Alternativa rejeitada: interseccionar os intervalos com o calendário e
incluir pacientes ainda sem saída. Isso seria outra medida, de ocupação
pós-alta em tempo real, e exigiria outro universo e regra de fechamento.

### D3. Fórmulas e estados sem ambiguidade

Para `N` saídas capturadas e `V` intervalos válidos:

- Validade: dois horários presentes e duração não negativa; zero é válido.
- `H = soma(duração_em_segundos) / 3600`, em horas-leito.
- `D = H / 24`, em dias-leito equivalentes.
- `L = D / T`, em leitos equivalentes da coorte.
- `T`: dias civis inclusivos para período completo; no período que inclui
  hoje, segundos entre o início local e `as_of`, divididos por 86.400.
  Quando `T <= 0` (por exemplo, `as_of` exatamente às `00:00:00` locais no
  início de `current_month` ou de `custom` `[hoje, hoje]`), `L` fica
  indisponível em vez de dividir por zero.
- Mediana e P90: ordenar durações individuais; posição `(n - 1) * q` e
  interpolar linearmente entre vizinhos, com `q = 0,5` e `q = 0,9`.

Calcular com precisão de origem, arredondando somente para apresentação
(uma casa decimal em horas, duas nas equivalências). Não somar números
arredondados de cards ou buckets para obter o total.

`N = 0`: sem altas capturadas; `N > 0, V = 0`: sem intervalos válidos.
Nos dois casos, indicadores de tempo/equivalência são indisponíveis; não
mostrar zero como evidência de ausência de demora. `V > 0` com durações
zero produz zeros reais. Percentual com denominador zero é indisponível.

Alternativa rejeitada: taxa percentual sobre capacidade/pacientes-dia ou
rotular todo intervalo como desperdício comprovado. Não há contrato para
esse denominador, evitabilidade ou meta institucional.

### D4. Posição histórica, sem usar mapeamento de leito atual

Para cada alta, exigir vínculo de internação consistente: paciente do
vínculo corresponde ao prontuário da evidência (comparação após `strip()`),
início conhecido não posterior à saída, internação não mesclada
(`merged_into` nulo) e `reconciliation_status` estritamente na allowlist
`{"reconciled", "already_reconciled"}`. Qualquer outro status (`pending`,
`conflict`, `ambiguous`, `invalid_exit_datetime`, `patient_not_found`,
`admission_not_found`) ou vínculo ausente/mesclado registra o motivo
`vínculo ausente ou inconsistente`; não fazer novo matching clínico.

Buscar fotografias (`bed_status = "occupied"`) em que o paciente aparece
(prontuário após `strip()`), com instante no intervalo fechado
`[admission_date, saida_em]`. Fotografia elegível exige:

1. `IngestionRun.intent = census_extraction` e `status = succeeded`;
2. exatamente um instante de captura nessa execução;
3. fotografia completa pelo gate público de cobertura setorial
   (`MINIMUM_CENSUS_SECTORS`);
4. todas as linhas daquele instante pertencem à mesma execução não nula,
   conforme a fronteira pública de proveniência.

A validação dessas condições sobre fotografias candidatas deve ocorrer em
**lote no SQL** (agregação agrupada por execução/instante sobre toda a
fotografia, nunca iterando fotografia a fotografia em Python), mantendo
exatamente a mesma regra pública de `apps/census/services.py`. Não exigir
`OccupancyMeasurement`, versão de capacidade ou relatório estatístico
materializado; não importar helper privado do módulo estatístico nem criar
uma segunda regra divergente de completude.

Selecionar a fotografia elegível mais recente **em que o paciente aparece**.
Normalizar `setor_codigo`, `setor` e `leito` com `strip()` antes de comparar
ou colapsar linhas: linhas idênticas podem ser colapsadas, mas duas posições
distintas `(setor_codigo, setor, leito)` tornam a atribuição ambígua. Não
recuar a uma posição anterior mais conveniente. Fotografias posteriores à
saída, anteriores à admissão, parciais ou sem proveniência não são
evidência. Código do setor vazio após `strip()` também produz desconhecido,
sem inferir por nome.

Não introduzir corte arbitrário de 24h ou 72h: aqueles limites eram recortes
exploratórios, não uma política institucional acordada. Expor a maior
defasagem observação-saída por setor e no conjunto, com aviso de inferência;
a idade não transforma a observação em localização confirmada.

Alternativas rejeitadas: `Admission.ward` mutável, censo mais recente,
`Bed.ward`, prefixos do leito, especialidade ou nova consulta ao legado.

### D5. Setor operacional é a chave histórica da fonte

Agrupar por `setor_codigo` após trim, preservando códigos distintos, mesmo
quando compartilham capacidade ou nome. Não dividir um setor físico por
idade nem consolidar os códigos de Cardio/CO segundo catálogo de capacidade.
O nome apresentado será o observado mais recentemente nas evidências
atribuídas da própria janela, com desempate determinístico pelo nome; o
código permanece visível. Não usar alias de uma versão futura do catálogo.

Todas as durações da alta pertencem ao último setor observado, sem fracionar
transferências. Texto obrigatório: associação ao setor de saída inferido,
não prova de causa nem de responsabilidade exclusiva da equipe.

### D6. Qualidade é independente da métrica de tempo

Em cada escopo, retornar `N`, `V`, `S` (setor conhecido) e `A` (ambos).
Exibir `V/N`, `S/N`, `A/N` com numeradores; em linha setorial, cobertura
é intervalos válidos / altas atribuídas àquele setor. A linha desconhecida
participa da reconciliação e conserva seus intervalos válidos.

Partição temporal: válido, alta médica ausente, ordem temporal negativa.
Partição setorial com motivo primário por alta: vínculo ausente ou
inconsistente, sem início válido, sem fotografia elegível, posição ambígua,
código ausente, identificado. Cada dimensão soma `N`; não somar perdas de
dimensões diferentes como se fossem exclusões mutuamente exclusivas.

Referência hospitalar usa todos os intervalos válidos, inclusive setor
desconhecido, sem média de medianas nem filtro setorial incidental.

### D7. Períodos e comparação explicitamente delimitados

Uma seleção de período governa todos os cards, tabela e gráfico. Presets:

- `previous_month` (padrão): último mês civil completo;
- `current_month`: primeiro dia do mês até `as_of`, parcial;
- `last_90_days`: 90 dias completos terminando ontem;
- `last_12_months`: 12 meses civis completos terminando no mês anterior;
- `custom`: datas inicial e final inclusivas, até hoje e no máximo 366 dias.

Agrupamento `weekly` (padrão) ou `monthly`. Semanas iniciam segunda;
intersectar buckets com a janela selecionada e marcar bordas incompletas.
Tendência principal: mediana em horas, com `V`, `N` e cobertura no tooltip
ou tabela equivalente. Ao selecionar setor (inclusive `Setor não
identificado`, selecionável por valor sentinela dedicado na querystring,
distinto de `""` para hospital inteiro), manter linha hospitalar do mesmo
período/bucket. Buckets sem intervalos válidos mantêm valor nulo. A tabela
acessível de tendência deve apresentar visão mais completa que o gráfico:
para cada bucket, `N`, `V`, cobertura temporal (`V/N`), mediana (e mediana
hospitalar quando houver filtro setorial), `P90`, `horas-leito` /
`dias-leito equivalentes` (`D`) e `leitos equivalentes` (`L`, usando a
duração efetiva `T` do bucket intersectado com a janela, indisponível quando
`T <= 0` ou `V = 0`).

Comparação: mês anterior padrão compara com o mês civil precedente;
outros períodos completos com a janela imediatamente anterior de igual
número de dias. Mesmo filtro de setor; indisponibilidade anterior é
explícita. Em períodos parciais, não produzir delta contra período completo.
Não criar uma segunda janela implícita para o gráfico: para tendência de
12 meses, selecionar o preset correspondente.

Filtros explícitos inválidos retornam erro de formulário, sem consulta
analítica: preset/agrupamento desconhecido, ausência de uma data customizada,
data impossível, futuro, ordem invertida ou limite excedido. Setor inexistente
na coorte recebe erro claro, não troca silenciosa por hospital inteiro,
oferecendo link/ação direta para limpar apenas o filtro de setor mantendo o
período selecionado.

### D8. Página enxuta e entrada contextual

Nova rota `services_portal:post_medical_discharge_indicators`, template
próprio e link de retorno às altas. Conteúdo:

1. período, datas efetivas, agrupamento e setor;
2. cards de mediana/P90, dias-leito, leitos equivalentes e cobertura;
3. tabela por setor com `N`, `V`, cobertura, mediana/P90, dias-leito,
   leitos equivalentes e defasagem máxima da evidência;
4. tendência e tabela acessível de seus valores;
5. metodologia e perdas, sem ranking moral, metas ou semáforos.

O resumo compacto na página atual usa o mês anterior, rotulado, mostra
mediana e `V/N` e aponta à nova página nesse mesmo preset. Ele executa
apenas a projeção temporal (`S1`), sem acionar a resolução histórica de
`CensusSnapshot` (`S2`). Não herdar silenciosamente o `?dias=` do gráfico
de volume nem duplicar todos os cards.

### D9. Consultas limitadas e verificação reutilizando o que existe

Filtrar saídas por intervalo antes de carregar dados; selecionar somente
campos necessários e relações vinculadas. Resolver posições e aceitação
de fotografias em lote, com reaproveitamento por execução, não uma cadeia
de consultas por paciente. Não varrer toda a tabela de censos por requisição
nem carregar texto clínico ou deixar avaliações de queryset no template.

Teste de escala deve confrontar coortes sintéticas de 10 e 100 altas e
também o crescimento do número de fotografias candidatas distintas (refletindo
janelas como `last_90_days` e `last_12_months`), registrando queries e plano
PostgreSQL de consultas relevantes: o número de consultas deve permanecer
limitado em lote, sem crescer linearmente por alta nem por fotografia
(`O(fotografias)`). Sem promessa de SLA baseada na investigação
exploratória. Se a evidência exigir persistência de elegibilidade pré-calculada
na captura do censo (com backfill histórico), migração/índice ou
materialização, escalar antes de ampliar o design em uma change separada;
não inserir infraestrutura ou migração incidentalmente nesta change somente
leitura.

Criar jornada Playwright local com `live_server` e banco sintético seguindo
o precedente existente. Reutilizar fixtures de assets; incluir Chart.js
fixado se ainda não disponível, sem simular sua API. Não executar a suíte
do portal implantado nem acessar produção como parte dos gates.

## Risks / Trade-offs

- Censo anterior não garante setor exato na saída → rotular inferência,
  mostrar defasagem e não repartir responsabilidade entre setores.
- Censos antigos incompletos reduzem cobertura → desconhecidos explícitos;
  nunca aplicar mapa atual ao passado para melhorar artificialmente a taxa.
- Coorte atravessa meses → explicar que equivalência não é ocupação física
  intramês, mantendo a regra integral também nos buckets e comparações.
- Setores têm perfis e volumes diferentes → mostrar quantis e `N`, sem
  conclusão causal ou julgamento automático pelo total.
- Fontes podem ser corrigidas posteriormente → informar `as_of`; esta
  projeção é recalculada, não um fechamento imutável de qualidade.
- Consulta histórica pode ser custosa → limite de janela, validação e
  atribuição em lote no SQL, teste de escala (altas e fotografias) e
  escalonamento para change separada de pré-calculo/índice caso falte seam
  eficiente sem migração.

## Migration Plan

Sem migração ou alteração de scraping, jobs, banco clínico ou operação.
Após implementação aceita, a publicação segue autorização separada.
Rollback: reverter código/rota/template e resumo contextual, sem desfazer
ou recalcular qualquer dado clínico. Nenhuma ativação em produção é parte
desta change de implementação.

## Referências de unidades

- Estudo de tempo ordem de alta-saída:
  [Use of Lean Healthcare to Improve Hospital Throughput and Reduce LOS](https://pmc.ncbi.nlm.nih.gov/articles/PMC8476052/).
- Exemplo publicado de dias-leito e leitos por dia:
  [Development and Validation of a Machine Learning Model to Aid Discharge Processes for Inpatient Surgical Care](https://pmc.ncbi.nlm.nih.gov/articles/PMC6991195/).

Essas fontes sustentam formas de apresentação, não validam a identidade
entre assinatura do sumário, prontidão clínica e evitabilidade local.
