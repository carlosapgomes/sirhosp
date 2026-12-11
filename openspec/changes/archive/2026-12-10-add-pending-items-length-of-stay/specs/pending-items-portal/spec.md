# Spec Delta

## ADDED Requirements

### Requirement: PP-11 Tempo de internação no agregado

O agregado SHALL apresentar o tempo de internação em dias junto à identificação
do paciente nas duas visualizações. SHALL priorizar o valor não negativo da foto
atual do censo e, na ausência de valor válido, usar a diferença de datas civis
entre hoje e a entrada da internação canônica atual, no fuso institucional.
Sem evidência válida SHALL indicar ausência, sem inventar zero. O XLSX SHALL usar
o mesmo valor, numérico ou vazio.

#### Scenario: Apresentar o tempo junto ao registro

- **WHEN** um paciente do recorte atual tem tempo de internação de 12 dias
- **THEN** as duas visualizações apresentam `Tempo de internação: 12 dias`
  junto ao registro ou antes da unidade atual
- **AND** a apresentação distingue essa duração do tempo em aberto da pendência
- **AND** a identificação continua legível em desktop e celular

#### Scenario: Priorizar a foto atual e aceitar zero

- **WHEN** a foto atual informa zero dias e a data da internação sugeriria outro valor
- **THEN** a página apresenta `Tempo de internação: 0 dias`
- **AND** o XLSX contém o número zero, não uma célula vazia
- **AND** fotos antigas não substituem o valor selecionado da foto atual

#### Scenario: Calcular fallback pela internação atual

- **WHEN** a foto não contém duração válida e a internação atual tem entrada conhecida
- **THEN** o valor corresponde à diferença de datas civis no fuso institucional
- **AND** não usa a data de uma internação anterior ou a criação da pendência
- **AND** página, ordenação e XLSX usam o mesmo valor com o mesmo estado e relógio

#### Scenario: Ausência ou dados inválidos não inventam duração

- **WHEN** o valor do censo está ausente ou é negativo e a data civil local
  da entrada da internação atual está ausente ou é posterior a hoje
- **THEN** o paciente continua no recorte se satisfizer os critérios preexistentes
- **AND** a página apresenta `Tempo de internação: Não informado`
- **AND** o XLSX deixa vazia a célula da duração, sem exportar zero ou valor negativo

#### Scenario: Ocupação repetida permanece única

- **WHEN** a foto atual repete uma ocupação que o recorte já considera equivalente
- **THEN** paciente e pendências não são duplicados por causa da duração
- **AND** a duração segue a mesma primeira linha da foto usada para exibir a ocupação

### Requirement: PP-12 Ordenação por tempo de internação

O agregado SHALL oferecer ordenação numérica crescente e decrescente por tempo de
internação, nas duas visualizações, antes da paginação. Valores ausentes SHALL
ficar ao final em ambos os sentidos e empates SHALL preservar a ordem padrão.
Filtros e ordenação SHALL ser preservados ao alternar a visualização e exportar.
A ordenação padrão e por tempo em aberto SHALL manter seu significado atual.

#### Scenario: Ordenar numericamente nas duas visualizações

- **WHEN** os pacientes têm durações de 2, 10 e 100 dias e o usuário aplica
  `Tempo de internação crescente` ou `Tempo de internação decrescente`
- **THEN** a sequência é 2, 10, 100 ou 100, 10, 2, respectivamente, nas duas visões
- **AND** grupos por paciente permanecem íntegros e suas pendências mantêm a ordem
  padrão de criação
- **AND** a ordenação considera todos os resultados antes de paginar

#### Scenario: Ausências e empates têm ordem estável

- **WHEN** há durações iguais, zero e ausentes no resultado filtrado
- **THEN** zero participa como número e os ausentes ficam ao final nos dois sentidos
- **AND** pacientes ou pendências empatados conservam os desempates da ordem padrão

#### Scenario: Preservar filtros e os significados anteriores

- **WHEN** o usuário combina filtros com a nova ordenação e alterna de visualização
- **THEN** a seleção de pendências e a ordenação por duração da internação permanecem
- **AND** `tempo_asc`, `tempo_desc`, `min_dias` e `max_dias` continuam se referindo
  ao tempo em aberto da pendência, sem mudar indicadores hospitalares

## MODIFIED Requirements

### Requirement: PP-08 XLSX dos estados atuais filtrados

Qualquer usuário autenticado SHALL poder exportar XLSX com todos os resultados filtrados, não apenas a página visível, uma linha por pendência em seu estado atual, independentemente da visualização. O arquivo SHALL incluir contexto do paciente e episódio, tempo de internação, primeira unidade, categoria, tipo, observações, campos complementares, status e autoria/horários. SHALL usar datas nativas, textos literais, campos não aplicáveis vazios, filtros e cabeçalho fixo, sem versões históricas, fórmulas de texto ou resíduos persistidos no servidor.

#### Scenario: Leitor exporta resultado completo

- **WHEN** um usuário autenticado fora do grupo Desospitalização exporta um resultado com várias páginas
- **THEN** recebe um XLSX válido com todas as pendências correspondentes aos filtros
- **AND** o modo por paciente não concatena várias pendências em uma única linha

