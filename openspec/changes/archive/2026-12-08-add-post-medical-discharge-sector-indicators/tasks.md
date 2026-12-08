# Tasks

Estado: PMDS-S1, PMDS-S2 e PMDS-S3 aceitos pelo controller após implementação,
validações e revisão independente. Gate integrado pós-aceites aprovado;
`READY_FOR_HUMAN_FINAL_REVIEW`.
Cada slice foi autorizado separadamente por `/slice-loop`; S3 permanece sem
commit, publicação ou archive automático. Todos seguem `AGENTS.md` e a
dependência sequencial S1 → S2 → S3. Cada grupo entrega seus testes e
metodologia junto com o comportamento, não apenas no gate final.

## 1. S1 — Indicadores hospitalares na página dedicada

Contrato: [slice-001-hospital-indicators.md](slices/slice-001-hospital-indicators.md).

- [x] 1.1 Demonstrar RED e implementar seleção do mês anterior, validade dos
      intervalos, quantis e unidades; verificar exemplos numéricos e virada de
      mês/fuso em testes unitários, registrando RED/GREEN no relatório PMDS-S1.
- [x] 1.2 Entregar rota autenticada, cards hospitalares, perdas temporais,
      metodologia e estados vazios; verificar HTTP real, cache privado e
      ausência de escritas/identidade com testes de integração PostgreSQL.
- [x] 1.3 Executar validações oficiais aplicáveis e verificação de renderização
      do slice; entregar `/tmp/sirhosp-slice-PMDS-S1-report.md` e obter revisão
      independente sem P0/P1 antes do aceite pelo controller.

## 2. S2 — Setores históricos e cobertura reconciliável

Contrato: [slice-002-sector-attribution.md](slices/slice-002-sector-attribution.md).

- [x] 2.1 Demonstrar RED para atribuição histórica e implementar resolução
      conservadora em lote no SQL (apenas `reconciled`/`already_reconciled`,
      internação não mesclada, `bed_status=occupied` e `strip()`); verificar
      vínculos, fotografias elegíveis, ambiguidade, ausência de código e
      proibição de mapa atual em integração.
- [x] 2.2 Entregar tabela/seleção por setor operacional (inclusive filtro de
      `Setor não identificado`), linha desconhecida, cobertura dupla e
      defasagem; verificar reconciliação de totais e horas, referência
      hospitalar e metodologia com unitários e jornada Playwright.
- [x] 2.3 Comprovar escala de consultas nas coortes sintéticas 10/100 e
      crescimento de fotografias distintas, além de ausência de mutação;
      executar validações aplicáveis, entregar
      `/tmp/sirhosp-slice-PMDS-S2-report.md` e obter revisão independente sem P0/P1.

## 3. S3 — Períodos, tendência e entrada pelas altas

Contrato: [slice-003-periods-trend-navigation.md](slices/slice-003-periods-trend-navigation.md).

- [x] 3.1 Demonstrar RED e entregar presets, intervalo customizado limitado,
      comparação e denominador parcial (com guarda `T <= 0`); verificar
      calendário bissexto, futuros, erros de formulário (incluindo ação para
      limpar filtro de setor) e nenhum fallback silencioso por testes
      unitários/HTTP.
- [x] 3.2 Entregar tendência semanal/mensal com referência hospitalar, tabela
      acessível mais detalhada que o gráfico (`N`, `V`, cobertura, mediana, P90,
      `D`, `L`) e buckets nulos/parciais; verificar dados e renderização real
      usando Chart.js fixado e bloqueio de rede externa no teste Playwright.
- [x] 3.3 Acrescentar resumo compacto (somente projeção temporal, sem
      `CensusSnapshot`) e link na página de altas, preservando gráficos atuais;
      verificar navegação, filtros, metodologia, consultas e regressões com a
      jornada sintética e os testes existentes de altas.
