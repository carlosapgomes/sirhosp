# daily-statistics-reporting Specification

## Purpose

Definir o relatório estatístico diário, nominal e auditável por setor, baseado
em fotografias censitárias aceitas e evidências clínicas persistidas, com
consulta protegida, revisão automática e exportação XLSX reproduzível.

## Requirements

### Requirement: O dia estatístico usa censos concluídos em limites locais explícitos

O sistema SHALL avaliar abertura e fechamento em `America/Bahia` usando o
momento de conclusão dos censos aceitos, sem usar a conclusão tardia do lote de
sincronizações clínicas como procedência da fotografia. Quando uma janela de
fronteira não possui censo aceito, o sistema SHALL substituir a fronteira
pela fotografia aceita mais próxima do limite do dia, dentro do limite
máximo declarado de substituição: para a abertura, candidatas concluídas no
mesmo dia local após 03:00; para o fechamento, candidatas concluídas no
mesmo dia local antes da meia-noite (com intervalo não negativo a partir
das 20:00) ou concluídas entre 00:00 e 01:00 do dia seguinte (travessia
coordenada, nos termos do requirement de partição); além do limite, ou sem
candidata aplicável, o dia permanece incompleto.

#### Scenario: Censo de abertura é escolhido

- **WHEN** um dia possui censos aceitos concluídos a partir de 00:00 e antes de
  03:00 no horário local
- **THEN** o primeiro desses censos é escolhido como censo de abertura
- **AND** ele pode ter iniciado no dia civil anterior

#### Scenario: Censo de fechamento é escolhido

- **WHEN** um dia possui censos aceitos iniciados a partir de 20:00 e concluídos
  antes da meia-noite local
- **THEN** o último desses censos é escolhido como censo de fechamento

#### Scenario: Abertura ausente é substituída no mesmo dia

- **WHEN** falta censo aceito na janela de abertura de um dia
- **AND** existe fotografia aceita concluída naquele mesmo dia local, após as
  03:00, a uma distância da borda da janela (conclusão menos 03:00) menor ou
  igual ao limite máximo de substituição
- **THEN** a fotografia mais próxima das 03:00 é usada como abertura
  substituída
- **AND** em empate de distância, a fotografia mais recente (maior chave
  primária) é escolhida
- **AND** o dia é marcado como completo para materialização
- **AND** a substituição é registrada como código de qualidade persistido

#### Scenario: Fechamento ausente é substituído no mesmo dia

- **WHEN** falta censo aceito na janela de fechamento de um dia
- **AND** existe fotografia aceita concluída naquele mesmo dia local, antes
  da meia-noite, a um intervalo da borda da janela (máximo entre zero e
  20:00 menos conclusão) menor ou igual ao limite máximo de substituição
- **AND** nenhuma candidata de travessia é mais próxima
- **THEN** a fotografia de menor intervalo é usada como fechamento
  substituído
- **AND** em empate de distância, a fotografia mais recente (maior chave
  primária) é escolhida
- **AND** o dia é marcado como completo para materialização
- **AND** a substituição é registrada como código de qualidade persistido

#### Scenario: Fechamento ausente é substituído por travessia coordenada

- **WHEN** falta censo aceito na janela de fechamento de um dia
- **AND** existe fotografia aceita concluída entre 00:00 e 01:00 do dia
  seguinte
- **AND** sua distância do limite do dia (conclusão menos 00:00 do dia
  seguinte) é menor ou igual ao limite máximo de substituição
- **AND** ela é a candidata mais próxima do limite do dia
- **THEN** a fotografia é usada como fechamento substituído
- **AND** ela passa a ser a âncora do dia seguinte
- **AND** a abertura do dia seguinte é o primeiro censo da sua janela
  estritamente posterior à fotografia consumida
- **AND** o dia é marcado como completo para materialização
- **AND** a substituição é registrada como código de qualidade persistido

#### Scenario: Fronteira ausente além do limite mantém o dia incompleto

- **WHEN** falta censo aceito na janela de abertura ou de fechamento
- **AND** a fotografia aceita mais próxima do mesmo dia local excede o limite
  máximo de substituição, ou nenhuma existe no mesmo dia
- **AND** para o fechamento, nenhuma candidata existe entre 00:00 e 01:00 do
  dia seguinte dentro do limite
- **THEN** o dia não é marcado como completo
- **AND** o motivo estruturado de fronteira ausente permanece
- **AND** ele não é escolhido como data default do relatório

#### Scenario: Dia não atende aos dois limites

- **WHEN** faltam censos de abertura e de fechamento e nenhuma substituição é
  possível dentro do limite
- **THEN** o dia não é marcado como completo
- **AND** ele não é escolhido como data default do relatório

#### Scenario: Lote clínico termina em outro dia

- **WHEN** o lote de sincronizações clínicas associado ao ciclo termina depois
  do dia da fotografia censitária
- **THEN** seu horário de conclusão não altera os censos de abertura e
  fechamento selecionados

### Requirement: Somente censos aceitos participam do relatório

O sistema MUST usar somente fotografias completas, com procedência única,
integridade quantitativa preservada e medição oficial exata, e MUST manter
indisponíveis valores que não possam ser associados com segurança ao censo
selecionado.

