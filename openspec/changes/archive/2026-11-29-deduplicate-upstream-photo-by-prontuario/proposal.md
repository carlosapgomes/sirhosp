# Change Proposal: deduplicate-upstream-photo-by-prontuario

## Why

Durante o primeiro deploy de produção do consumidor institucional `hgproxy`
(facilitador de checagem de exames laboratoriais de pacientes internados via
`GET /api/v1/inpatients/current`), o consumidor recusou continuamente a foto
com `conflicting_duplicate` (regra fail-closed de unicidade por prontuário).
Em ciclos reais de produção (ex.: 644 linhas para 632 prontuários únicos), o
sistema fonte emite de forma persistente ~11 pares de linhas para o mesmo
`(setor_codigo, setor, leito, nome)` com `source_admission_at` divergente, além
de casos pontuais de transferência durante a varredura (~10 min) em que o mesmo
prontuário aparece em dois leitos distintos.

Os consumidores internos do SIRHOSP (`process_census_snapshot`, `occupancy.py`,
`admissions_recovery.py`) já deduplicam `CensusSnapshot` localmente conforme a
semântica de cada domínio, mas `apps/upstream_api/photo.py` espelha as linhas
brutas sem deduplicação. Cada foto recusada bloqueia a publicação do censo no
consumidor externo e impede a checagem laboratorial de pacientes internados.

**Valor operacional**: desbloqueia o consumo confiável da foto upstream pela
equipe clínica, qualidade e gestão de prontuários no `hgproxy`, mantendo a
proveniência bruta do `CensusSnapshot` preservada para auditoria e para as
métricas de ocupação em `/beds`, sem alterar scraping nem exigir mudanças no
aplicativo cliente.

## What Changes

- Garantir unicidade por `prontuario` (normalizado com `strip()`) na foto
  servida por `GET /api/v1/inpatients/current` (contrato upstream v1.2).
- Aplicar regra de desempate determinística e totalmente ordenada em
  `apps/upstream_api/photo.py`, favorecendo registros mais recentes e ativos:
  1. `bed_status == "occupied"`;
  2. `source_movement_at` mais recente (não-nulo vence `null`);
  3. `source_admission_at` mais recente (não-nulo vence `null`);
  4. `leito` preenchido, depois `especialidade` preenchida;
  5. maior `pk` (observação mais tardia na varredura sequencial do ciclo).
- Adotar a **Opção A** para eventual divergência de `nome` no mesmo prontuário:
  aplicar a mesma regra determinística para sempre entregar 1 entrada por
  prontuário e contabilizar a ocorrência em log agregado sanitizado.
- Preservar a validação fail-closed D10 (`nome` vazio recusa a foto com `500
internal_error`) sobre todas as linhas brutas do ciclo, antes da
  deduplicação.
- Registrar observabilidade agregada e sanitizada (somente inteiros, sem PHI)
  no logger `apps.upstream_api` quando houver linhas colapsadas, sem alterar o
  envelope JSON da resposta.
- Atualizar `docs/upstream-api.md` e a suíte de testes unitários e de
  integração da API upstream.

## Non-Goals

- Nenhuma alteração no scraper DOM
  (`automation/source_system/current_inpatients/extract_census.py`), em
  `parse_census_csv` ou na persistência bruta de `CensusSnapshot` (preserva
  integralmente `daily-census-extraction`, `census-snapshot-processing`,
  `ADR-0005` e `ADR-0007`).
- Nenhuma migration, nova tabela ou `UniqueConstraint` em `CensusSnapshot`.
- Nenhuma alteração no comportamento de `/beds`, `occupancy.py`,
  `process_census_snapshot`, `PatientMovement`, `Admission` ou workers.
- Nenhum campo novo no payload JSON de `GET /api/v1/inpatients/current`
  (`captured_at`, `cycle_seq`, `row_count` e `patients` permanecem intactos).
- Nenhuma alteração no endpoint `GET /api/v1/patients/{prontuario}` ou no
  consumidor `hgproxy`.

## Capabilities

### New Capabilities

Nenhuma.

### Modified Capabilities

- `upstream-read-api`: a foto `GET /api/v1/inpatients/current` passa a garantir
  no máximo uma linha por `prontuario`, com seleção determinística do vencedor
  e registro agregado sanitizado de descartes.

## Impact

- **Código**: mudança localizada em `apps/upstream_api/photo.py`, documentação
  em `docs/upstream-api.md` e testes de `upstream_api`.
- **Domínio clínico e scraping**: impacto zero; `CensusSnapshot` continua
  armazenando todas as linhas brutas do sistema fonte.
- **Banco de dados e infra**: sem migrations, sem novas variáveis de ambiente,
  sem novas dependências e sem alteração em compose/systemd.
- **Consumidor (`hgproxy`)**: compatível imediatamente com o cliente atual;
  assim que o deploy subir, o próximo poll aceitará e publicará a foto.

## Risks

- **Ocultação de segundo ocupante em prontuário compartilhado (ex.: mãe + RN com
  nomes distintos)**: mitigado por decisão explícita de produto (Opção A),
  priorizando disponibilidade do facilitador laboratorial e mantendo
  rastreabilidade agregada via `dropped_divergent_name` no log sanitizado; os
  dados brutos seguem visíveis em `/beds` (`occupancy-v5`).
- **Mudança de contrato para testes existentes**: o cenário anterior
  `Duplicate row keys order by primary key` da spec v1 passa a ser substituído
  pela regra de unicidade por prontuário (v1.2), exigindo atualização explícita
  da spec, da documentação e do teste correspondente.
- **Vazamento de PHI em log de deduplicação**: mitigado por allowlist fechada
  de contadores inteiros no log e teste automatizado comprovando ausência de
  prontuário, nome e leito na saída de log.
