# 01 — Diagnóstico (2026-11-29)

## Relato

Compartilhar → Origem **Janela do Jogo**. O jogo é fechado pelo Moonlight (menu
do jogo, Alt+F4 ou “Sair” no aparelho). A partir daí não dá mais para conectar:
o computador mostra **A janela do jogo foi fechada** — *O compartilhamento
parou para que nada mais deste computador apareça. Abra o jogo de novo para
compartilhá-lo.*

## O que o código fazia

| Fato | Onde |
|---|---|
| A janela do jogo some → o auxiliar de captura apaga a imagem na hora e procura uma janela nova do mesmo jogo por 15 s (`REACQUIRE_SECONDS`) | `host/window_capture.py`, `_source_lost` / `_reacquire_tick` |
| Nada aparece em 15 s → `end("window-closed")`; o estado vira `ended` | `_reacquire_tick` |
| O app vê o auxiliar parado → `stop_hosting()` (Sunshine sai) e mostra o diálogo do relato | `ui/host_view.py`, `_check_capture` / `_capture_stop_text` |
| O modo Janela do Jogo não guardava **como** abrir o jogo: só a identidade (`steam:<AppID>`, `app:<id>`, `exe:<nome>`) para pré-selecionar | `host/game_windows.py`, `GameWindow.identity` |

**Causa:** fechar o jogo encerrava o servidor. Sem Sunshine, o Moonlight não
tem a que se conectar, e ninguém reabre o jogo.

## Restrições que a correção precisa manter

- Privacidade: a tela privada nunca pode mostrar outra coisa (nem área de
  trabalho, nem outra janela), nem por um quadro.
- Uma janela só é mostrada se for, sem dúvida, do mesmo jogo; duas candidatas
  nunca são “adivinhadas”.
- Números de processo do jogo fechado podem ser reaproveitados por outro
  programa: não valem mais como prova.
- Com o Big Remote Play fechado, ninguém reabre o jogo: aí o Sunshine não pode
  ficar no ar com tela preta (comportamento antigo do `HOLD_SECONDS`).
- Comandos com argv explícito, nunca linha de shell; nada de caminhos privados
  no log.
- “Enviar só o som do jogo”: o filtro reconhece o jogo pelo processo; o jogo
  reaberto é **outro** processo e voltaria mudo.
