# post-medical-discharge-indicators Specification

## Purpose

Permitir à gestão analisar a permanência entre alta médica e saída efetiva
por setor operacional, com unidades equivalentes, seleção de períodos e
limitações de cobertura e atribuição histórica explicitamente apresentadas.

## Requirements

### Requirement: Dedicated operational page preserves existing exit analytics

O portal SHALL oferecer `/painel/altas/permanencia/`, intitulada
`Permanência após alta médica`, somente a usuários autenticados. A página de
altas SHALL oferecer resumo compacto identificado por período e link para a
análise, sem alterar suas séries existentes.

#### Scenario: Authenticated navigation

- **WHEN** um usuário autenticado abre `/painel/altas/`
- **THEN** encontra acesso à nova página e resumo com período e cobertura
- **AND** a página dedicada oferece retorno às altas
- **AND** barras, médias móveis e análises horárias existentes permanecem
  inalteradas

#### Scenario: Anonymous request

- **WHEN** um usuário anônimo tenta abrir a análise
- **THEN** é redirecionado ao login sem receber indicadores

### Requirement: Exit cohort and local calendar define the analytical population

O sistema SHALL selecionar a coorte pela data de saída efetiva em
`America/Bahia`, nunca pela data da alta médica ou execução da extração.
SHALL somar o intervalo completo de cada alta elegível e declarar que os
resultados pertencem à coorte de saídas, não à ocupação física exata de cada
dia do calendário.

#### Scenario: Interval crosses a month boundary

- **WHEN** a alta médica ocorre em 31/01 às 18h e a saída em 01/02 às 06h
- **THEN** fevereiro recebe as 12 horas completas uma única vez
- **AND** janeiro não recebe esse registro
- **AND** a metodologia explica a atribuição integral pela data de saída

#### Scenario: Local boundary and absent exit

- **WHEN** uma saída ocorre às 00h05 locais e outro registro não tem saída
- **THEN** a primeira pertence à nova data local
- **AND** o segundo fica fora da coorte e de seu denominador
- **AND** o sistema não inventa data para incluí-lo

### Requirement: Temporal eligibility excludes missing and negative intervals

Um intervalo SHALL participar dos indicadores somente quando os dois
horários estiverem presentes e a saída não anteceder a alta médica.
Intervalos iguais a zero SHALL ser válidos. O sistema MUST NOT imputar
horários, truncar valores negativos para zero ou extrapolar para registros
excluídos.

#### Scenario: Missing, negative and zero durations

- **WHEN** há quatro altas com duração de 6h, uma sem alta médica, uma com
  intervalo negativo e uma com duração zero
- **THEN** sete altas compõem o denominador e cinco são analisadas
- **AND** a soma é 24 horas-leito
- **AND** uma exclusão sem horário e uma por ordem temporal inválida são
  informadas separadamente

### Requirement: Equivalent units are dimensionally explicit

O sistema SHALL apresentar soma em horas-leito, dias-leito equivalentes
como soma das horas dividida por 24 e leitos equivalentes da coorte como
dias-leito divididos pelos dias do período analisado. SHALL explicar que
não representam vagas simultâneas, ocupação física medida ou capacidade
garantidamente recuperável.

#### Scenario: Four six-hour intervals

- **WHEN** quatro pacientes permanecem seis horas cada após a alta médica
- **THEN** o total é 24 horas-leito e 1 dia-leito equivalente
- **AND** não há divisão adicional pelo número de pacientes ou leitos

#### Scenario: Monthly bed equivalence

- **WHEN** uma coorte de um mês completo de 30 dias soma 7.200 horas-leito
- **THEN** são exibidos 300 dias-leito e 10 leitos equivalentes da coorte
- **AND** o denominador de 30 dias é visível na metodologia

### Requirement: Per-patient distributions support fair operational comparison

O sistema SHALL mostrar mediana e percentil 90 em horas, calculados sobre
intervalos individuais válidos, usando interpolação linear de quantis.
SHALL distinguir demora por paciente de impacto acumulado e MUST NOT
classificar setores como bons ou ruins somente pelo volume total.