#### Scenario: Censo completo possui procedência exata

- **WHEN** um censo concluído com sucesso possui a cobertura mínima exigida,
  todas as linhas pertencem à mesma execução, não apresenta inflação anômala de
  linhas em relação à linha de base recente e existe medição oficial dessa
  execução
- **THEN** ele é elegível como censo aceito

#### Scenario: Censo incompleto ou de procedência mista

- **WHEN** uma fotografia é incompleta, mistura execuções ou não possui medição
  oficial exata
- **THEN** ela não é elegível como abertura ou fechamento
- **AND** o sistema não reutiliza medição de outro censo

#### Scenario: Fotografia com inflação anômala de linhas é rejeitada

- **WHEN** uma fotografia censitária excede a mediana recente de censos aceitos
  acima do limiar duplo configurado de anomalia
- **THEN** ela não é aceita como abertura, fotografia intermediária ou
  fechamento do relatório diário
- **AND** não gera entradas nem saídas fantasmas ao materializar ou
  rematerializar o dia

#### Scenario: Falha intermediária não é ocultada

- **WHEN** existem falhas ou intervalos de qualidade entre abertura e fechamento
  sem invalidar os dois limites obrigatórios
- **THEN** o relatório registra aviso de qualidade
- **AND** não apresenta o período como livre de lacunas

### Requirement: A primeira transição usa uma âncora anterior

O sistema SHALL comparar o censo de abertura com o último censo aceito anterior
para detectar mudanças já visíveis na primeira fotografia, usando essa
fotografia anterior apenas como âncora.

#### Scenario: Paciente surge no primeiro censo do dia

- **WHEN** um paciente estava ausente na âncora anterior e presente no censo de
  abertura
- **THEN** a mudança é candidata a evento de entrada no novo dia
- **AND** a âncora não integra a fotografia final nem as métricas do novo dia

#### Scenario: Não existe âncora anterior

- **WHEN** não existe censo aceito anterior ao censo de abertura
- **THEN** o relatório sinaliza qualidade degradada
- **AND** não inventa entradas a partir de uma comparação inexistente

### Requirement: Movimentações são derivadas de fotografias consecutivas

O sistema SHALL comparar todos os censos aceitos consecutivos do período e
MUST representar somente movimentos confirmados ou detectados pelas fontes
disponíveis.

#### Scenario: Paciente muda de agrupamento oficial

- **WHEN** o mesmo paciente aparece no agrupamento A e depois no agrupamento B
  em censos consecutivos
- **THEN** o sistema registra uma transferência interna única de A para B
- **AND** a transferência aparece como saída de A e entrada em B

#### Scenario: Paciente muda apenas de leito no mesmo agrupamento

- **WHEN** o paciente troca de leito sem mudar de agrupamento oficial
- **THEN** o sistema não registra nova entrada nem nova saída setorial

#### Scenario: Movimento ocorre integralmente entre dois censos

- **WHEN** uma movimentação não altera nenhuma das fotografias persistidas
- **THEN** o sistema não afirma tê-la observado
- **AND** a interface informa que o relatório contém eventos confirmados ou
  detectados, não observação contínua

#### Scenario: Reaparecimento após lacuna transitória em outro setor preserva origem

- **WHEN** um paciente observado de forma unívoca no agrupamento A fica ausente
  em uma fotografia intermediária e reaparece no agrupamento B em fotografia
  posterior sem óbito ou alta hospitalar prevalente no intervalo
- **THEN** o sistema registra uma única transferência interna de A para B
- **AND** usa como intervalo de detecção o instante da última observação unívoca
  até o instante do reaparecimento

#### Scenario: Reaparecimento após lacuna transitória no mesmo setor não gera evento

- **WHEN** um paciente observado de forma unívoca no agrupamento A fica ausente
  em uma fotografia intermediária e reaparece no mesmo agrupamento A sem óbito
  ou alta hospitalar prevalente no intervalo
- **THEN** o sistema não registra entrada nem transferência interna fantasma

#### Scenario: Duplicidade transitória intermediária não suprime o restante do dia

- **WHEN** um paciente possui identidade ambígua em uma fotografia
  intermediária da cadeia e volta a ser observado de forma unívoca em
  fotografia posterior
- **THEN** o sistema registra o código de qualidade de identificação ambígua de
  paciente no relatório
- **AND** não emite movimentação na fotografia ambígua
- **AND** retoma a derivação de entrada, transferência interna ou saída na
  observação unívoca seguinte usando a última posição unívoca válida

#### Scenario: Identidade ambígua na fotografia de fechamento falha fechada

- **WHEN** um paciente possui identidade ambígua na fotografia de fechamento
- **THEN** o sistema registra o código de qualidade de identificação ambígua de
  paciente
- **AND** não emite entrada nem transferência para aquele paciente na fotografia
  de fechamento

### Requirement: Entradas seguem classificação institucional explícita

O sistema SHALL classificar a chegada ao setor como internação ou transferência
interna sem inferir origem desconhecida como origem externa.

#### Scenario: Origem externa ao hospital

- **WHEN** a entrada possui origem classificada como externa ao hospital
- **THEN** o evento é classificado como internação

#### Scenario: Origem hospitalar monitorada ou não monitorada

