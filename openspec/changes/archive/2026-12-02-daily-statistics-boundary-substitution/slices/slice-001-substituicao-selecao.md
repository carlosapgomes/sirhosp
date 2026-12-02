# S1 — Substituição de fronteira na seleção

## Identity e objetivo

- ID: `DSBS-S1`; change: `daily-statistics-boundary-substitution`.
- Tasks: [grupo 1](../tasks.md#1-slice-substituição-na-seleção-dsbss1).
- Estado: proposto; executar somente após aprovação da change e deste contrato.
- Objetivo: a seleção do dia estatístico substitui fronteira ausente pela
  fotografia aceita mais próxima do limite do dia (abertura: mesmo dia;
  fechamento: mesmo dia antes da meia-noite — incluindo o straddler com
  gap 0 — ou travessia coordenada em [00:00, 01:00) do dia seguinte),
  dentro do cap, com codes emitidos somente após a distinção passar.

## Read first

- `AGENTS.md` na raiz (políticas globais).
- [Proposal](../proposal.md) e [Design D1–D4](../design.md).
- [Delta de spec](../specs/daily-statistics-reporting/spec.md) — requirement
  MODIFIED "O dia estatístico usa censos concluídos em limites locais
  explícitos" e ADDED "Uma fotografia nunca serve de abertura e fechamento".
- Spec atual `openspec/specs/daily-statistics-reporting/spec.md`.
- `apps/statistics_reports/selection.py` (janelas, `_first_accepted`,
  motivos estruturados, `QUALITY_MISSING_ANCHOR` como precedente de
  degradação).
- `tests/unit/test_statistics_reports_*` existentes (padrão de fixtures da
  seleção).

## Requirements e evidência planejada

| ID  | Entrega observável e fonte                                                                                                                                                                                                                                     | Evidência planejada                                                                                   |
| --- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| R1  | Abertura substituída: foto do mesmo dia após 03:00, mais próxima, gap = conclusão − 03:00; nunca foto do dia anterior                                                                                                                                          | Unitários por caso, incluindo desempates e recusa de foto de D−1                                      |
| R2  | Fechamento substituído mesmo-dia: foto antes da meia-noite (gap = max(0, 20:00 − conclusão)); straddler iniciado antes das 20:00 e concluído depois é candidato com gap 0; vencedora é a última foto do dia                                                    | Unitários por caso, incl. straddler                                                                   |
| R3  | Fechamento substituído por travessia: foto em [00:00, 01:00) de D+1 quando mais próxima (empate exato de gap: vence a mais recente); foto consumida vira âncora de D+1 (forçada, inclusive com sobreposição de início); abertura de D+1 estritamente posterior | Unitários de coordenação entre dias                                                                   |
| R3a | Cascata: consumida era a única da janela de D+1 → abertura de D+1 substituída com âncora = consumida                                                                                                                                                           | Unitário                                                                                              |
| R3b | Dia anterior incompleto não consome foto (ela segue como abertura real de D+1); descoberta por reavaliação pura de D sobre IngestionRun                                                                                                                        | Unitários                                                                                             |
| R4  | Partição por construção: sem fotos entre o fechamento de D (última do dia ou primeira da travessia) e a abertura de D+1 — noite segue par direto na derivação; cada transição em exatamente um relatório                                                       | Unitários comparando derivações REAIS de dias adjacentes (com movimentação e persistência de eventos) |
| R5  | Estabilidade: candidatos de travessia fixos a partir de 01:00 de D+1; re-seleção idempotente                                                                                                                                                                   | Unitários                                                                                             |
| R6  | Recusa: além do cap, sem candidata, cap `0` desliga todo pool (inclusive foto exatamente à 00:00:00 de D+1)                                                                                                                                                    | Unitários; cap `0` reproduz o fail-closed atual                                                       |
| R7  | Distinção: colisão com fronteira oposta e foto única elegível → dia incompleto, sem code emitido                                                                                                                                                               | Unitários verificando warnings vazios                                                                 |
| R8  | Determinismo: menor gap → mais recente → maior pk                                                                                                                                                                                                              | Unitários de desempate                                                                                |

## Expected blast radius

`apps/statistics_reports/selection.py` e seus testes unitários. **Revisão do
aditamento (01/12, Opção 3B da consultoria aprovada pelo operador)**: a Opção
A (encadeamento noturno em `events.py`) foi revertida — `apps/statistics_reports/events.py`
retorna ao estado do HEAD e volta a ficar FORA do blast radius; a partição é
garantida por construção (sem interiores noturnos). Nenhuma outra camada
(setting, persistência e materialização ficam para S2; export para S3).

## Nota de implementação (atualizada para a Opção 3B)

Na reavaliação de D para ancorar D+1, avaliar a seleção completa de
fechamento de D (pools mesmo-dia estendido e travessia) — o fechamento
substituído de QUALQUER pool força a âncora de D+1, não apenas o consumido
por travessia. Curto-circuito apenas quando D já possui fechamento real
(âncora natural), sem recursão para dias anteriores além do necessário.

## Condições de bloqueio

- Descoberta de dependência não prevista entre seleção e derivação de
  movimentações (âncora) que exija mudar semântica além da fronteira →
  parar e escalar.
