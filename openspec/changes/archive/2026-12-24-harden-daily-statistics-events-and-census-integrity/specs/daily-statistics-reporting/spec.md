# Spec Delta: daily-statistics-reporting

## MODIFIED Requirements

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