- **WHEN** a origem é emergência, centro cirúrgico ou outro setor hospitalar,
  ainda que não monitorado
- **THEN** o evento é classificado como admissão por transferência interna

#### Scenario: Origem insuficiente ou contraditória

- **WHEN** as fontes não permitem classificar a natureza ou a origem da entrada
  com segurança
- **THEN** o sistema exibe `Entrada no setor — origem não identificada`
- **AND** não a converte silenciosamente em internação

#### Scenario: Transferência é confirmada sem setor de origem

- **WHEN** evidência independente confirma transferência interna, mas o setor de
  origem não pode ser identificado
- **THEN** o sistema exibe `Transferência interna — origem não identificada`
- **AND** preserva o destino confirmado sem inventar a origem

### Requirement: Saídas seguem precedência determinística

O sistema MUST classificar saídas na ordem óbito, saída hospitalar,
transferência interna e saída com destino não identificado, sem contar o mesmo
episódio em mais de uma categoria final.

#### Scenario: Óbito e alta concorrem

- **WHEN** evidências de óbito e alta correspondem ao mesmo episódio
- **THEN** o evento final é classificado como óbito
- **AND** não é contado também como saída hospitalar

#### Scenario: Saída hospitalar possui saída efetiva

- **WHEN** existe uma saída hospitalar efetiva válida para o episódio e não
  existe óbito prevalente
- **THEN** o evento é classificado como saída hospitalar/alta

#### Scenario: Paciente aparece em outro setor

- **WHEN** um paciente deixa um setor e aparece posteriormente em outro setor
  hospitalar sem óbito ou saída hospitalar prevalente
- **THEN** o evento é classificado como saída por transferência interna

#### Scenario: Transferência é confirmada sem setor de destino

- **WHEN** evidência independente confirma transferência interna, mas o setor de
  destino não pode ser identificado
- **THEN** o sistema exibe `Transferência interna — destino não identificado`
- **AND** não inventa um setor de destino

#### Scenario: Desaparecimento não possui explicação

- **WHEN** um paciente deixa de aparecer e nenhuma evidência permite aplicar as
  categorias anteriores
- **THEN** o sistema exibe `Saída do setor — destino não identificado`
- **AND** não chama o evento de transferência
- **AND** não o conta como alta hospitalar

### Requirement: Horário clínico e detecção permanecem distintos

O sistema SHALL preservar data e hora clínicas quando disponíveis e SHALL
mostrar separadamente o momento ou intervalo em que o evento foi detectado.

#### Scenario: Evento possui data e hora clínicas

- **WHEN** a fonte informa data e hora válidas
- **THEN** o relatório exibe essa data e hora como momento do evento
- **AND** exibe a detecção separadamente quando ela difere

#### Scenario: Evento possui somente data

- **WHEN** a fonte informa data válida sem hora
- **THEN** o relatório exibe `hora não informada`
- **AND** não sintetiza 00:00, 12:00 ou fim do dia
- **AND** exibe o horário ou intervalo de detecção

#### Scenario: Evento possui apenas observação censitária

- **WHEN** não existe momento clínico mais preciso que a transição entre dois
  censos
- **THEN** o relatório preserva o intervalo entre a observação anterior e a
  detecção
- **AND** não apresenta `detected_at` como horário clínico

### Requirement: Setor de alta ou óbito pode ser inferido com procedência

O sistema SHALL atribuir alta ou óbito ao último setor conhecido anterior ao
evento quando a evidência não trouxer setor, mantendo explícita a natureza
inferida dessa atribuição.

#### Scenario: Último setor anterior é unívoco

- **WHEN** uma alta ou óbito não informa setor e existe uma última posição
  censitária unívoca anterior ao evento
- **THEN** o evento é associado àquele agrupamento oficial
- **AND** a interface identifica o setor como inferido

#### Scenario: Setor não pode ser atribuído

- **WHEN** não existe posição anterior unívoca e confiável
- **THEN** o evento permanece com setor não determinado
- **AND** não é atribuído arbitrariamente ao setor final do paciente

### Requirement: A fotografia final preserva o contexto histórico oficial

O sistema SHALL usar o censo de fechamento, a medição exata e o catálogo
vigente naquele censo para apresentar os agrupamentos oficiais e os pacientes
presentes ao final do dia.

#### Scenario: Agrupamento possui capacidade calculável

- **WHEN** a medição final contém um agrupamento oficial calculável
- **THEN** o relatório apresenta pacientes, capacidade, lotação, saldo e
  excedente persistidos para aquele agrupamento

#### Scenario: Agrupamento não possui capacidade calculável

- **WHEN** o catálogo final classifica o agrupamento como não tarifado, pendente
  ou sem capacidade
- **THEN** o relatório preserva esse estado
- **AND** não calcula percentual ou saldo ad hoc

#### Scenario: Catálogo possui partições oficiais

- **WHEN** o catálogo histórico divide um código de origem em mais de um
  agrupamento, como as partições da 3A
- **THEN** o relatório mantém as partições e seus valores independentes

#### Scenario: Lista nominal representa o fechamento

- **WHEN** o usuário consulta um dia completo
- **THEN** a lista de pacientes de cada setor corresponde ao censo de
  fechamento daquele dia
- **AND** não usa a situação hospitalar atual

