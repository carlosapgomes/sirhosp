# Spec Delta: daily-statistics-reporting

## MODIFIED Requirements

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

## ADDED Requirements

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
