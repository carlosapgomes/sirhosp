# Design

## Context

Motivação e evidências de produção: `proposal.md`. Estado atual no código:

- `automation/source_system/current_inpatients/extract_census.py` lê o DOM do
  sistema fonte sem deduplicar linhas (contrato explícito de
  `openspec/specs/daily-census-extraction/spec.md`), com validação de
  paginação, confirmação de setor e associação local de tooltips. As
  duplicatas persistentes de mesmo `(setor_codigo, setor, leito, nome)` com
  `source_admission_at` divergente originam-se da própria tabela do sistema
  fonte, e duplicatas de leito já eram documentadas antes mesmo da migração
  para DOM (`ADR-0005`, `ADR-0007`).
- `apps/census/management/commands/extract_census.py` persiste todas as linhas
  em um único `CensusSnapshot.objects.bulk_create(...)` dentro de
  `transaction.atomic()`, preservando a proveniência bruta exigida por
  `openspec/specs/census-snapshot-processing/spec.md` e pela ocupação v3–v5.
- Todos os consumidores internos já deduplicam `CensusSnapshot` localmente
  conforme sua necessidade (`process_census_snapshot`, `occupancy.py`,
  `admissions_recovery.py`).
- `apps/upstream_api/photo.py` (`patient_rows`) consulta `CensusSnapshot`
  filtrado apenas por `exclude(prontuario="")` e retorna todas as linhas
  brutas ordenadas por `(setor, setor_codigo, leito, prontuario, pk)`.
- O consumidor `hgproxy` tem finalidade específica de facilitador de checagem
  de exames laboratoriais de pacientes internados (não missão crítica de
  gestão de leitos) e recusa fotos com prontuários duplicados e divergentes.

## Goals / Non-Goals

**Goals:**

- Garantir exatamente uma entrada por `prontuario` em
  `GET /api/v1/inpatients/current`, com regra determinística que favorece
  registros ativos e datas mais recentes.
- Manter `CensusSnapshot`, scraper, parser, ocupação `/beds` e processamento
  clínico 100% intactos.
- Preservar fail-closed D10 (`nome` vazio → `500 internal_error`), idempotência
  entre polls, ordenação estável de wire e ausência total de PHI em logs.
- Preservar a simplicidade operacional da fase 1 (Django puro, sem migration,
  sem nova tabela, sem dependência externa, sem mudança no cliente).

**Non-Goals:**

- Deduplicar linhas no scraper, em `parse_census_csv` ou na persistência.
- Alterar `ADR-0005`, `ADR-0007`, `occupancy.py` ou `process_census_snapshot`.
- Adicionar campos novos ao JSON de resposta ou criar tabela de auditoria de
  descartes.
- Alterar `GET /api/v1/patients/{prontuario}` ou a autenticação/middleware.

## Decisions

### D1 — Deduplicação exclusivamente na fronteira `apps/upstream_api/photo.py`

A deduplicação por `prontuario` vive em uma função pura dedicada em
`apps/upstream_api/photo.py`, chamada por `patient_rows(run)`.

**Justificativa**: `apps/upstream_api` foi isolado na v1 exatamente para deter
o contrato externo sem contaminar os apps clínicos. Manter a regra nessa camada
preserva integralmente a proveniência bruta de `CensusSnapshot`, evita
migrations e corrige inclusive o último run já persistido em produção no
instante do deploy.

**Alternativas descartadas**:

- _Deduplicar no scraper/CSV_: viola `daily-census-extraction/spec.md` e quebra
  a conferência de `source_total` e os diagnósticos de `/beds`.
- _Deduplicar em `parse_census_csv` ou via `UniqueConstraint` em
  `CensusSnapshot`_: viola `census-snapshot-processing/spec.md`, `ADR-0005` e
  `ADR-0007`, destrói proveniência bruta e exige migration.

### D2 — Chave determinística de seleção do vencedor (ordem total)

As linhas de paciente de um ciclo são agrupadas por `row.prontuario.strip()`.
Quando um grupo contém mais de uma linha, vence a linha que maximiza a tupla:

```python
(
    row.bed_status == BedStatus.OCCUPIED,
    row.source_movement_at is not None,
    row.source_movement_at or _EPOCH_MIN_UTC,
    row.source_admission_at is not None,
    row.source_admission_at or _EPOCH_MIN_UTC,
    bool(row.leito.strip()),
    bool(row.especialidade.strip()),
    row.pk,
)
```

Ordem de precedência e racional:

1. **`bed_status == "occupied"`**: impede que uma linha residual com status não
   ocupado (ex.: `reserved`/`empty` com movimentação de limpeza recente) vença
   um registro de paciente efetivamente ocupado.
2. **`source_movement_at` mais recente** (não-nulo vence `null`): resolve
   transferências ocorridas durante a varredura de ~10 min (2 camas com mesmo
   `source_admission_at`), elegendo a cama de destino.