### Requirement: Relatórios diários são materializados e versionados

O sistema SHALL materializar uma revisão reproduzível por dia completo, SHALL
permitir regeneração idempotente e MUST preservar procedência suficiente para
auditar revisões automáticas. A finalização adaptativa MUST usar uma data D-1
explícita e MUST persistir um aviso técnico enumerado quando publicar após uma
recuperação D-1 malsucedida ou quando um processo reiniciado não puder confirmar
se essa recuperação terminou com sucesso. Um dia com fronteira substituída
dentro do limite máximo declarado é dia completo para materialização, com o
código de substituição persistido.

#### Scenario: Dia posterior à ativação é finalizado

- **WHEN** o dia possui abertura e fechamento válidos após a ativação da
  feature
- **THEN** o sistema materializa uma revisão pronta para consulta

#### Scenario: Dia anterior à ativação é consultado

- **WHEN** o usuário seleciona uma data anterior à ativação
- **THEN** o sistema informa que não existe relatório
- **AND** não tenta reconstruí-lo automaticamente

#### Scenario: Materialização é repetida sem mudança de fonte

- **WHEN** o mesmo dia é materializado novamente sem mudança das evidências
- **THEN** o conteúdo lógico não é duplicado
- **AND** a revisão corrente permanece determinística

#### Scenario: Evidência tardia altera o relatório

- **WHEN** uma alta, óbito ou correção de evidência chega depois da primeira
  materialização
- **THEN** o sistema pode gerar nova revisão automática auditável
- **AND** preserva a mesma fotografia censitária de fechamento
- **AND** a revisão anterior não é apresentada como corrente

#### Scenario: D-1 recovery fails before publication

- **WHEN** a recuperação D-1 falha, mas a data possui abertura e fechamento
  censitários aceitos
- **THEN** o sistema pode publicar a revisão com a evidência disponível
- **AND** persiste um aviso enumerado de reconciliação D-1 incompleta
- **AND** o aviso participa da impressão digital reproduzível da revisão

#### Scenario: Restart cannot confirm previous D-1 recovery

- **WHEN** o processo reinicia após a janela D-1 sem uma revisão pronta
- **AND** não pode comprovar no próprio estado o resultado da recuperação
  anterior
- **THEN** o sistema pode publicar a revisão com a evidência disponível
- **AND** persiste o aviso enumerado `d1_recovery_not_confirmed`
- **AND** não apresenta esse aviso como prova de que a recuperação falhou

#### Scenario: Later successful recovery removes degraded warning

- **WHEN** a mesma data é materializada após uma recuperação D-1 bem-sucedida
- **AND** a revisão corrente contém `d1_recovery_incomplete` ou
  `d1_recovery_not_confirmed`
- **THEN** o sistema publica ou reutiliza a revisão correspondente às novas
  evidências sem o aviso degradado
- **AND** preserva a revisão anterior para auditoria

#### Scenario: Closing census is absent

- **WHEN** a data D-1 não possui fotografia de fechamento aceita
- **AND** nenhuma substituição do mesmo dia ou por travessia é possível
  dentro do limite máximo
  de substituição
- **THEN** nenhuma revisão pronta é publicada
- **AND** o motivo estruturado de fronteira ausente é reportado
- **AND** a aceitação de dados clínicos parciais não substitui o gate
  censitário obrigatório

#### Scenario: Closing census is substituted

- **WHEN** a data D-1 não possui fotografia de fechamento aceita
- **AND** a substituição (do mesmo dia ou por travessia coordenada) é
  possível dentro do limite máximo de
  substituição
- **THEN** a revisão é publicada com o código de substituição de fechamento
- **AND** o detalhe da substituição (fotografia e intervalo) é persistido na
  estrutura dedicada

#### Scenario: Usuário tenta corrigir evento manualmente

- **WHEN** um usuário acessa a página nesta versão da capability
- **THEN** nenhuma ação de inclusão, reclassificação ou exclusão manual é
  oferecida

### Requirement: Página estatística exige autorização dedicada

O sistema MUST proteger a consulta nominal e a exportação com permissões
dedicadas e MUST impedir cache compartilhado do conteúdo sensível.

#### Scenario: Usuário possui permissão de consulta

- **WHEN** um usuário autenticado com permissão de consulta abre
  `/statistics/`
- **THEN** a página do relatório é exibida
- **AND** a resposta impede armazenamento em cache

#### Scenario: Usuário autenticado não possui permissão

- **WHEN** um usuário autenticado sem permissão de consulta abre
  `/statistics/`
- **THEN** o acesso é negado
- **AND** nenhum dado nominal é renderizado

#### Scenario: Permissão de consulta não implica exportação

- **WHEN** um usuário possui consulta, mas não possui permissão de exportação
- **THEN** o usuário não consegue baixar o XLSX

### Requirement: Seletor de data usa o último dia completo seguro

O sistema SHALL abrir ontem quando ontem estiver completo e, caso contrário,
SHALL usar o dia completo mais recente, sem selecionar hoje automaticamente.

#### Scenario: Ontem possui relatório completo

- **WHEN** o usuário abre a página sem informar data e ontem está completo
- **THEN** ontem é selecionado

#### Scenario: Ontem não está completo

