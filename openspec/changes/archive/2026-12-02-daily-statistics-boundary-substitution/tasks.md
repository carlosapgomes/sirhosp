# Tasks: daily-statistics-boundary-substitution

## 1. Slice: substituição na seleção (DSBS-S1)

Contrato: [slices/slice-001-substituicao-selecao.md](slices/slice-001-substituicao-selecao.md).

- [x] TDD: testes unitários da seleção — substituição de abertura (mesmo dia,
      após 03:00, gap da borda; **nunca** foto do dia anterior) e de
      fechamento nos dois pools (mesmo dia **antes da meia-noite**, gap =
      max(0, 20:00 − conclusão) — straddler iniciado antes das 20:00 e
      concluído depois é candidato com gap 0 e a vencedora é a última foto
      do dia; travessia em [00:00, 01:00) do dia seguinte quando mais
      próxima; no empate exato de gap vence a mais recente); coordenação:
      foto consumida vira âncora do dia seguinte (**forçada**, inclusive
      com sobreposição de início), abertura dele é estritamente posterior,
      dia anterior incompleto não consome foto, cascata quando a consumida
      era a única da janela (abertura substituída com âncora = consumida);
      estabilidade: candidatos de travessia fixos a partir de 01:00; guarda
      do cap `0` (nenhum pool avaliado, inclusive foto exatamente à
      00:00:00); recusa além do cap e sem candidata; desempate (menor gap →
      mais recente → maior pk); colisão com a fronteira oposta e dia com
      foto única elegível (dia incompleto, **sem** code emitido); **partição
      com derivação real**: regressões comparando dias adjacentes COM
      movimentação e persistência de eventos (18:00 + straddler 20:05;
      19:55 + travessia 00:55; 00:15 + 00:45 na travessia)
- [x] **Reverter `apps/statistics_reports/events.py` ao HEAD** (remover
      `_night_photographs` e o aditamento de `_census_chain` — Opção 3B
      aprovada; a derivação volta a operar 100% sobre `captured_at`, fora do
      blast radius) e reverter o teste de integração correspondente
- [x] Implementar em `apps/statistics_reports/selection.py`: candidatos por
      janela (abertura mesmo-dia; fechamento mesmo-dia até a meia-noite com
      gap clampado + travessia coordenada com reavaliação pura de D sobre
      `IngestionRun` — sem ler `DailyStatisticsReport` — e pulo de foto
      consumida na abertura do dia seguinte), cap via setting, emissão dos
      codes apenas após a distinção passar (D4)
- [x] Comandos: `./scripts/test-in-container.sh unit`

## 2. Slice: setting, persistência e materialização (DSBS-S2)

Contrato: [slices/slice-002-setting-persistencia.md](slices/slice-002-setting-persistencia.md).

- [x] TDD: setting lido de `config/settings.py`
      (`STATISTICS_BOUNDARY_SUBSTITUTION_MAX_HOURS`, **inteiro** 0–11);
      valores inválidos (negativos, não numéricos, não inteiros, ≥ 12)
      recusados fail-closed na materialização; `0` restaura o comportamento
      atual; migration aditiva do `boundary_substitutions_json` (default
      lista vazia, sem perda) em `apps/statistics_reports/models.py`;
      `--date` e `--finalize` materializam dia com substituição dentro do cap
      (codes como strings na lista existente; detalhe no campo dedicado);
      motivo estruturado persiste além do cap; sem backfill automático
- [x] Implementar: `config/settings.py`, migration
      `apps/statistics_reports/migrations/`, `materialization.py`
      (`gap_hours` com 1 casa decimal; campo dedicado fora do
      `source_fingerprint`), `materialize_daily_statistics.py`
- [x] Propagação: `compose.hospital.yml` (`x-app-environment`),
      `deploy/systemd/sirhosp-daily-statistics.service` (`-e` explícito e
      `Environment=...=6` antes do `EnvironmentFile`), `.env.example`
- [x] Comandos: `./scripts/test-in-container.sh unit`

## 3. Slice: export com cabeçalho de qualidade (DSBS-S3)

Contrato: [slices/slice-003-export-qualidade.md](slices/slice-003-export-qualidade.md).

- [x] TDD: cada XLSX do ZIP traz o cabeçalho com os quality codes e, para os
      de substituição, o gap (ex. `boundary_closing_substituted (gap 5.3h)`);
      dia sem codes exibe marcador explícito de ausência de degradação;
      `StatisticsExportLog.row_count` inalterado
- [x] Implementar em `apps/statistics_reports/export.py` (lendo o campo
      dedicado para os gaps)
- [x] Comandos: `./scripts/test-in-container.sh unit`

## 4. Slice: integração e superfície (DSBS-S4)

Contrato: [slices/slice-004-integracao-superficie.md](slices/slice-004-integracao-superficie.md).

- [x] Testes de integração: página `/statistics/` renderiza o badge do code de
      substituição para dia substituído (template existente, string) e a data
      default segue a regra atual (ontem completo, inclusive substituído);
      export autenticado contém o cabeçalho de qualidade em todas as
      planilhas do ZIP
- [x] Comandos: `./scripts/test-in-container.sh unit` e
      `./scripts/test-in-container.sh integration`

## 5. Guarda fail-closed de monotonicidade da cadeia (DSBS-SG)

Contrato: [slices/slice-005-guarda-monotonicidade.md](slices/slice-005-guarda-monotonicidade.md).

- [x] TDD: cadeia com `previous.captured_at > photograph.captured_at`
      (execuções concorrentes) recusa com `EventDerivationError` explícito
      em vez de matching clínico vazio ou `IntegrityError` opaco no
      `bulk_create`
- [x] Implementar a guarda em `apps/statistics_reports/events.py`
      (`_census_chain`), sem alterar a semântica da derivação
- [x] Comandos: `./scripts/test-in-container.sh unit`

## 6. Encerramento

- [x] `./scripts/test-in-container.sh quality-gate`
- [x] `openspec validate "daily-statistics-boundary-substitution" --strict`
