# 07 — Testes e desempenho

Estados usados aqui: **passou**, **falhou**, **bloqueado** (falta algo que o
laboratório não tem) e **não executado**. Compilar não conta como teste de uso.

## Laboratório

- Um computador com 16 CPUs e 46 GB de memória: duas sessões Linux independentes, com
  microfone e alto-falante virtuais próprios (PipeWire separado do sistema).
- Emuladores Android 16 (dois, com som ligado aos mesmos dispositivos virtuais),
  Android 8.0 e Android 5.0.
- Ambientes gráficos: KWin virtual, wlmaker com o portal
  `xdg-desktop-portal-wlr` e Window Maker em X11.
- Identidades fictícias. Os aparelhos falam pela rede local do computador, sem perdas:
  as medidas não representam Wi-Fi nem VPN.

## Como repetir

| O quê | Comando |
|---|---|
| Desktop, testes | `make test` |
| Desktop, verificações | `make lint typecheck translations-check metadata-check release-check` |
| Android, sem aparelho | `./gradlew :app:testNonRootDebugUnitTest :app:lintNonRootDebug :app:assembleNonRootDebug` |
| Android, com emulador | `./gradlew :app:connectedNonRootDebugAndroidTest` |
| Dois desktops | `python tests/players_lab.py` |
| Desktop e Android juntos | `python tests/players_android_lab.py --address ENDEREÇO --serial APARELHO` |

Os dois últimos usam os programas reais, com TLS, WebRTC e som, e ficam fora da suíte
porque precisam de dispositivos de som ou de um aparelho.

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
| Dez entradas e saídas seguidas, Linux ↔ Linux e Linux ↔ Android | passou | nenhum processo, conexão ou captura sobrando |
| 30 minutos com voz e tela, 2 Linux + 1 Android | passou | 30 de 30 amostras ligadas; medidas abaixo |
| Conversa e chamada sem jogo aberto | passou | todos os casos acima |

### Captura no Linux

| Caso | Estado | Evidência |
|---|---|---|
| Janela em X11 com Window Maker | passou | só a janela escolhida, mesmo coberta |
| Janela X11 (Xwayland) no wlmaker | passou | idem; fechar a janela encerra só a imagem |
| Monitor pelo portal no wlmaker | passou | 1280×720, imagem contínua |
| Janela Wayland pelo portal no wlmaker | bloqueado | o portal desse ambiente só oferece monitor |
| Portal do KDE Plasma | não executado | `xdg-desktop-portal-kde` não estava no laboratório |

### Durante o jogo

| Caso | Estado | Evidência |
|---|---|---|
| Android: chamada, conversa e texto sobre a transmissão, sem nada chegar ao computador | passou | transmissão simulada dentro do aplicativo |
| Encerrar a chamada mantém a transmissão e o contrário | passou | idem |
| Transmissão real de um jogo com chamada | não executado | exige parear com um Sunshine de verdade |
| FPS, latência p95 e quadros perdidos do jogo com e sem chamada | não executado | depende da linha acima |
| Uso de GPU | não executado | idem |

### Aplicativos

| Caso | Estado | Evidência |
|---|---|---|
| Suíte do desktop | passou | 3.463 testes, em sessão gráfica isolada |
| Testes locais e lint do Android | passou | sem erros |
| Testes no Android 16 | passou | 9 de 9, repetidos 80 vezes |
| Testes no Android 8.0 | passou | 8 de 8; sala de três e transmissão simulada pedem Android 10 |
| Android 5.0 | passou | abre; Jogadores explica que pede Android 8 |
| Falta de complementos do GStreamer | passou | o programa abre e as conversas funcionam |
| Teclado, nomes e papéis no desktop | passou | auditoria AT-SPI sem erros |
| Temas, 150% de texto, hebraico e japonês no desktop | passou | conferido em imagem |
| TalkBack e Orca em uso por uma pessoa | não executado | |
| Celular físico, fone Bluetooth, ligação telefônica | não executado | |
| Chamada por Tailscale, Headscale ou ZeroTier reais | não executado | só os endereços dessas redes foram testados |
| Flatpak e Nix | não executado | receitas atualizadas, não construídas |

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

### Trinta minutos: voz de três pessoas e a tela de uma

| | Quem mostra (Linux) | Quem assiste (Linux) | Android |
|---|---|---|---|
| CPU, mediana (menor a maior) | 60% (56 a 80) | 16,6% (15 a 24) | 22% (20 a 31) |
| Memória | 342 a 343 MB | 77 a 79 MB | 111 a 112 MB |
| Pacotes perdidos | 0 de 180.251 | 0 de 226.804 | — |
| Depois de sair: CPU | 0% | 0% | — |
| Depois de sair: memória | 187 MB | 55 MB | 91 MB |

A memória não cresceu durante a chamada. Atraso de ida e volta de 1,5 ms e variação de
6 ms, na rede interna do computador.

### Antes e depois

Com **Jogadores** desligado nada escuta na rede, e os complementos de som e imagem só são
carregados na primeira chamada. O APK
de teste passou de 17,9 MB para 49,5 MB, quase tudo do WebRTC para quatro
arquiteturas; o de distribuição também cresce por isso.

## O que falta num aparelho real

1. Transmitir um jogo pelo Sunshine e medir quadros por segundo, quadros perdidos e
   latência das estatísticas do aplicativo por cinco minutos: sozinho, com voz e com
   voz e tela.
2. Repetir a chamada em Wi-Fi e em cada rede privada usada.
3. Fone Bluetooth, ligação telefônica no meio da chamada e tela apagada.
4. Uma volta completa com TalkBack e outra com Orca.
5. No KDE Plasma, mostrar uma janela e um monitor pelo portal.