- [x] 3.4 Executar validações aplicáveis, entregar
      `/tmp/sirhosp-slice-PMDS-S3-report.md` com evidência de browser e obter
      revisão independente sem P0/P1 antes do aceite.

## 4. Gate integrado da change

- [x] 4.1 Após os três aceites, executar
      `./scripts/test-in-container.sh quality-gate` e registrar saída/exit status
      no estado final; esse gate inclui check, unitários, lint e typecheck.
- [x] 4.2 Executar separadamente `./scripts/test-in-container.sh integration`,
      incluindo a jornada Playwright sintética sem skips de infraestrutura;
      verificar toda a matriz de aceitação e ausência de regressões.
- [x] 4.3 Validar artefatos com
      `openspec validate add-post-medical-discharge-sector-indicators --strict`
      e `./scripts/markdown-lint.sh`; confirmar rastreabilidade dos cenários,
      estado das tasks e nenhum dado sensível no diff/evidências.

## Comandos e verification

Gates oficiais e política de reparos: `AGENTS.md`. Execução Python local
focada pode usar `uv run pytest ...` apenas como diagnóstico, nunca substitui
os comandos containerizados. Se necessário obter assets fixados, seguir o
manifesto existente usando
`uv run python tests/fixtures/browser_assets/fetch_pinned_assets.py` no
ambiente de desenvolvimento; registrar fonte/checksum do Chart.js adicionado.

Browser deve rodar com `live_server`, banco de testes e fixtures sintéticas;
seguir `tests/integration/test_pending_items_browser.py`. Não executar
verificação no portal implantado nem abrir o legado como efeito desta change.

## Workflow follow-up

- Proposta, design e contratos revisados pelo usuário; os três slices foram
  executados sob autorizações individuais de `/slice-loop` e aceitos após
  revisão independente. Commits posteriores autorizados: S1 (`88cc00f`) e
  S2 (`96b6767`). S3 permanece sem commit.
- S3 aceito na segunda revisão, `OK with notes`, após correção dos três P1.
  Estado revisado: `0b2de494a157ead36b7092ae8f642b2735ec311d14b48650b8402c0dcf0dffcb`.
  Evidências: `/tmp/sirhosp-PMDS-S3-bnjh9dkp/reports/review-2.md` e
  `/tmp/sirhosp-slice-PMDS-S3-report.md`. Gates do reparo: 4.984 unitários e
  1.455 testes de integração, incluindo Playwright real, aprovados.
- P2 não bloqueadores de S3, registrados e adiados: explicação de comparação
  parcial na resposta de setor inválido (F4) e overflow da comparação para
  datas customizadas no início do ano 0001 (F5). Não foram corrigidos neste
  ciclo limitado aos P1; referência: relatório da segunda revisão de S3.
- Gate integrado executado pelo controller após os três aceites: check,
  4.984 unitários, lint, typecheck e 1.455 testes de integração aprovados,
  sem nova repetição. Logs: `/tmp/sirhosp-PMDS-S3-bnjh9dkp/logs/`, arquivos
  `controller-final-quality-gate.log` e `controller-final-integration.log`.
  Código e testes permaneceram idênticos ao estado aceito; somente tasks
  receberam bookkeeping. OpenSpec estrito e Markdown lint aprovados.
- O controller encerra após o aceite e gate integrado, sem commit ou
  publicação automática; workers não marcam tasks.
- P2 não bloqueador de S2, registrado e adiado: nome histórico vazio mais
  recente pode manter rótulo anterior. Evidência e disposição em
  `/tmp/sirhosp-PMDS-S2-qyourrfr/reports/review-2.md`; não ampliar S3
  silenciosamente para corrigir esse ponto.
- Push, deploy, sync e archive somente sob autorização explícita.
- Follow-up separado (fora desta change somente leitura): caso a evidência de
  escala em produção ou testes mostre necessidade, avaliar change própria para
  persistir elegibilidade pré-calculada dos censos na captura (com backfill
  histórico).
