# 07 — Testes e desempenho

Estados usados aqui: **passou**, **falhou**, **bloqueado** (falta algo que o
laboratório não tem) e **não executado**. Compilar não conta como teste de uso.

## Laboratório

- Um computador com 16 CPUs e 46 GB de memória: duas sessões Linux independentes, com
  microfone e alto-falante virtuais próprios (PipeWire separado do sistema).
- Emuladores Android 16 (dois, com som ligado aos mesmos dispositivos virtuais),
  Android 8.0 e Android 5.0.
- Ambientes gráficos: KWin virtual, wlmaker e labwc com o portal
  `xdg-desktop-portal-wlr`, Window Maker em X11 e uma máquina virtual com o KDE Plasma.
- Um Sunshine só do laboratório, com um jogo 3D livre em 720p60 e placa AMD Radeon
  RX 9060 XT, transmitido ao APK de distribuição no emulador Android 16.
- Um Headscale e um controlador ZeroTier próprios, em redes isoladas do computador.
- Identidades fictícias. Os aparelhos falam pela rede local do computador, sem perdas:
  as medidas não representam Wi-Fi nem VPN.

## Como repetir

| O quê | Comando |
|---|---|
| Desktop, testes | `make test` |
| Desktop, verificações | `make lint typecheck translations-check metadata-check release-check` |
| Android, sem aparelho | `./gradlew :app:testNonRootDebugUnitTest :app:lintNonRootDebug :app:assembleNonRootDebug` |
| Android, com emulador | `./gradlew :app:connectedNonRootDebugAndroidTest` |
| Desktop e Android juntos | `python tests/players_android_lab.py --address ENDEREÇO --serial APARELHO` |

O último usa os programas reais, com TLS, WebRTC e som, e fica fora da suíte porque
precisa de um aparelho ou emulador. `make test` já liga vários desktops entre si, com
TLS real, e dois motores de mídia, com WebRTC real.

Os dois lados leem os mesmos vetores (`tests/fixtures/players-protocol.json`): uma
mensagem que um aceita e o outro recusa reprova um dos dois.

## Matriz

### Conversa entre os dois programas

| Caso | Estado | Evidência |
|---|---|---|
| Convite, código igual dos dois lados, aceite | passou | os três pares |
| Convite por QR Code, do Linux para a câmera do Android | passou | câmera emulada; lido em menos de 1,5 s |
| Convite usado, vencido, revogado ou para outro aparelho | passou | testes dos dois lados |
| Mensagens, respostas, confirmação e fila de quem está ausente | passou | sem perda nem repetição após reconectar |
| Grupo, saída e remoção; quem saiu não recebe mais | passou | testes dos dois lados |
| Remover um jogador e bloquear | passou | conexão recusada no TLS |
| Voz nos dois sentidos, com quem fala na tela | passou | tom gravado de um lado e reconhecido no outro |
| Microfone desligado fica fechado | passou | nenhum gravador ativo no Linux nem no Android |
| Microfone tomado por outro aplicativo | passou | Android 8: a chamada segue sem voz e avisa |
| Câmera Linux ↔ Android e Android ↔ Android | passou | câmeras de teste |
| Mostrar a tela do Linux ao Android e o contrário | passou | quadros contados na chegada |
| Trocar quem mostra, nos dois sentidos | passou | só uma origem aberta por vez |
| Android ↔ Android com troca de apresentador | passou | dois emuladores |
| Sala mista de 3 e de 4 pessoas (2 Linux + 2 Android) | passou | todos se ouvem |
| Queda de rede e volta | passou | mesma chamada, microfone como estava |
| Rede que perde pacotes: a imagem fica mais leve e depois volta | passou | Linux ↔ Linux; medidas abaixo |
| Dez entradas e saídas seguidas, Linux ↔ Linux e Linux ↔ Android | passou | nenhum processo, conexão ou captura sobrando |
| 200 ou mais mensagens guardadas durante uma ausência | passou | chegam todas, uma vez e em ordem |
| 30 minutos com voz e tela, 2 Linux + 1 Android | passou | 30 de 30 amostras ligadas; medidas abaixo |
| Conversa e chamada sem jogo aberto | passou | todos os casos acima |

