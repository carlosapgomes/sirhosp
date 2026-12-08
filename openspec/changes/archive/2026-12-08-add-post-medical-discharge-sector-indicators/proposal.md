# Proposal

## Why

A diretoria precisa identificar em quais setores se concentra a permanência
entre a alta médica e a saída efetiva, distinguindo demora por paciente de
impacto acumulado sobre os leitos. Os dois horários já são extraídos, mas o
portal ainda não os transforma em indicadores com cobertura e atribuição
setorial explícitas.

## What Changes

- Criar a página `Permanência após alta médica`, acessível pela página de
  altas, sem misturar os indicadores com o gráfico existente de volume.
- Apresentar mediana e percentil 90 do tempo até a saída, horas-leito,
  dias-leito equivalentes e leitos equivalentes no período.
- Tornar setor operacional o recorte principal, com tabela comparativa,
  seleção de setor e referência hospitalar; especialidade não será o eixo
  principal nem um filtro adicional nesta primeira entrega.
- Permitir períodos por calendário, intervalo personalizado e tendência
  semanal ou mensal, com identificação de períodos parciais.
- Atribuir o último setor censitário observado antes da saída, dentro da
  internação vinculada, como inferência histórica, nunca como comprovação
  de responsabilidade exclusiva pelo intervalo inteiro.
- Exibir cobertura temporal, cobertura setorial e exclusões; preservar
  `Setor não identificado` e não imputar horários ausentes ou negativos.
- Calcular somente sobre fontes existentes, por leitura, sem novas
  extrações, gravações clínicas, migrações ou materialização agendada.

### Não objetivos

- Criar taxa percentual sobre capacidade ou pacientes-dia, metas, semáforos
  de desempenho ou classificação automática de tempo como evitável.
- Prometer capacidade efetivamente recuperável, vagas simultâneas ou
  redução de custos a partir da soma de intervalos fragmentados.
- Repartir o intervalo por transferências, identificar causas ou atribuir
  responsabilidade clínica, individual ou exclusiva a uma equipe.
- Corrigir dados históricos, executar backfill/deploy ou acessar produção
  durante a implementação e verificação de desenvolvimento.
- Alterar o censo, reconciliação, catálogo oficial de capacidade, relatórios
  estatísticos materializados ou as séries atuais de altas.

## Capabilities

### New Capabilities

- `post-medical-discharge-indicators`: análise agregada da permanência após
  alta médica, unidades equivalentes, períodos, qualidade dos dados e
  atribuição inferida por setor operacional.

### Modified Capabilities

Nenhuma. O novo acesso contextual não modifica os contratos de contagem,
agrupamento ou autorização das páginas existentes.

## Impact

- Domínio de leitura em `apps/discharges/`, consumindo `DischargeRecord`,
  internação vinculada e fotografias históricas de `CensusSnapshot`.
- Rota, view fina e template em `apps/services_portal/`; pequeno resumo e
  link em `discharge_chart.html`.
- Testes unitários, integração HTTP/PostgreSQL e verificação de browser
  com dataset inteiramente sintético.
- Reutilizar Django Templates, Bootstrap e Chart.js; sem nova dependência,
  API pública, permissão, serviço ou agendador.

### Riscos

Classificação: **CRÍTICO pelo contexto hospitalar e uso gerencial**. Embora
seja uma projeção somente leitura, erro de unidade, cobertura ou setor pode
induzir decisões operacionais incorretas. Mitigar com fórmulas verificáveis,
atribuição fail-closed, ausência de identidade nos payloads, revisão
independente e cenários sintéticos de ponta a ponta, conforme `AGENTS.md`.

A análise exploratória agregada confirmou lacunas de horário e viabilidade
de vinculação censitária recente; ela não certificou cobertura histórica de
censos completos. O cadastro `Bed` estava vazio na consulta: não presumir
que exista uma tabela de mapeamento leito-setor utilizável em produção.

### Estado

Proposta para revisão. A criação destes artefatos não aprova implementação,
não altera fontes clínicas e não autoriza operação ou publicação.