#### Scenario: Quantiles use individual records

- **WHEN** as durações válidas são 0h, 6h, 6h e 12h
- **THEN** a mediana é 6h e o percentil 90 é 10,2h
- **AND** a referência hospitalar usa seus próprios registros individuais,
  não a média das medianas setoriais

### Requirement: Historical sector attribution is conservative and traceable

O setor SHALL ser inferido da última posição ocupada, completa e bem sucedida
na internação vinculada antes ou no instante da saída, aceitando apenas
vínculos não mesclados com `reconciliation_status` em `reconciled` ou
`already_reconciled` e identificadores normalizados com `strip()`. Posição
ambígua, vínculo inconsistente ou código ausente SHALL resultar em
`Setor não identificado`. O sistema MUST NOT usar cadastro ou censo atual.

#### Scenario: Unique historical position

- **WHEN** a última posição válida da internação antes da saída identifica
  um único setor e leito
- **THEN** a alta é atribuída ao setor com origem `Último censo antes da saída`
- **AND** o leito vazio no relatório de altas não impede essa atribuição
- **AND** a defasagem entre observação e saída integra a qualidade apresentada

#### Scenario: Ambiguity cannot fall back to an older convenient position

- **WHEN** a última fotografia elegível apresenta o paciente em posições
  distintas, ainda que uma fotografia anterior tenha posição única
- **THEN** a atribuição fica não identificada e a ambiguidade é contada
- **AND** não é escolhida arbitrariamente uma posição ou fotografia anterior

#### Scenario: No reliable admission or historical evidence

- **WHEN** falta vínculo consistente com a internação, falta início
  conhecido, ou não há fotografia elegível dentro dela
- **THEN** a alta fica em `Setor não identificado`, com motivo agregado
- **AND** horários válidos ainda contribuem para os indicadores hospitalares

#### Scenario: Latest census or bed catalog changed

- **WHEN** o leito aparece hoje em outro setor ou o cadastro de leitos está vazio
- **THEN** isso não modifica nem substitui a evidência anterior à saída

### Requirement: Operational source sectors remain distinct from capacity groups

O agrupamento SHALL usar o código histórico do setor operacional, com nome
histórico e código disponíveis na apresentação. MUST NOT deduzir setor por
especialidade, prefixo do leito ou grupo de capacidade. SHALL declarar que
atribuir o intervalo inteiro ao setor associado à saída não reparte
transferências nem comprova responsabilidade exclusiva.

#### Scenario: Different units share a capacity grouping

- **WHEN** dois códigos operacionais pertencem ao mesmo grupo oficial de
  capacidade ou compartilham nome de apresentação
- **THEN** permanecem linhas distintas, identificáveis pelo código

#### Scenario: Transfer after the medical discharge

- **WHEN** há transferência entre alta médica e saída
- **THEN** o intervalo completo continua atribuído ao último setor observado
- **AND** a página explica essa limitação sem apontar causa ou culpado

### Requirement: Coverage reconciles global and sector results

O sistema SHALL mostrar altas capturadas, altas com horários válidos,
altas com setor identificado e altas com ambas as condições, com contagens
e percentuais sobre a coorte. A tabela SHALL incluir setor não identificado,
cobertura temporal por setor e motivos agregados de perda. Totais e horas
setoriais, incluindo desconhecidos, MUST reconciliar com os hospitalares.

#### Scenario: Independent quality dimensions

- **WHEN** dez altas incluem oito com horários válidos, nove com setor e
  sete com ambas as condições
- **THEN** as coberturas são 80%, 90% e 70%, respectivamente
- **AND** cada percentual identifica seu numerador e denominador
- **AND** o setor desconhecido não desaparece dos totais

### Requirement: Calendar presets and custom periods are bounded and explicit

A análise SHALL oferecer mês anterior como padrão, mês atual, últimos 90
dias completos, últimos 12 meses completos e intervalo personalizado de
até 366 dias. Datas e agrupamento SHALL ser validados. Datas futuras,
intervalos invertidos ou acima do limite SHALL produzir erro acionável,
sem consulta analítica ilimitada.

