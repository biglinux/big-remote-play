# 02 — Solução

## Fluxo novo

```mermaid
stateDiagram-v2
    running --> reacquiring: a janela fechou
    reacquiring --> running: nova janela do mesmo jogo (≤ 15 s)
    reacquiring --> waiting: nenhuma janela, jogo reconhecível e app aberto
    reacquiring --> ended: duas janelas / jogo sem identidade / app fechado
    waiting --> running: janela com a mesma identidade
    waiting --> ended: app fechado / tela privada caiu
```

1. **Auxiliar (`host/window_capture.py`)** — nova fase `waiting`. A tela
   privada continua vazia e o Sunshine continua no ar. A cada 2 s
   (`WAIT_INTERVAL_MS`) ele procura uma janela com a **mesma identidade**; a
   família de processos antiga é descartada (PIDs reaproveitáveis). Duas
   candidatas: continua esperando. Achou uma: mesmo caminho da troca de janela
   (restauração do portal no KDE). Só espera enquanto o processo do app que o
   iniciou for o pai (`_parent`); senão encerra como antes. O estado
   `running` agora informa `game_pid`, o processo da janela mostrada.
2. **Receita de reabertura (`host/game_relaunch.py`, novo)** — calculada no
   início do compartilhamento, com o jogo ainda aberto, e mantida só em
   memória: Steam (`steam://rungameid/<AppID>` com o Steam detectado, nativo
   ou Flatpak), Heroic (`appName` vindo de `HEROIC_APP_NAME`) e Lutris (o único
   jogo da biblioteca com aquele nome) pelos próprios links; aplicativo com
   entrada `.desktop`; programa nativo com o mesmo arquivo, argumentos e
   pasta. Programa Windows sem lançador não é reaberto (faltam as
   configurações do Wine): a tela pede para a pessoa abrir.
3. **Tela Compartilhar (`ui/host_view.py`)** — em `waiting`: **Precisa de
   atenção → O jogo foi fechado**, com **Abrir o jogo de novo**; o status diz
   *Aguardando o jogo abrir de novo…*. Quando um aparelho começa a jogar (uma
   sessão nova no log do Sunshine, mesmo que saia e volte entre duas leituras),
   o jogo é reaberto, no máximo uma vez a cada 45 s (`_GAME_REOPEN_SECONDS`);
   falhou, pode tentar de novo na hora. Voltou: aviso *{game} está sendo
   compartilhado de novo* e o aviso some.
4. **Som (`utils/audio.py`)** — `AudioRoutingSession.follow_game(pid)` aponta
   “só o som do jogo” para o processo novo, e `AudioWatcher.request()` pede uma
   verificação imediata.

## Textos novos (8, nos 33 idiomas)

The game was closed · Open the game again · Start the shared game on this
computer now · Waiting for the game to open again… · as duas explicações da
linha · Could not open {game}… · {game} is shared again. “Launching {game}…”
foi reaproveitado.

As traduções foram escritas seguindo o tratamento (formal/informal) e os
termos de cada catálogo; ainda precisam de revisão nativa.
