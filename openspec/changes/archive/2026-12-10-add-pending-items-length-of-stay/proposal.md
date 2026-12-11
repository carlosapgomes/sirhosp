# Proposal

## Why

A equipe de Desospitalização e a gestão precisam consultar e ordenar o tempo de
internação em `/pendencias/` sem sair do acompanhamento das pendências. A
planilha deve levar esse contexto, dispensar IDs técnicos e manter o mesmo
recorte dos filtros aplicados, permitindo análise operacional confiável.

## What Changes

- Exibir o tempo de internação em dias junto à identificação do paciente nas
  visões por paciente e por pendência.
- Acrescentar ordenação numérica crescente e decrescente por tempo de
  internação, sem substituir a ordenação por tempo em aberto da pendência.
- Reutilizar o tempo informado na foto atual do censo, com fallback para a
  data da internação canônica atual; ausência não será convertida em zero.
- **BREAKING**: alterar o layout do XLSX, removendo `ID da pendência` e
  `ID da internação` e incluindo `Tempo de internação (dias)` entre `Nome` e
  `Unidade atual`. As demais colunas mantêm seu conteúdo e ordem relativa.
- Demonstrar por regressões e download real com dados sintéticos que o XLSX
  preserva filtros aplicados, ordenação e todos os resultados, além da página
  visível, com uma linha por pendência.

## Capabilities

### New Capabilities

Nenhuma nova capability; o comportamento pertence ao portal de pendências.

### Modified Capabilities

- `pending-items-portal`: acrescentar apresentação e ordenação do tempo de
  internação e revisar PP-08 para o novo layout e a paridade com os filtros.

## Impact

- Portal: `apps/pending_items/queries.py`, `views_aggregate.py` e
  `templates/pending_items/aggregate.html`.
- Exportação: `apps/pending_items/views_export.py` e `export.py`.
- Evidências: testes existentes de queries, portal, serialização, endpoints
  XLSX e jornadas Playwright em `tests/unit/` e `tests/integration/`.
- Banco e ingestão: usar `CensusSnapshot.tempo_internacao` e
  `Admission.admission_date` já existentes; sem migração, backfill, scraping,
  novos jobs ou novas dependências.
- Segurança e domínio: preservar autenticação, cache privado, histórico,
  permissões, indicadores e exclusões conservadoras de episódios ambíguos.

### Não objetivos

- Criar filtro por duração da internação ou mudar os limites de tempo em aberto.
- Alterar a página de censo, o cálculo de indicadores ou regras clínicas.
- Acrescentar o campo à consulta contextual histórica de internações.
- Criar exportação alternativa com o layout antigo ou snapshot persistido da
  listagem; cada requisição continua consultando os dados atuais.
- Automatizar acesso ao portal implantado ou usar dados reais na verificação.

### Riscos e limites

- Consumidores externos dependentes das posições ou dos IDs do XLSX precisarão
  se adaptar ao novo layout de 22 colunas.
- Duração do censo e cálculo por data podem divergir; a precedência da fonte,
  o fuso institucional e o tratamento de ausências serão explícitos no design.
- O filtro vigente é o aplicado via GET, não alterações ainda não submetidas
  no formulário. Dados ou tempo podem mudar entre abrir a página e exportar;
  a paridade será verificada com dataset e relógio controlados.

### Estado

Proposta preparada para revisão humana. A criação dos artefatos e dos slices
não autoriza implementação nem significa aceite dos slices.