#### Scenario: Complete month default

- **WHEN** a página é aberta sem filtros em 08/12
- **THEN** os indicadores se referem a 01/11 até 30/11
- **AND** mostram comparação com o mês de outubro e datas explícitas

#### Scenario: Partial current period

- **WHEN** o mês atual ou intervalo até hoje é selecionado
- **THEN** dados são limitados ao instante da consulta e identificados como
  parciais, com fuso e horário de atualização
- **AND** o denominador dos leitos equivalentes é o tempo decorrido desde
  o início local, convertido em dias de 24h, e fica explícito (com leitos
  equivalentes indisponíveis quando o tempo decorrido for menor ou igual a
  zero)
- **AND** totais parciais não recebem comparação com período completo

#### Scenario: Invalid filters

- **WHEN** o usuário informa datas inválidas ou futuro ou mais de 366 dias
- **THEN** a página informa como corrigir e não troca silenciosamente o período
- **AND** nenhuma consulta sem limites é executada

### Requirement: Sector selection and weekly or monthly trends share one cohort

O sistema SHALL oferecer tabela por setor e gráfico semanal ou mensal da
mesma coorte, com tabela acessível detalhada (`N`, `V`, cobertura, mediana,
P90, `horas-leito`/`dias-leito` e `leitos equivalentes`). A seleção setorial
SHALL incluir `Setor não identificado` por chave própria, preservar
referência hospitalar e, se inexistente na coorte, oferecer limpeza do
filtro setorial mantendo o período. Semanas iniciam segunda-feira.

#### Scenario: Select one sector

- **WHEN** um setor é selecionado (incluindo `Setor não identificado` por chave dedicada)
- **THEN** os indicadores exibem seus totais, quantis e cobertura
- **AND** o gráfico compara sua mediana com a mediana hospitalar no mesmo bucket
- **AND** o hospital não é recalculado como se contivesse somente esse setor
- **AND** a tabela acessível informa `N`, `V`, cobertura, mediana, referência hospitalar, `P90`, `dias-leito` e `leitos equivalentes` sobre a duração efetiva do bucket, marcando bordas parciais

#### Scenario: Selected sector has no records in chosen period

- **WHEN** o usuário troca o período mantendo um setor que não possui saídas na nova coorte
- **THEN** o sistema informa erro acionável sem substituir silenciosamente pelo hospital inteiro
- **AND** oferece ação direta para limpar apenas o filtro setorial mantendo o período selecionado

#### Scenario: Missing data is not a zero-duration observation

- **WHEN** uma semana ou mês não possui intervalo válido
- **THEN** o bucket permanece no eixo com quantis indisponíveis, não zero
- **AND** contagens e exclusões continuam visíveis

#### Scenario: No records versus genuinely zero intervals

- **WHEN** não há altas capturadas ou nenhuma possui horário válido
- **THEN** o sistema distingue os dois estados e mostra mediana e equivalência
  como indisponíveis, sem sugerir ausência de demora
- **AND** havendo intervalos válidos todos iguais a zero, exibe zero real

### Requirement: Analysis is aggregate and read-only

A página e seus filtros SHALL operar somente por leitura sobre dados já
ingeridos. HTML, gráficos, logs e evidências de desenvolvimento MUST NOT
conter identidade, textos clínicos ou identificadores de pacientes.
Resultados SHALL ser privados à sessão e não armazenáveis em cache
compartilhado. A interface MUST NOT declarar taxa oficial ou evitabilidade
comprovada.

#### Scenario: Filter and inspect chart payload

- **WHEN** um usuário altera período, setor ou agrupamento
- **THEN** nenhuma extração, job, reconciliação ou gravação clínica é disparada
- **AND** payloads contêm somente indicadores, setores, períodos e qualidade
- **AND** a resposta declara `Cache-Control: private, no-store`
- **AND** a metodologia diferencia permanência observada de tempo comprovadamente
  evitável
