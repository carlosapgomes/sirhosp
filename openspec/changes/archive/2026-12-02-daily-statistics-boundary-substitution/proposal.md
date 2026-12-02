# Proposal

## Why

Dia sem censo aceito na janela de fronteira é hoje dia **permanentemente sem
relatório estatístico diário**: a seleção exige um censo aceito concluído na
janela de abertura `[00:00, 03:00)` e outro na de fechamento `[20:00, 00:00)`
(America/Bahia), e censos são capturas de ponto no tempo — não há extração
retroativa. Incidente registrado (29–30/11/2026): uma pausa de 19 h dos
produtores cruzou as duas janelas; os dois dias ficaram sem relatório
(`missing_accepted_closing_census` e `missing_accepted_opening_census`) e o
fallback manual de finalização recusou ambos. Falhas de janela única (ciclo
que falha à noite e só recupera após a meia-noite; indisponibilidade do
legado na madrugada) são recorrentes e produzem o mesmo dano.

Valor operacional para diretoria, qualidade e gestão de prontuários: a série
estatística diária deixa de ter buracos por perda de fronteira dentro de um
limite declarado, mantendo a degradação **explícita e auditável** em quality
codes — o consumidor sempre distingue um dia observado nas duas fronteiras de
um dia com fronteira substituída. O mecanismo de degradação já existe para
eventos operacionais (`d1_recovery_incomplete`/`d1_recovery_not_confirmed`,
persistidos em `quality_warnings_json` e exibidos como badges na página); o
que não existe é o caminho de fronteira.

## What Changes

- Substituição de fronteira ausente: para a **abertura**, a fotografia aceita
  mais próxima **do mesmo dia local** (concluída após 03:00, gap da borda da
  janela; nunca foto do dia anterior — evita dupla contagem); para o
  **fechamento**, a candidata mais próxima do limite do dia em dois pools —
  mesmo dia (concluída **antes da meia-noite**, gap clampado em zero após as
  20:00 — o straddler iniciado antes das 20:00 é candidato legítimo) ou
  **travessia coordenada** (concluída em [00:00, 01:00) do dia seguinte,
  quando mais próxima). Por construção não existe foto entre o fechamento
  de um dia e a abertura do seguinte — a derivação permanece intacta. Na
  travessia, a foto consumida passa a ser a **âncora do dia seguinte** e a
  abertura dele passa a ser estritamente posterior — a corrente de fotos
  continua íntegra, cada transição pertence a exatamente um dia, e a
  fronteira desloca sem duplicar. Janela de travessia limitada a 01:00:
  toda materialização ocorre depois disso (candidatos fixos, fotografia de
  fechamento estável entre revisões). Limite máximo global de 6 horas.
  Desempate: menor gap → mais recente → maior `pk`.
- Dois novos quality codes, detectados pela própria seleção (intrínsecos ao
  dado, não declarados pelo chamador) e persistidos em `quality_warnings_json`
  como **strings** (contrato atual preservado): `boundary_opening_substituted`
  e `boundary_closing_substituted`. O detalhe estruturado (fronteira, foto
  usada, gap em horas) vive em **campo novo aditivo** dedicado
  (`boundary_substitutions_json`), sem misturar formatos no campo existente.
- Materialização: dias com fronteira substituída dentro do cap tornam-se
  materializáveis tanto no caminho adaptativo (`--date <D-1>` pelo
  `census_orchestrator`) quanto no fallback manual (`--finalize`); a regra de
  distinção permanece (uma mesma fotografia nunca serve de abertura e
  fechamento), e os codes de substituição só são emitidos após a distinção
  passar.
- **Export XLSX passa a expor os quality codes** em cada planilha do ZIP (o
  export é um ZIP com um XLSX por setor; hoje só a página renderiza — um
  diretor que baixa o arquivo não vê a degradação; com substituição isso
  viraria omissão silenciosa).
- A data default do relatório **não muda**: continua sendo ontem quando ontem
  está completo (mesmo com fronteira substituída), com o banner de qualidade
  já existente visível na página.
- Sem backfill automático de histórico: dias já recusados só fecham por
  re-execução explícita do operador, dentro do lookback existente.

## Capabilities

### New Capabilities

(nenhuma)

### Modified Capabilities

- `daily-statistics-reporting`: fronteira ausente dentro do cap vira
  fronteira substituída com quality code persistido e visível (página e
  export), em vez de dia incompleto; resto da semântica de seleção,
  derivação e versionamento inalterado.

## Impacto e riscos

- **Semântica**: um relatório com fronteira substituída é menos preciso (a
  fotografia não está no limite do dia). Mitigado pelo cap de 6 h, pelos codes
  persistentes e pela renderização em página e export.
- **Incidente 29–30/11 — metade recuperável por esta change**: a pausa
  começou às 15:58 de 29/11, então a abertura de 29/11 foi observada
  normalmente (só o fechamento faltou) e o fechamento de 30/11 também existiu
  (ciclo das ~21:35; só a abertura faltou). Com a fórmula confirmada:
  **29/11 seria recuperado** — fechamento substituído pela foto das 14:41
  (gap 5 h 19, dentro do cap), com `boundary_closing_substituted` visível;
  **30/11 permaneceria sem relatório** — abertura candidata às 11:44 (gap
  8 h 44, fora do cap) e sem travessia aplicável. A prevenção de pausas
  longas segue sendo a disciplina de upgrade (commit `75af56a`); esta
  change reduz o dano dos modos de falha de janela única, incluindo o caso
  comum de ciclo noturno que só conclui logo após a meia-noite.
- **Compatibilidade**: revisões existentes não mudam; novo campo é aditivo
  (migration sem perda); consumers legados do export ganham o cabeçalho de
  qualidade — sem quebra de contrato.
- **Decisões confirmadas pelo operador (01/12/2026)**: abertura restrita ao
  mesmo dia local; fechamento com travessia coordenada em [00:00, 01:00) do
  dia seguinte (foto consumida vira âncora do dia seguinte; partição sem
  dupla contagem); gap medido da borda da janela; cap default 6 h
  (configurável, `0` restaura o fail-closed original, valores inválidos ou
  ≥ 12 h são recusados fail-closed); detecção intrínseca nos dois caminhos
  de materialização; campo dedicado para o detalhe; export com cabeçalho de
  qualidade por planilha; data default inalterada.
