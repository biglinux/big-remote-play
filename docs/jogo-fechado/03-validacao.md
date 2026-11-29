# 03 — Validação

## Automática (2026-11-29)

| Verificação | Resultado |
|---|---|
| `tests/test_game_window_reopen.py` (novo, 34 casos): fase de espera, PID reaproveitado, duas janelas, app fechado, receitas Steam/Heroic/Lutris/`.desktop`/nativo, argv explícito, falhas, tela e som | passou |
| `tests/test_window_capture.py`, `test_game_window_focus.py`, `test_game_windows.py`, `test_audio.py` | passou |
| Suíte completa (Xvfb + D-Bus) | 1933 testes passaram |
| `make lint`, `make typecheck` (pyright) | sem erros |
| `make check-i18n` (33 catálogos, placeholders, MO compilados) | sem erros |
| `make metadata-check` | sem erros |
| `make release-check` (árvore limpa) | sem erros |

## Teste real (2026-11-29, Big WindowMaker/X11, Streets of Rage 4 pela Steam, Moonlight)

| Tentativa | Resultado |
|---|---|
| Pacote 26.11.29-1423 | **Falhou.** O jogo fechou às 11:28:08 e o compartilhamento continuou (sem o diálogo antigo), mas o Moonlight reconectou às 11:28:21, ainda dentro dos 15 s de busca; a espera só começou às 11:28:23 e só reabria o jogo para conexões **novas**. O aparelho ficou conectado vendo preto. |
| Correção | Ao entrar na espera com um aparelho já conectado, o jogo abre na hora (teste `test_a_device_that_reconnected_before_the_game_was_given_up_opens_it`). |
| Pacote 26.11.29-1429 | **Funcionou**, confirmado pelo mantenedor: fechar pelo Moonlight, reconectar, o jogo abre pela Steam e volta a aparecer no aparelho. |

## Ainda precisa de hardware real

Os testes trocam KWin, portal, `/proc`, lançadores e Sunshine por simulações.
Falta conferir num computador de verdade (KDE Plasma Wayland e X11/wlmaker):

1. Jogo Steam/Proton compartilhado → sair do jogo pelo Moonlight → o aparelho
   vê tela preta, nunca a área de trabalho; Compartilhar mostra **O jogo foi
   fechado**.
2. Desconectar e conectar de novo no Moonlight → o jogo abre sozinho e aparece
   (também com uma janela de lançador antes do jogo).
3. O mesmo com um jogo nativo, um de Lutris, um de Heroic e um aplicativo com
   `.desktop`; um `.exe` sem lançador pede para abrir à mão.
4. KDE: a restauração do portal precisa ser silenciosa; se o KDE pedir
   confirmação, ninguém no aparelho remoto consegue responder (60 s, depois o
   compartilhamento termina como antes).
5. Com “Enviar só o som do jogo”, o som do jogo reaberto chega ao aparelho.
6. Fechar o Big Remote Play com o jogo fechado → o Sunshine para (sem tela
   preta órfã).