3. **`source_admission_at` mais recente** (não-nulo vence `null`): resolve os
   casos persistentes de mesma cama com `source_admission_at` divergente,
   favorecendo o vínculo de internação mais recente.
4. **Completude operacional (`leito` preenchido, depois `especialidade`
   preenchida)**: desempata registros sem diferença temporal favorecendo a
   linha mais informativa (alinhado a `process_census_snapshot`).
5. **Maior `pk`**: ordem total absoluta e determinística; como o scraper varre
   setores em sequência e persiste via um único `bulk_create`, o maior `pk`
   representa a observação mais tardia dentro do ciclo.

### D3 — Política para `nome` divergente no mesmo `prontuario` (Opção A)

Quando duas linhas compartilham `prontuario.strip()` mas apresentam `nome`
normalizado (`" ".join(row.nome.split()).casefold()`) divergente, o sistema
**não** recusa a foto: aplica a mesma regra determinística de D2 para emitir 1
entrada por `prontuario` e contabiliza a ocorrência em
`dropped_divergent_name` no log agregado sanitizado.

**Alternativa descartada (Opção B — fail-closed `500`)**: embora mais rígida
para casos raros como mãe + RN compartilhando prontuário, bloquearia toda a
checagem laboratorial no `hgproxy` até intervenção manual na origem.

### D4 — Validação D10 permanece antes da deduplicação

A verificação de `row.nome.strip()` continua executando sobre **todas** as
linhas de paciente retornadas do banco para o run, antes da deduplicação. Se
qualquer linha de paciente do ciclo tiver `nome` vazio, `InvalidPhotoRow` é
levantada e a foto inteira falha fechado com `500 internal_error`. Uma linha
corrompida nunca é ocultada silenciosamente por outra linha do mesmo
prontuário.

### D5 — Observabilidade agregada sanitizada sem alteração do payload JSON

A função de deduplicação retorna as linhas vencedoras e um resumo somente de
inteiros:

- `raw_rows`: total de linhas de paciente lidas do run;
- `unique_rows`: total de linhas após deduplicação;
- `dropped_total`: `raw_rows - unique_rows`;
- `dropped_same_bed`: descartes cuja linha descartada compartilha
  `(setor_codigo, setor, leito)` com a vencedora;
- `dropped_different_bed`: descartes cuja linha descartada possui
  `(setor_codigo, setor, leito)` distinto da vencedora;
- `dropped_divergent_name`: descartes cujo `nome` normalizado difere do `nome`
  normalizado da vencedora.

Quando `dropped_total > 0`, `apps/upstream_api/photo.py` emite um registro
`INFO` no logger `apps.upstream_api` contendo apenas `cycle_seq` e esses
contadores inteiros — nunca `prontuario`, `nome`, `leito`, `setor` ou
timestamps. O payload JSON da resposta mantém exatamente as chaves
`captured_at`, `cycle_seq`, `row_count` (igual a `len(patients)`) e `patients`.

### D6 — Ordenação final de wire e contrato v1.2

Após a deduplicação, a lista final é ordenada por
`(row.setor, row.setor_codigo, row.leito, row.prontuario, row.pk)` ascendente.
Polls repetidos sobre o mesmo estado de banco continuam devolvendo payloads
byte-idênticos e sem efeitos colaterais. A regra é documentada como contrato
v1.2 em `docs/upstream-api.md`.

## Impact Summary

- **Domínio clínico**: sem impacto; modelos `Patient`, `Admission`,
  `PatientMovement` e `CensusSnapshot` inalterados.
- **Scraping**: sem impacto; `extract_census.py` e gates de completude
  inalterados.
- **Banco de dados**: sem migrations, sem índices novos, sem mutação em leitura.
- **Operação (Fase 1)**: sem novos serviços, filas, variáveis de ambiente ou
  passos de deploy além da atualização da imagem/código.

## Risks / Trade-offs

- [Prontuário compartilhado com nomes distintos perde a linha descartada na
  foto upstream] → Aceito pela Opção A para o escopo laboratorial do `hgproxy`;
  visibilidade preservada no log agregado (`dropped_divergent_name`) e em
  `/beds`.
- [Ordenação baseada em `pk` como último desempate depende da ordem de inserção
  do `bulk_create`] → No PostgreSQL com `bulk_create` em lote único, a ordem
  de `pk` reflete fielmente a sequência de varredura dos setores; ainda assim,
  os critérios 1–4 resolvem os casos reais antes de chegar ao `pk`.
- [Log por requisição quando há duplicatas] → A cadência esperada é ~1 poll a
  cada 2 h; um registro `INFO` por poll com contadores inteiros tem volume
  desprezível e facilita auditoria operacional.
