# Tasks

## 1. Slice 1 — Fundação `bed_management` e aba `Leitos Disponíveis`

Contract: `slices/slice-001-available-beds-and-mode-shell.md`

- [x] S1 — Fundação `bed_management`, sidebar `Gestão de Leitos`, toggle `Materno-Infantil`/`Adulto` e aba `Leitos Disponíveis`.
      Contract: slices/slice-001-available-beds-and-mode-shell.md

## 2. Slice 2 — Extrator `Atender Solicitação de Transferência`, persistência e reconciliação

Contract: `slices/slice-002-transfer-requests-extraction-reconciliation.md`

- [x] S2 — Modelos (`SpecialtyWardMapping`, `TransferRequest`, `TransferRequestRevision`), parser `.xlsx`, reconciliação, extrator Playwright isolado e hook periódico na cadência do censo.
      Contract: slices/slice-002-transfer-requests-extraction-reconciliation.md

## 3. Slice 3 — Aba `Solicitações de Transferência Interna`, mutações com auditoria, histórico e grupo `Gestão de Leitos`

Contract: `slices/slice-003-transfer-requests-portal-audit-policy.md`

- [x] S3 — Política do grupo `Gestão de Leitos`, fila de pendentes + histórico, filtro por origem ou destino, e mutações locais auditadas em `TransferRequestRevision`.
      Contract: slices/slice-003-transfer-requests-portal-audit-policy.md

## 4. Slice 4 — Mapeamento `Especialidade + Acomodação → Setor` e sugestões `RESERVA INTERNA` + gênero do quarto

Contract: `slices/slice-004-specialty-mapping-and-reserva-interna-suggestions.md`

- [x] S4 — `SpecialtyWardMapping` gerenciável via Django Admin (iniciando vazia conforme Opção 2 aprovada), motor de sugestões `RESERVA INTERNA` com compatibilidade de gênero comum no quarto e exibição com orçamento fixo de queries.
      Contract: slices/slice-004-specialty-mapping-and-reserva-interna-suggestions.md

## 5. Verificação integrada final

- [x] 5.1 Executar gates oficiais `./scripts/test-in-container.sh quality-gate`, `./scripts/test-in-container.sh integration`, `uv run lint-imports` e `./scripts/markdown-lint.sh`, confirmando zero erros e zero regressões em `/beds/`.
- [x] 5.2 Executar verificação manual/assistida no portal dev (`docs/dev-verification.md` / skill `verify-sirhosp`) com conta efêmera membro e não membro de `Gestão de Leitos`, cobrindo toggle `Materno-Infantil`/`Adulto`, ambas as abas, sugestões e mutações auditadas.

## Workflow follow-up

- Executar os slices em ordem sequencial `S1 -> S2 -> S3 -> S4` via `openspec-change-loop` ou `openspec-slice-loop`.
- Arquivar a change somente após revisão humana e aprovação explícita.