- **WHEN** ontem não possui relatório completo e existe um dia completo anterior
- **THEN** o dia completo mais recente é selecionado

#### Scenario: Hoje possui censos parciais

- **WHEN** hoje já possui fotografias censitárias e a página é aberta sem data
- **THEN** hoje não é selecionado automaticamente

### Requirement: Setores e listas usam collapsibles acessíveis e badges

A página SHALL apresentar uma lista expansível por agrupamento oficial, com
métricas sempre visíveis e listas internas de entradas, saídas, eventos com
origem ou destino não identificado e pacientes do fechamento. Os controles dos
dois níveis SHALL indicar visualmente ação e estado sem depender de hover ou
apenas de cor, preservando operação acessível e contagens.

#### Scenario: Cabeçalho do setor é exibido

- **WHEN** um setor possui relatório materializado
- **THEN** seu cabeçalho mostra badges de pacientes, capacidade, lotação, saldo
  ou excedente conforme aplicável
- **AND** as métricas podem ser lidas sem expandir o setor

#### Scenario: Listas internas são expandidas

- **WHEN** o usuário expande um setor
- **THEN** pode expandir as listas de entradas, saídas, eventos com origem ou
  destino não identificado e pacientes
- **AND** cada lista mostra badge com sua quantidade
- **AND** cada evento sem um endpoint usa um dos rótulos descritivos definidos
  pela sua natureza confirmada
- **AND** controles expansíveis expõem estado acessível

#### Scenario: Lista vazia é exibida

- **WHEN** uma categoria não possui eventos
- **THEN** seu título e badge zero continuam visíveis
- **AND** a interface apresenta estado vazio explícito

#### Scenario: Linha nominal não possui setor atribuível

- **WHEN** um evento materializado não possui setor de origem nem de destino ou
  um paciente do fechamento não possui setor atribuível
- **THEN** a página exibe a linha uma única vez na seção de relatório
  `Setor não identificado`
- **AND** não a omite nem a atribui arbitrariamente a um agrupamento oficial

#### Scenario: Controles fechados possuem indicador de expansão

- **WHEN** um cabeçalho de setor ou categoria interna está visível e fechado
- **THEN** um chevron visível antes do título aponta à direita
- **AND** o controle comunica estado recolhido às tecnologias assistivas
- **AND** o ícone decorativo não é anunciado como parte do nome acessível

#### Scenario: Chevron acompanha abertura e fechamento nos dois níveis

- **WHEN** o usuário abre um setor ou uma categoria interna
- **THEN** o conteúdo correspondente fica visível e seu chevron aponta para baixo
- **AND** o estado acessível indica expansão
- **WHEN** o usuário recolhe o mesmo controle
- **THEN** o conteúdo é ocultado e seu chevron volta a apontar à direita
- **AND** o estado acessível volta a indicar recolhimento
- **AND** título, métricas e contador permanecem inalterados

#### Scenario: Categorias são reconhecíveis sem hover

- **WHEN** o setor está aberto e o ponteiro não está sobre suas categorias
- **THEN** cada categoria possui fundo neutro claro e borda discreta visíveis
- **AND** chevron, título e contador continuam legíveis
- **AND** o setor conserva maior destaque hierárquico que as categorias
- **AND** as categorias não recebem cores distintas por natureza do evento

#### Scenario: Categoria aberta mantém diferenciação discreta

- **WHEN** uma categoria interna está aberta sem hover nem foco
- **THEN** seu fundo apresenta diferenciação neutra em relação ao estado fechado
- **AND** o chevron para baixo também comunica a abertura sem depender da cor
- **AND** não é acrescentado texto repetido de expandir ou recolher

#### Scenario: Controles funcionam com teclado e toque

- **WHEN** o usuário navega por teclado até um setor ou categoria
- **THEN** o foco é visível e o título identifica o controle
- **AND** Enter ou Espaço alternam somente a expansão correspondente
- **WHEN** o usuário clica ou toca na linha do controle fora do texto
- **THEN** a mesma ação de expansão ou recolhimento é executada
- **AND** a área do controle possui altura mínima de 44 pixels CSS

#### Scenario: Título longo quebra sem comprometer indicador e contador

- **WHEN** a página é exibida em viewport de 375 pixels de largura e uma
  categoria possui título longo
- **THEN** o título quebra em múltiplas linhas, alinhadas após o chevron
- **AND** chevron e contador permanecem visíveis sem sobreposição ou compressão
- **AND** o contador permanece à direita do controle
- **AND** os cabeçalhos não introduzem rolagem horizontal

#### Scenario: Listas e setores preservam expansão independente

- **WHEN** o usuário abre uma categoria enquanto outra categoria ou setor está aberto
- **THEN** os outros controles mantêm seus estados de expansão
- **WHEN** o usuário recolhe e reabre o setor que contém uma categoria aberta
- **THEN** essa categoria preserva seu estado e seu chevron continua coerente
- **AND** nenhum controle é aberto automaticamente na carga inicial da página

#### Scenario: Indicadores abrangem a seção sem setor identificado

- **WHEN** a seção `Setor não identificado` é apresentada
- **THEN** seu cabeçalho e suas listas internas usam os mesmos indicadores
  dinâmicos e interação acessível dos demais grupos
