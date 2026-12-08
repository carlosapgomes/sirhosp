# PMDS-S3 — Períodos, tendência e navegação pelas altas

## Identidade e objetivo

Change: `add-post-medical-discharge-sector-indicators`.
Tasks: [grupo 3](../tasks.md#3-s3--períodos-tendência-e-entrada-pelas-altas).
Completar a análise com períodos/comparação, gráfico e entrada contextual,
sem alterar o gráfico de saídas existente. Dependência: PMDS-S2 aceito.

## Ler primeiro

- `AGENTS.md`, `PROJECT_CONTEXT.md`, [proposal](../proposal.md).
- [Design D2–D3 e D7–D9](../design.md).
- [Spec completa](../specs/post-medical-discharge-indicators/spec.md).
- Página, domínio e testes entregues por S1/S2.
- `apps/services_portal/templates/services_portal/discharge_chart.html`,
  `views.py`, `urls.py`.
- `tests/unit/test_services_portal_dashboard.py`,
  `tests/integration/test_discharge_indicators.py` e jornada de S2.
- `tests/fixtures/browser_assets/SOURCES.md` e
  `fetch_pinned_assets.py`.

## Requisitos e evidências planejadas

- **R1:** presets e custom até 366 dias delimitam uma única coorte.
  Evidência: mês anterior, ano bissexto, fim local inclusivo, erros
  acionáveis para futuro/limite/inversão/agrupamento ou setor desconhecido
  (com link/ação direta para limpar apenas o filtro setorial mantendo o
  período).
- **R2:** parcial usa um único as_of e denominador decorrido explícito (com
  guarda `T <= 0` tornando `L` indisponível à meia-noite exata). Evidência:
  relógio fixo, fórmula numérica, caso `T <= 0` e ausência de comparação
  enganosa.
- **R3:** comparação anterior e buckets usam registros individuais e o mesmo
  filtro. Evidência: comparação por mês civil ou igual duração conforme D7,
  semanas segunda-feira, bordas parciais e mediana hospitalar independente.
- **R4:** gráfico real não transforma ausências em zero; tabela acessível
  apresenta visão mais detalhada que o gráfico (`N`, `V`, cobertura, mediana,
  mediana hospitalar quando filtrado, `P90`, `horas-leito`/`dias-leito` e
  `leitos equivalentes` sobre `T` do bucket na janela) e confere com os
  dados. Evidência: Chart.js fixado, bucket nulo e zero real.
- **R5:** resumo do mês anterior abre a análise no mesmo preset e executa
  apenas projeção temporal (sem resolução de `CensusSnapshot`), preservando
  volume, médias móveis e análise horária atuais. Evidência: navegação
  Playwright, contagem de queries e suíte de regressão existente.
- **R6:** troca de filtros só lê dados e não expõe identidade ou informações
  clínicas em HTML, JSON ou logs. Evidência: inspeção e integração HTTP.

## Expected blast radius

- Indicadores/períodos no domínio de altas, view/template dedicado e
  resumo mínimo em `discharge_chart.html`.
- Testes unitários/HTTP e extensão da jornada Playwright existente da change.
- Fixture Chart.js da versão usada, checksum/fonte e pequena adaptação do
  mecanismo de assets fixados, caso necessária.
- Sem novo pacote, endpoint de exportação, acesso nominal, alteração de
  modelos ou da política do gráfico principal de altas.

## Failing-before plan

Adicionar testes dos filtros, comparações e buckets antes da implementação.
Registrar RED da navegação, filtro customizado e gráfico ausentes.
Não simular Chart.js para obter GREEN: comprovar renderização do canvas,
séries e tabela na jornada real.

## Constraints específicas

D7 define os presets e comparação; não criar janelas independentes ocultas.
O resumo das altas declara mês anterior e V/N, sem reutilizar silenciosamente
`?dias=` e sem acionar consultas históricas de `CensusSnapshot`. A série do
novo gráfico é duração mediana em horas, não uma taxa oficial. Bucket vazio é
nulo; equivalências usam a mesma coorte sem recorte dos intervalos entre meses.
Arredondar só para exibir. Nenhum teste ou screenshot usa produção ou dado
clínico real.

## Validation e runtime evidence

- Testes focados R1–R6, inclusive calendário e parâmetros malformados.
- Jornada de browser: login → altas → resumo → análise → setor → período
  customizado → semana/mês → desconhecidos → estado sem dados → retorno.
- Verificar mobile/desktop sem valores essenciais ocultos; a tabela deve
  permitir interpretar os dados sem depender do tooltip.
- Validar ausência de erros JS e rede externa; asset faltante bloqueia,
  não autoriza skip ou stub.
- Gates oficiais por `AGENTS.md`; o gate integrado dos três slices roda
  novamente no estado final e inclui integração separadamente.
- Lint Markdown e validação OpenSpec no estado final dos artefatos.

## Acceptance criteria

- [ ] R1 e R2 mostram datas/denominador corretos e rejeitam consultas inválidas.
- [ ] R3 e R4 conferem nos testes numéricos e no gráfico real.
- [ ] R5 preserva indicadores existentes e oferece navegação funcional.
- [ ] R6 demonstra leitura, privacidade e nenhuma mudança de fontes.
- [ ] Matriz final da spec possui evidência; não há P0/P1 pendente.

## Escalonamento

Retornar `BLOCKED_NEEDS_DECISION` se fórmulas/períodos exigirem decisão nova,
se faltar asset/browser sem caminho de verification confiável, ou se
performance exigir migração/materialização fora do design.
Não ampliar para exportação, especialidade, taxa ou metas.

## Relatório e handoff

Produzir `/tmp/sirhosp-slice-PMDS-S3-report.md` conforme `AGENTS.md`:
R1–R6 → evidências, RED/GREEN, arquivos, comandos/exit status, jornada e
capturas sintéticas, desvios/levers e pendências reais.

Implementar somente este slice aprovado, sem marcar tasks, commit, push,
merge ou archive. Finalizar com `READY_FOR_REVIEW` e caminho do relatório,
ou bloqueio documentado. O controller executa aceite e gate final.
