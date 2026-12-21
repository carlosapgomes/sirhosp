# Spec Delta

## MODIFIED Requirements

### Requirement: PI-03 Vínculo conservador com a internação atual

O sistema SHALL vincular a pendência a um único episódio canônico existente. Escritas SHALL exigir presença no censo atual e identificação não ambígua da internação atual ainda aberta. Quando o paciente tiver mais de uma internação aberta, o sistema SHALL desambiguar exclusivamente pela correspondência única da data local de internação (`DD/MM/AAAA` no fuso `America/Bahia`) informada no censo. Ausência ou ambiguidade remanescente SHALL bloquear cadastro sem criar episódio provisório. Selecionar uma internação antiga SHALL NOT redirecionar uma escrita para outra internação.

#### Scenario: Internação ausente ou ambígua

- **WHEN** o paciente não tem uma internação atual identificável sem ambiguidade
- **THEN** o cadastro é bloqueado com a mensagem específica do motivo (`absent`, `no_open_admission` ou `ambiguous`)
- **AND** nenhum episódio ou pendência provisório é criado

#### Scenario: Desambiguação única por data de internação do censo

- **WHEN** o paciente está presente em uma única célula `(setor, leito)` da última foto do censo com identidade única de `Patient`
- **AND** possui duas ou mais internações canônicas abertas
- **AND** o campo `data_internacao` (`DD/MM/AAAA`) do censo corresponde à data local `America/Bahia` de admissão de exatamente uma internação aberta
- **THEN** o corte compartilhado e a elegibilidade de escrita resolvem essa internação única (`CUT_OK`) e permitem o cadastro de pendências nela
- **AND** as internações antigas sombreadas continuam monitoradas pela detecção de internações obsoletas

#### Scenario: Múltiplas internações abertas sem correspondência única no censo

- **WHEN** o paciente possui duas ou mais internações canônicas abertas e a `data_internacao` do censo está vazia, inválida, ou corresponde a zero ou mais de uma internação aberta
- **THEN** o cadastro permanece bloqueado como ambíguo (`multiple_open`)
- **AND** a interface exibe mensagem distinta informando existência de múltiplas internações em aberto sem desambiguação automática

#### Scenario: Paciente presente no censo sem nenhuma internação aberta espelhada

- **WHEN** o paciente está presente no censo atual, mas possui zero internações canônicas abertas
- **THEN** o cadastro é bloqueado com estado próprio (`no_open_admission`)
- **AND** a interface informa que ainda não há internação ativa espelhada para o paciente no momento

#### Scenario: Paciente ausente do censo atual

- **WHEN** o paciente não consta na última foto do censo atual
- **THEN** o cadastro é bloqueado como ausente (`absent`)
- **AND** a interface informa que o paciente não consta no censo atual

#### Scenario: Seleção de episódio anterior

- **WHEN** um usuário abre uma internação anterior de um paciente atualmente reinternado
- **THEN** somente as pendências daquele episódio são consultadas
- **AND** não é possível criar ou editar naquele episódio nem copiar automaticamente suas pendências para o atual

#### Scenario: Paciente deixa de constar no censo sem saída confirmada

- **WHEN** o paciente não consta mais no censo atual mas sua saída ainda não foi confirmada
- **THEN** a criação e a edição humana são bloqueadas
- **AND** o sistema não encerra pendências apenas por essa ausência