- **AND** seus títulos, contagens e sinalização de qualidade são preservados

#### Scenario: Outros controles do portal permanecem inalterados

- **WHEN** o usuário consulta a navegação lateral ou outras páginas do portal
- **THEN** os ajustes visuais dos collapsibles estatísticos não alteram seus
  indicadores, cores ou comportamento

### Requirement: Pacientes são ordenados naturalmente por leito

O sistema SHALL ordenar pacientes por leito em ordem natural alfanumérica,
colocando ausência de leito ao final e usando nome e prontuário como desempate.

#### Scenario: Leitos numéricos e alfanuméricos são misturados

- **WHEN** uma lista contém `2`, `10`, `101A`, `UTI02` e `UTI10`
- **THEN** a ordenação respeita a progressão numérica dentro dos componentes
  textuais

#### Scenario: Paciente não possui leito

- **WHEN** um paciente não possui leito informado
- **THEN** ele aparece depois dos pacientes com leito
- **AND** nome e prontuário definem a ordem entre pacientes sem leito

### Requirement: Exportação XLSX reproduz a revisão selecionada

> **MODIFICADO por esta change (BREAKING):** o formato deixa de ser um
> workbook único com uma aba por setor e passa a ser um ZIP com um XLSX por
> setor, com filenames com data. Abaixo, os cenários originais seguem com a
> semântica atualizada para o ZIP.

O sistema SHALL exportar a revisão corrente da data selecionada como um ZIP
com um XLSX por agrupamento oficial e MUST preservar em cada arquivo as
mesmas categorias e ordenação apresentadas na página. O caminho de workbook
único é removido.

#### Scenario: Workbook possui folha por setor

- **WHEN** um usuário autorizado exporta um relatório
- **THEN** o ZIP contém um XLSX por agrupamento oficial exibido, na ordem
  da página
- **AND** cada XLSX identifica o nome completo do setor dentro do arquivo

#### Scenario: Workbook possui linhas sem setor atribuível

- **WHEN** a revisão selecionada contém evento sem origem nem destino setorial
  ou paciente do fechamento sem setor atribuível
- **THEN** o ZIP contém também o arquivo condicional do setor não
  identificado
- **AND** esse arquivo preserva essas linhas sem representá-las como
  agrupamento oficial

#### Scenario: Folha contém todas as tabelas

- **WHEN** um XLSX do ZIP é gerado
- **THEN** ele contém, nesta ordem, internações, admissões por transferência,
  óbitos, saídas por transferência, altas hospitalares, eventos com origem ou
  destino não identificado e pacientes do fechamento
- **AND** cada seção mostra sua quantidade
- **AND** seções vazias permanecem presentes

#### Scenario: Campos nominais e temporais são exportados

- **WHEN** uma linha de evento é exportada
- **THEN** ela inclui leito, nome, prontuário, especialidade, data/hora
  clínica, origem ou destino, tipo e detecção conforme disponíveis

#### Scenario: Nome de folha é incompatível com Excel

- **WHEN** nomes de setores excedem limites, contêm caracteres inválidos ou
  colidem depois da normalização
- **THEN** a única folha de cada XLSX usa nome válido
- **AND** o nome completo do setor permanece dentro do arquivo
- **AND** o nome do arquivo usa slug `snake_case` ASCII único (ver cenário
  de nome de arquivo)

#### Scenario: Nome de arquivo é normalizado com data

- **WHEN** títulos de setores contêm acentos, espaços, caracteres inválidos
  de arquivo ou colidem depois da normalização
- **THEN** o ZIP chama-se `estatisticas-diarias-{YYYY-MM-DD}-r{N}.zip`
- **AND** cada XLSX chama-se
  `estatisticas-diarias-{YYYY-MM-DD}-r{N}-{slug}.xlsx`
- **AND** `slug` é `snake_case` ASCII minúsculo determinístico, único com
  sufixo `_2`, `_3` e fallback `setor`

#### Scenario: Valor nominal parece fórmula

- **WHEN** um valor textual começa por um caractere interpretável como fórmula
- **THEN** cada XLSX o grava como texto seguro

### Requirement: Toda exportação servida produz auditoria

> **MODIFICADO por esta change:** o registro passa a incluir `file_count`
> (novo campo) mais o total de linhas, sem payload nominal e sem persistir
> arquivos.

O sistema MUST registrar cada ZIP gerado e servido, sem registrar dados
nominais no log e sem persistir os arquivos exportados.

#### Scenario: Exportação é servida com sucesso

- **WHEN** o sistema gera e serve o ZIP ao usuário
- **THEN** registra usuário, data/hora, data selecionada, revisão,
  `file_count` e `row_count` total da exportação
- **AND** os arquivos não são persistidos no servidor

#### Scenario: Geração falha antes da resposta

- **WHEN** a geração do ZIP falha antes de ele ser servido
- **THEN** o sistema não registra sucesso de download
- **AND** pode registrar falha operacional sem identidade clínica

### Requirement: Linhas nominais navegam para a página de internações do paciente