### Captura no Linux

| Caso | Estado | Evidência |
|---|---|---|
| Janela em X11 com Window Maker | passou | só a janela escolhida, mesmo coberta |
| Janela X11 (Xwayland) no wlmaker | passou | idem; fechar a janela encerra só a imagem |
| Monitor pelo portal no wlmaker | passou | 1280×720, imagem contínua |
| Janela Wayland pelo portal no wlmaker | bloqueado | o portal desse ambiente só oferece monitor |
| Portal do KDE Plasma: monitor, janela, região e tela virtual | passou | máquina virtual com Plasma |

### Durante o jogo

| Caso | Estado | Evidência |
|---|---|---|
| Android: chamada, conversa e texto sobre a transmissão, sem nada chegar ao computador | passou | transmissão simulada dentro do aplicativo |
| Encerrar a chamada mantém a transmissão e o contrário | passou | idem |
| Transmissão real de um jogo com voz de três pessoas | passou | medidas abaixo |
| Atender, silenciar e abrir a conversa sobre o jogo transmitido | passou | o jogo seguiu a 60 quadros por segundo |
| Mostrar o jogo aos outros enquanto ele é transmitido | passou | medidas abaixo |
| Mostrar a tela do Android durante a transmissão | passou | 960×432 a 10 quadros; no emulador a transmissão caiu para 48 quadros |
| Microfone do Android durante a transmissão real | bloqueado | o som do emulador falha com a transmissão, mesmo sem chamada |
| Uso de GPU | passou | medidas abaixo |

### Aplicativos

| Caso | Estado | Evidência |
|---|---|---|
| Suíte do desktop | passou | 3.523 testes, em sessão gráfica isolada |
| Testes locais e lint do Android | passou | 52 testes, lint sem erros |
| Testes no Android 16 | passou | 13 de 13, repetidos |
| APK de distribuição, com o código reduzido pelo R8 | passou | conversa, chamadas e transmissão |
| Testes no Android 8.0 | passou | 8 de 8; sala de três e transmissão simulada pedem Android 10 |
| Android 5.0 | passou | abre; Jogadores explica que pede Android 8 |
| Falta de complementos do GStreamer | passou | o programa abre e as conversas funcionam |
| Teclado, nomes e papéis no desktop | passou | auditoria AT-SPI sem erros |
| Temas, 150% de texto, hebraico e japonês no desktop | passou | conferido em imagem |
| TalkBack em todas as páginas; Orca do convite à chamada | passou | fala registrada; falta o uso por quem depende deles |
| Ligação telefônica antes e durante a chamada | passou | rede simulada do emulador: o microfone fecha e volta |
| Música iniciada durante a chamada | passou | toca mais baixo; a chamada segue |
| Tela apagada e economia de energia do Android | passou | emulador: a chamada segue e o convite chega |
| Celular físico (POCO X6 Pro), compilação um pouco anterior à versão de teste | passou | pareamento com o computador, mensagens, uma chamada e a tela do computador |
| APK final 12.2-brpc4 instalado sobre o 12.2-brpc3 | passou | emuladores com Android 8 e 16: pareamento e configurações mantidos; convite, mensagens e chamadas com o computador |
| Troca do endereço da VPN com Jogadores ligado | passou | rede isolada: o convite seguinte leva o endereço novo |
| Fone Bluetooth | não executado | |
| Chamada por Headscale, direta e por retransmissor | passou | servidor próprio |
| Chamada por ZeroTier | passou | controlador próprio |
| Chamada pelo serviço da Tailscale | não executado | exige uma conta; o cliente é o mesmo do Headscale |
| Flatpak | passou | construído; convite e chamada com o programa nativo |
| Nix | passou | construído; a página abre |

## Medidas

CPU em porcentagem de **um** núcleo. Memória é PSS, a parte que cabe ao processo.