#### Scenario: Colunas e estado atual

- **WHEN** o arquivo é aberto em leitor compatível com Excel
- **THEN** contém Registro, Nome, Tempo de internação (dias), Unidade atual, Leito, Primeira unidade de internação, Especialidade, Categoria, Tipo, Descrição/observação, Agendada?, Data agendada, Contraste, Sedação, Início do tratamento, Previsão de término, Assinatura do sumário em, Status, Criado em, Criado por, Atualizado em e Atualizado por, nessa ordem
- **AND** não contém ID da pendência, ID da internação ou versões históricas nem apresenta nome de usuário humano como autor de uma alteração do Sistema

#### Scenario: Texto potencialmente interpretável como fórmula

- **WHEN** qualquer campo textual exportado contém conteúdo que poderia ser tratado como fórmula pelo leitor de planilhas
- **THEN** ele permanece texto literal, não uma fórmula executável
- **AND** as células de data continuam sendo datas nativas, sem tratar todo o arquivo como texto

#### Scenario: Exportação usa o mesmo recorte conservador

- **WHEN** a foto contém ocupações conflitantes, episódios abertos ambíguos e repetições equivalentes de casos válidos
- **THEN** o XLSX exclui os mesmos casos ambíguos das duas visualizações e exporta os válidos sem duplicação

#### Scenario: Resultado vazio

- **WHEN** nenhum registro corresponde ao recorte
- **THEN** o XLSX permanece válido, com cabeçalhos e nenhuma linha de pendência
- **AND** a exportação não cria arquivo clínico residual no servidor

#### Scenario: Ausente não significa Não

- **WHEN** o arquivo contém RNM sem sedação informada, Tomografia não agendada e Regulação sem campos de agendamento
- **THEN** Sedação da RNM informa Não informado, Agendada? da Tomografia informa Não e Agendada? de Regulação fica vazia
- **AND** Sim sem data exporta Sim e uma célula de data vazia
- **AND** dados aplicáveis desconhecidos de registros antigos não são convertidos em Não

#### Scenario: Datas e usabilidade da planilha

- **WHEN** o usuário abre um XLSX com período de tratamento e assinatura
- **THEN** pode ordenar e filtrar as datas como datas, com formato brasileiro e horário institucional nos instantes
- **AND** o cabeçalho permanece fixo durante rolagem e os filtros abrangem todas as colunas

#### Scenario: Duração é uma coluna numérica entre Nome e Unidade atual

- **WHEN** o leitor exporta pendências com duração conhecida, zero ou desconhecida
- **THEN** a coluna `Tempo de internação (dias)` vem imediatamente após `Nome`
  e antes de `Unidade atual`
- **AND** as células conhecidas são números inteiros de dias, inclusive zero,
  e as desconhecidas ficam vazias
- **AND** a planilha tem exatamente 22 colunas, sem os dois IDs técnicos
- **AND** as demais colunas mantêm conteúdo e ordem relativa

#### Scenario: Exportar exatamente os filtros aplicados

- **WHEN** o usuário aplica filtros de status, unidade, leito, especialidade,
  categoria, tipo, criador, último atualizador e limites de tempo em aberto,
  isoladamente ou em combinação, e exporta pela página
- **THEN** o XLSX contém exatamente as pendências correspondentes ao mesmo recorte,
  sem pendências não correspondentes do mesmo paciente
- **AND** o botão transmite os parâmetros aplicados da URL
- **AND** o arquivo inclui todas as páginas, com uma linha por pendência,
  independentemente da visualização e da página selecionadas

#### Scenario: Exportar a ordenação por duração da internação

- **WHEN** o usuário exporta com tempo de internação crescente ou decrescente aplicado
- **THEN** o XLSX segue a ordenação numérica das pendências na visão por pendência,
  incluindo os desempates e ausentes ao final
- **AND** o modo por paciente exporta a mesma sequência de linhas do modo por pendência,
  sem exigir reproduzir a disposição visual dos grupos

#### Scenario: Filtro inválido ou combinação incompatível não amplia a exportação

- **WHEN** os critérios aplicados produzem erro de limites, ID inválido, combinação
  incompatível ou nenhuma correspondência
- **THEN** o XLSX permanece válido com os novos cabeçalhos e nenhuma linha de pendência
- **AND** nenhum critério é ignorado para preencher o arquivo

#### Scenario: Exportar o filtro aplicado e não o formulário pendente

- **WHEN** o usuário altera um campo sem acionar Aplicar filtros e clica em Exportar XLSX
- **THEN** o arquivo usa os critérios da URL que produziram a listagem vigente,
  não a alteração ainda não submetida

#### Scenario: Nova requisição reflete o estado corrente

- **WHEN** há alteração de pendências ou nova foto do censo entre abrir a página
  e solicitar o XLSX
- **THEN** a exportação reaplica os mesmos critérios sobre o estado atual da requisição
- **AND** não promete reproduzir um snapshot persistido da página anterior
