# Tasks

Plano elaborado com a skill `openspec-vertical-change-writer`: dois slices
verticais, sequenciais e revisáveis. Execução autorizada pelo usuário via
`/change-loop`; o controller atualiza as tarefas somente após aceite.

## 1. S1 — Tempo de internação no painel

- [x] 1.1 Implementar `LOS-PEND-S1`: resolver e exibir duração nas duas visões,
      oferecer ordenação crescente/decrescente e preservar filtros/comportamentos;
      comprovar PP-11/PP-12 com RED/GREEN, queries/HTTP e Playwright desktop/celular,
      ordenação multipágina e relatório sem P0/P1 após revisão independente.
      Contrato: [slice-001-tempo-internacao-no-painel.md](slices/slice-001-tempo-internacao-no-painel.md).

## 2. S2 — XLSX e paridade dos filtros

- [x] 2.1 Após aceite de S1, implementar `LOS-PEND-S2`: exportar as 22 colunas,
      duração numérica/vazia e nenhuma coluna dos dois IDs; comprovar PP-08 e a
      extensão de PP-11/PP-12 ao arquivo com RED/GREEN, regressões de todos os
      filtros, ordenação, seleção exata multipágina e download real, mantendo as
      proteções existentes; produzir relatório sem P0/P1 após revisão independente.
      Contrato: [slice-002-xlsx-e-paridade-dos-filtros.md](slices/slice-002-xlsx-e-paridade-dos-filtros.md).

## 3. Gate final transversal do controller

- [x] 3.1 Após aceitar S1/S2, confirmar os dois relatórios e executar o gate
      completo, integração separada e Markdown no estado final; conferir coerência
      dos artefatos e registrar as evidências antes de declarar
      `READY_FOR_HUMAN_FINAL_REVIEW`. Contratos: S1/S2 acima; procedimento e reparos
      limitados conforme `AGENTS.md`, sem criar terceiro slice só de testes.

### Comandos de validação

Para implementação, usar os caminhos oficiais de `AGENTS.md`:

```bash
./scripts/test-in-container.sh quality-gate
./scripts/test-in-container.sh integration
./scripts/markdown-lint.sh
```

O primeiro comando não inclui integração. Na investigação focada dentro do
`test-runner` já provisionado, comandos Python usam `uv`, por exemplo:

```bash
uv run --no-sync pytest -q tests/unit/test_pending_items_queries.py
uv run --no-sync pytest -q tests/integration/test_pending_items_export.py
uv run --no-sync pytest -q tests/integration/test_pending_items_browser.py
```

Essas seleções não substituem os gates oficiais nem autorizam execução no host
como evidência final. As jornadas usam o harness sintético local existente,
não a verificação assistida do portal implantado.

## Workflow follow-up

- Revisar e aprovar esta proposta e os contratos antes de iniciar execução.
- Após autorização, o controller executa S1 e S2 sequencialmente conforme
  `AGENTS.md`; não iniciar controllers concorrentes.
- Não fazer push, merge, deploy, sync ou archive sem autorização própria.
- Ao comunicar a entrega, destacar a remoção dos IDs técnicos e a nova coluna
  entre Nome e Unidade atual.