O sistema SHALL tornar clicável cada linha nominal das listas de entradas,
saídas, eventos com origem ou destino não identificado e pacientes do
fechamento, apontando para a página de internações do paciente quando o
prontuário da linha resolver para exatamente um paciente, e SHALL oferecer a
busca por prontuário quando a resolução não for possível. A resolução MUST
ocorrer apenas em tempo de leitura, sem alterar a revisão materializada, a
impressão digital, o conteúdo exportado em XLSX ou as permissões existentes.
O sistema MUST NOT escolher arbitrariamente um paciente quando o prontuário
corresponder a mais de um candidato.

#### Scenario: Prontuário resolve exatamente um paciente

- **WHEN** uma linha nominal de qualquer lista possui prontuário que
  corresponde a exatamente um paciente no cadastro
- **THEN** o nome do paciente é um link para a página de internações daquele
  paciente
- **AND** o link abre a mesma página usada pela lista de pacientes de
  `/beds/`

#### Scenario: Prontuário não corresponde a paciente

- **WHEN** o prontuário da linha não corresponde a nenhum paciente
- **THEN** o nome do paciente é um link para a busca de pacientes filtrada
  pelo prontuário
- **AND** a linha não é omitida nem marcada como erro

#### Scenario: Prontuário corresponde a mais de um paciente

- **WHEN** o prontuário da linha corresponde a mais de um paciente, em
  sistemas de origem distintos ou não
- **THEN** a linha usa o link de busca por prontuário
- **AND** o sistema não vincula a linha a um único paciente arbitrário

#### Scenario: Linha sem prontuário

- **WHEN** uma linha nominal não possui prontuário
- **THEN** o nome permanece como texto simples, sem link

#### Scenario: Navegação não altera a revisão materializada nem o XLSX

- **WHEN** a página do relatório é renderizada com links de navegação
- **THEN** a revisão materializada, a impressão digital e o conteúdo exportado
  em XLSX permanecem inalterados, nas mesmas colunas e valores
- **AND** nenhum identificador resolvido é persistido pelo render
- **AND** o workbook não contém coluna ou valor derivado da resolução

#### Scenario: Cobertura inclui linhas sem setor atribuível

- **WHEN** a revisão contém linhas na seção `Setor não identificado`
- **THEN** essas linhas recebem a mesma navegação das linhas de setores
  oficiais

### Requirement: Fronteira substituída é degradação persistida e visível

O sistema SHALL registrar cada fronteira substituída como código de qualidade
próprio, distinto para abertura e fechamento, persistido como string na lista
de quality warnings da revisão, e SHALL persistir o detalhe estruturado —
fronteira, fotografia usada e intervalo em horas entre a borda da janela e a
conclusão da fotografia — em estrutura dedicada da revisão, separada da lista
de codes. O código de substituição SHALL ser detectado pela própria seleção a
partir do dado, nunca exigido como declaração externa do chamador, e SHALL ser
emitido somente após a checagem de distinção entre abertura e fechamento
passar.

#### Scenario: Substituição de abertura persiste code e detalhe

- **WHEN** o censo de abertura de um dia materializado foi substituído
- **THEN** a lista de quality warnings carrega o código de substituição de
  abertura como string
- **AND** a estrutura dedicada registra a fronteira, a fotografia usada e o
  intervalo em horas

#### Scenario: Substituição de fechamento persiste code e detalhe

- **WHEN** o censo de fechamento de um dia materializado foi substituído
- **THEN** a lista de quality warnings carrega o código de substituição de
  fechamento como string
- **AND** a estrutura dedicada registra a fronteira, a fotografia usada e o
  intervalo em horas

#### Scenario: Dia com as duas fronteiras observadas não carrega code

- **WHEN** o dia foi observado nas duas janelas de fronteira
- **THEN** a revisão não carrega nenhum código de substituição nem registro na
  estrutura dedicada

#### Scenario: Dia recusado por colisão não carrega code

- **WHEN** a substituta colide com a fotografia da fronteira oposta e o dia
  permanece incompleto
- **THEN** nenhum código de substituição é emitido para o dia

### Requirement: Uma fotografia nunca serve de abertura e fechamento

O sistema SHALL manter a distinção entre abertura e fechamento mesmo com
substituição: se a fotografia candidata a fronteira substituída for a mesma
usada pela fronteira oposta — incluindo o caso de o dia possuir uma única
fotografia elegível para as duas substituições — o dia SHALL permanecer
incompleto.

#### Scenario: Substituição colidiria com a fronteira oposta

- **WHEN** falta o censo de fechamento
- **AND** a fotografia mais próxima dentro do limite é a mesma escolhida como
  abertura
- **THEN** o dia permanece incompleto com motivo estruturado
- **AND** nenhuma fronteira substituída é registrada

#### Scenario: Dia com uma única fotografia elegível

- **WHEN** faltam as duas fronteiras reais
- **AND** uma única fotografia do dia é elegível para ambas as substituições
- **THEN** o dia permanece incompleto com motivo estruturado

### Requirement: A corrente de fotografias mantém a partição entre dias

