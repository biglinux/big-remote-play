# 04 — Chamadas e salas

## Do toque ao fim

1. **Ligar** ou **Ligar com câmera**. O outro lado toca por 45 s em todos os
   aparelhos da pessoa.
2. **Atender**, **Só ouvir** ou **Recusar**. O primeiro aparelho a atender fica com a
   chamada; os outros param de tocar.
3. Quem já está em chamada aparece como ocupado. Se duas pessoas ligam uma para a
   outra ao mesmo tempo, fica uma só chamada.
4. Uma queda mostra **Conexão perdida. Tentando de novo…** por até 30 s. O estado do
   microfone é mantido na volta: quem estava silenciado continua silenciado. Se o som
   nunca chegou a ligar em 20 s, a pessoa aparece com **Sem conexão direta**, e o
   programa continua tentando.
5. **Sair da chamada** não toca no jogo nem na conversa.

Até **quatro** pessoas por chamada: cada uma recebe som e imagem direto das outras,
e quatro foi o maior tamanho testado, com dois Linux e dois Android.
**Chamar mais alguém** traz outra pessoa; quem coordena pode remover alguém da
chamada (com três ou mais pessoas). Quem sai ou é removido perde as conexões de som
e imagem na hora.

## Voz

- Opus mono a 32 kbit/s, com correção de perdas e silêncio que quase não gasta rede.
- **Volume das vozes**, **Microfone** e **As vozes saem em** valem só para a chamada.
  O som do jogo não muda.
- Cancelamento de eco e redução de ruído uma única vez: no Linux pelo WebRTC do
  GStreamer; no Android pelo do aparelho ou, sem ele, pelo da biblioteca.
- **Apertar para falar**: o microfone só fica aberto enquanto o botão (ou a barra de
  espaço nele) está pressionado. Perder o foco fecha o microfone. Não há atalho
  global.
- Sem microfone, ou com a permissão negada, a pessoa continua ouvindo.

### A chamada e o som do jogo

As vozes desta chamada nunca entram no som que o Sunshine envia, qualquer que seja a
posição de **Voice calls**: quem está na chamada já as ouve. A regra está em
`utils/audio.py`, que continua dono do som do sistema. Se **Microfone** de
Compartilhar está ligado, o amigo ouviria a pessoa duas vezes; a página avisa e
sugere desligá-lo, sem mudar a escolha.

## Câmera

Desligada até a pessoa ligar, com prévia própria; dá para trocar de câmera. Desligar
fecha o dispositivo de verdade.

| | Linux | Android |
|---|---|---|
| Melhor | 640×480, 20 qps, 600 kbit/s | 640×480, 20 qps, 600 kbit/s |
| Pior | 320×240, 10 qps, 160 kbit/s | 480, 15 qps, 350 kbit/s durante o jogo |

## Android: segundo plano e outras ligações

- A chamada vive num serviço em primeiro plano, separado da tela do jogo, com aviso
  permanente para desligar.
- Ligação telefônica ou outro aplicativo que tome o som fecha o microfone até
  terminar.
- Com o aplicativo fechado, chamadas só chegam se **Continuar acessível atrás de
  outros aplicativos** estiver ligado. O Android ainda pode atrasá-las com o celular
  em repouso. Não há servidor de notificações.