| Situação | Processo | CPU | Memória | Rede e atraso |
|---|---|---|---|---|
| Conversa parada | Linux | 0 a 0,05%, até 0,4 despertar por segundo | 27 MB | — |
| | Android | 0,2% | 76 MB | — |
| Voz, 2 pessoas | Linux | 8 a 9% | 41 MB | 25 a 32 kbit/s por sentido; variação de 2 ms |
| Voz, 3 pessoas | Linux | 11,3% | — | variação de 5,8 ms |
| | Android | 8,6% | 100 MB | — |
| Voz e tela 1080p | quem mostra | 49% | 185 MB | — |
| | quem assiste | 11,5% | 66 MB | 177 kbit/s |

A tela usada é um padrão de teste gerado, com codificação por processador: um jogo ou
vídeo em movimento gasta mais rede, até os limites de
[05](05-compartilhamento.md#qualidade).

### Jogo transmitido, com e sem chamada

Computador com 16 processadores lógicos. A coluna **Jogo** é a média de quadros por
segundo desenhados no computador; **Android**, os recebidos e os mostrados.

| Situação | Jogo (pior 5%) | Android | Perda | Programa: CPU e memória |
|---|---|---|---|---|
| Só o jogo | 60,7 (60,0) | 60,2 e 60,0 | 0% | 0%, — |
| Voz de três pessoas | 60,8 | 60,0 e 59,6 | 0% | 15%, 52 MB |
| Voz e o jogo mostrado a uma pessoa, 720p a 15 quadros | 60,7 (60,1) | 59,7 e 58,9 | 0,8% | 82%, 188 MB |
| De novo só voz | 60,8 | 60,1 e 60,0 | 0% | — |
| Depois da chamada | 60,5 | 60,1 e 60,2 | 0% | 0%, 81 MB |

O jogo usou 24% de um núcleo; o Sunshine, 10% e 4,7% do codificador da placa. A chamada
não usa a placa. No Android, com o decodificador por programa do emulador, a
decodificação passou de 10 para 21 ms enquanto o jogo era mostrado. Não foi medida a
latência do toque à imagem.

### Trinta minutos: voz de três pessoas e a tela de uma

| | Quem mostra (Linux) | Quem assiste (Linux) | Android |
|---|---|---|---|
| CPU, mediana (menor a maior) | 58% (51 a 95) | 16% (15 a 31) | 20% (18 a 35) |
| Memória, começo e fim | 144 e 154 MB | 64 e 65 MB | 71 e 72 MB |
| Pacotes perdidos | 0 de 180.129 | 0 de 226.683 | — |
| Depois de sair: CPU | 0% | 0% | 0,1% |
| Depois de sair: memória | 97 MB | 42 MB | 51 MB |

A memória de quem mostra cresceu nos primeiros 18 minutos e parou. Atraso de ida e volta
de 1 ms e variação de 6 ms, na rede interna do computador, que tinha outros programas em
uso.

### Tela numa rede que perde pacotes

Dois programas de chamada numa rede isolada, com a perda feita pelo sistema durante 20 s.
A imagem, um padrão de teste, começa em 1280×720 a 15 quadros por segundo.

| Perda | O que acontece |
|---|---|
| 2% | nada muda: 15 quadros |
| 5% | segue no mesmo degrau, com 13 quadros |
| 10% | desce o primeiro degrau em 4 a 14 s; 5 a 10 quadros |
| 20% | desce o primeiro degrau em 4 a 6 s e o último em 10 a 12 s; 4 quadros |

Quando a perda acaba, o primeiro degrau volta em 18 s e os outros a cada 12 s. O som chegou
o tempo todo, mas não foi medido se a fala segue compreensível.

### Antes e depois

Com **Jogadores** desligado nada escuta na rede, e os complementos de som e imagem só são
carregados na primeira chamada. O APK
de teste passou de 17,9 MB para 43,9 MB, quase tudo do WebRTC para quatro
arquiteturas; o de distribuição fica com 34,4 MB.

## O que falta num aparelho real

1. Transmitir um jogo pelo Sunshine a um celular, falando pelo microfone dele, e comparar
   os quadros por segundo e perdidos sozinho, com voz e com voz e tela.
2. Repetir a chamada em Wi-Fi.
3. Fone Bluetooth: ligar e desligar durante a chamada.
4. Ligação telefônica real no meio da chamada e uma chamada com a tela apagada.
5. Uma volta com TalkBack e outra com Orca por quem usa esses leitores.