O sistema SHALL manter, com ou sem substituição, uma corrente de fotografias
estritamente crescente entre os papéis de âncora, abertura e fechamento de
dias consecutivos, de forma que cada transição entre fotografias consecutivas
seja derivada em exatamente um relatório diário. Uma fotografia consumida
como fechamento substituído por travessia SHALL assumir o papel de âncora do
dia seguinte, e a abertura do dia seguinte SHALL ser estritamente posterior a
ela. Os candidatos de travessia limitam-se a fotografias concluídas antes de
01:00 do dia seguinte, fixas quando o dia é materializado. A descoberta de
consumo é determinística e independente de relatórios materializados: a
seleção do dia seguinte reavalia a substituição do dia anterior a partir dos
censos aceitos; a fotografia conta como consumida somente quando a janela do
dia anterior a seleciona como fechamento substituído (dia completo); quando o
dia anterior permanece incompleto, a fotografia segue disponível como
abertura real do dia seguinte. A âncora do dia seguinte é forçada à
fotografia consumida mesmo quando a abertura seguinte iniciou antes da sua
conclusão. Com limite de substituição igual a zero, nenhum caminho de
substituição é avaliado.

#### Scenario: Foto consumida por travessia não abre o dia seguinte

- **WHEN** o fechamento substituído de um dia é fotografia concluída entre
  00:00 e 01:00 do dia seguinte
- **THEN** a abertura do dia seguinte é o primeiro censo da sua janela
  posterior à fotografia consumida
- **AND** a âncora do dia seguinte é a fotografia consumida

#### Scenario: Foto consumida era a única da janela do dia seguinte

- **WHEN** o fechamento substituído de um dia é a única fotografia aceita da
  janela de abertura do dia seguinte
- **AND** a próxima fotografia aceita do dia seguinte é elegível para
  substituição de abertura dentro do limite
- **THEN** a abertura do dia seguinte é substituída por essa próxima
  fotografia, com o código de substituição de abertura
- **AND** a âncora do dia seguinte é a fotografia consumida

#### Scenario: Dia anterior incompleto não consome fotografia

- **WHEN** o dia anterior permanece incompleto por falta de abertura
- **AND** uma fotografia dele estaria no intervalo de travessia do seu
  fechamento
- **THEN** essa fotografia segue disponível como abertura real do dia
  seguinte
- **AND** a seleção do dia seguinte não a trata como consumida

#### Scenario: Âncora forçada com sobreposição de execução

- **WHEN** a fotografia consumida como fechamento de um dia concluiu depois
  do início da abertura seguinte
- **THEN** a âncora do dia seguinte é ainda assim a fotografia consumida

#### Scenario: Limite zero desliga toda substituição

- **WHEN** o limite máximo de substituição é zero
- **THEN** nenhum candidato de substituição é avaliado, de mesmo dia ou de
  travessia, inclusive fotografia concluída exatamente à meia-noite do dia
  seguinte

#### Scenario: Fechamento substituído do mesmo dia encerra a corrente

- **WHEN** o fechamento substituído de um dia é fotografia concluída antes
  da meia-noite do próprio dia
- **THEN** a vencedora do pool mesmo-dia é a última fotografia aceita do
  dia antes da meia-noite
- **AND** a âncora do dia seguinte é essa fotografia
- **AND** não existe fotografia entre ela e a abertura do dia seguinte — a
  noite permanece comparação direta entre âncora e abertura
- **AND** nenhuma transição entre fotografias consecutivas permanece sem
  relatório dono

#### Scenario: Transição da noite contada em um único relatório

- **WHEN** a travessia desloca a fronteira entre dois dias
- **THEN** a transição entre a fotografia consumida e a abertura do dia
  seguinte pertence somente ao relatório do dia seguinte
- **AND** nenhuma transição entre fotografias consecutivas é derivada em mais
  de um relatório

#### Scenario: Candidatos de travessia fixos na materialização

- **WHEN** um dia é materializado a partir de 01:00 do dia seguinte
- **THEN** o conjunto de candidatos de travessia já está completo
- **AND** materialização repetida sem mudança de evidência preserva a mesma
  fotografia de fechamento

### Requirement: Export do relatório diário expõe os códigos de qualidade

O sistema SHALL incluir, no cabeçalho de **cada planilha XLSX do export**
(quando o export é um ZIP com uma planilha por setor), os quality codes da
revisão e os intervalos registrados das substituições, de forma que o
consumidor que abre somente a planilha do seu setor distinga dias com
fronteira substituída de dias observados nas duas janelas. Quando a revisão
não carrega códigos, cada planilha SHALL exibir marcador explícito de ausência
de degradação. O cabeçalho de qualidade não entra na contagem de linhas do
log de export.

#### Scenario: Export de dia com fronteira substituída

- **WHEN** o export é gerado para um dia cuja revisão carrega código de
  substituição
- **THEN** cada planilha do export identifica o código
- **AND** identifica o intervalo em horas registrado

#### Scenario: Export de dia sem degradação

- **WHEN** o export é gerado para um dia sem códigos de qualidade
- **THEN** cada planilha exibe marcador explícito de ausência de degradação

### Requirement: Substituição não reabre histórico automaticamente

O sistema SHALL aplicar a substituição somente em materializações executadas
após a mudança, sem backfill automático de dias já recusados; o fechamento
retroativo permanece um ato explícito do operador dentro da janela limitada
existente.

#### Scenario: Dia recusado antes da mudança

- **WHEN** um dia foi recusado antes da substituição existir
- **AND** nenhuma finalização é re-executada
- **THEN** o dia continua sem relatório
