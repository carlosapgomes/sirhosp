# Reconciliação de Internações Abertas Legadas — Runbook Operacional

> **Status: PROCEDIMENTO OPERACIONAL — execução em produção requer autorização
> explícita do operador, backup verificado e janela coordenada.**
>
> Este runbook orienta o saneamento controlado do estoque legado de internações
> abertas (`Admission` com `discharge_date IS NULL`) usando exclusivamente os
> comandos auditados e reversíveis do repositório (`remediate_stale_admission_pairs`,
> `resolve_ambiguous_duplicate_discharges`, `reconcile_admission_history` e
> `rollback_admission_reconciliation`). Nenhuma etapa fecha internações sem
> evidência autoritativa de saída (`DischargeRecord` / `DeathRecord`) ou
> confirmação estrutural da fonte.

## 1. Pré-condições obrigatórias

Antes de qualquer execução com `--apply` em produção:

1. **Backup verificado:** registrar um identificador não vazio em `--backup-ref`
   apontando para o backup pré-operação validado e restaurável.
2. **Etiqueta operacional:** definir um `--label` descritivo e não vazio
   identificando a janela/operação (ex.: `legacy-cleanup-20261220-canary`).
3. **Janela coordenada e workers drenados:** pausar ou drenar os workers de
   ingestão/censo (`process_ingestion_runs`, `run_adaptive_census_cycles`)
   conforme o runbook de manutenção antes de executar merges de pares.
4. **Sigilo clínico (zero PHI):** os comandos emitem apenas contadores agregados
   e UUIDs de lote/operação; nunca cole prontuários, nomes ou dados reais em
   tickets, logs públicos ou artefatos de desenvolvimento.

## 2. Sequência recomendada (dry-run -> canário -> lotes limitados)

Execute sempre o diagnóstico **dry-run** antes de qualquer mutação, na seguinte
ordem operacional:

### 2.1. Inspeção dry-run inicial

```bash
uv run python manage.py remediate_stale_admission_pairs --dry-run
uv run python manage.py resolve_ambiguous_duplicate_discharges
uv run python manage.py reconcile_admission_history
```

Verifique na saída agregada:

- `remediate_stale_admission_pairs`: pares simples (`O` + `C` com mesmo
  `admission_date` exato e `StaleAdmissionCase` aberto) elegíveis para merge;
- `resolve_ambiguous_duplicate_discharges`: internações abertas `O` com gêmea
  fechada `C` na mesma data local (`America/Bahia`) e `DischargeRecord` com
  `saida_em` válido, divididas em:
  - **Variante A (`variant_a`)**: `DischargeRecord` em status `pending`;
  - **Variante B (`variant_b`)**: `DischargeRecord` já `reconciled` vinculado a
    `C` via `mirror_exit`;
- `reconcile_admission_history`: coortes históricas gerais (`duplicates`,
  `discharges`, `mirror_exits`, `deaths`). O guard `COHORT_MIRROR_EXITS`
  impede que novas evidências com gêmea aberta na mesma data local entrem em
  `mirror_exits`, direcionando-as para `discharges:mirror_ambiguous`.

### 2.2. Canário limitado (Variant A / Variant B)

Autorize primeiro um canário pequeno (ex.: `--limit 5`) em
`resolve_ambiguous_duplicate_discharges`:

```bash
uv run python manage.py resolve_ambiguous_duplicate_discharges \
  --apply \
  --limit 5 \
  --label legacy-ambiguous-canary \
  --backup-ref bkp-YYYYMMDD-HHMM
```

Anote o `batch_uuid` impresso ao final (`applied batch_uuid=... items=...`).
Valide o resultado antes de avançar:

- os `ReconciliationEvent`s gerados no lote possuem
  `reason_code="operator_resolved_ambiguous"` e `details_json.backfill.batch_uuid`;
- na **Variante A**, `O.discharge_date` recebe `saida_em` e o `DischargeRecord`
  passa de `pending` para `reconciled` vinculado a `O`;
- na **Variante B**, `O.discharge_date` recebe `saida_em`, mantendo intactos a
  gêmea fechada `C` e o vínculo pré-existente do `DischargeRecord` com `C`
  (`mirror_exit`).

### 2.3. Execução em lotes limitados

Após validar o canário sem divergências:

1. Se houver pares elegíveis em `remediate_stale_admission_pairs`, siga o
   procedimento de canário (`--limit 5`) e lotes (`--limit 20` com
   `--validated-canary`) descrito em
   [stale-admission-pair-remediation.md](stale-admission-pair-remediation.md).
2. Processe o restante das duplicidades ambíguas com
   `resolve_ambiguous_duplicate_discharges --apply --limit 50` (repetindo em
   lotes limitados com `--label` e `--backup-ref` atualizados até `eligible=0`).
3. Reexecute o dry-run de `reconcile_admission_history` e aplique canário/lotes
   dentro dos caps (`50` inicial, `100` após lote histórico), se houver saldo
   elegível.

## 3. Rollback atômico de lote

Cada lote aplicado gera um `batch_uuid` único e reversível atomicamente pelo
comando `rollback_admission_reconciliation`:

```bash
uv run python manage.py rollback_admission_reconciliation --batch <batch_uuid>
```

Garantias do rollback para `resolve_ambiguous_duplicate_discharges`:

- **Validação prévia (duas fases):** o comando valida todos os pós-estados em
  modo somente leitura antes de escrever; se qualquer internação do lote tiver
  sofrido mutação incompatível posterior, o rollback aborta com zero escritas.
- **Variante A:** reabre `O` (`discharge_date=None`), grava evento inverso
  append-only (`reason_code="rollback"`, `rollback_of`) e restaura o
  `DischargeRecord` para `pending` (`admission=None`, `reconciled_at=None`).
- **Variante B:** reabre `O` (`discharge_date=None`), grava evento inverso
  append-only e **mantém o `DischargeRecord` (`mirror_exit` vinculado a `C`)
  intacto**, preservando a proveniência pré-existente do lote anterior.
- **Escopo único opcional:** um item isolado pode ser revertido via
  `rollback_admission_reconciliation --operation <operation_uuid>`.

## 4. Casos residuais sem evidência de saída

Internações abertas legadas que permaneçam sem `DischargeRecord` / `DeathRecord`
válido após os lotes limitados **não** devem ser fechadas manualmente no banco
sem evidência autoritativa:

- casos com `StaleAdmissionCase` classificados como `conclusive_no_exit`
  ("Aberta na fonte (AGHU)") exigem encerramento administrativo no sistema
  fonte (AGHU);
- casos classificados como `missing_from_source` ("Ausente na fonte (possível
  estorno)") exigem conferência administrativa na fonte antes de qualquer
  tratamento definitivo.
