# 05 — Mostrar a tela

## Regras

- Uma pessoa mostra por vez. Quem começa quando outra já mostra vê o aviso **A sua
  vai tomar o lugar** antes de confirmar.
- Ninguém liga a captura de outra pessoa: não existe mensagem para isso.
- Antes de começar há uma prévia (**Confira antes**), a lista **Quem pode assistir** e,
  para a tela inteira, o aviso de que mensagens e senhas aparecem.
- Enquanto mostra, a pessoa vê o que está sendo mostrado, quem assiste agora e
  **Parar de mostrar**; pode tirar alguém da lista sem parar para os outros.
- Só quem escolhe **Assistir** recebe a imagem. Ela é só para ver.
- Com todos marcados, quem entra na chamada depois também pode assistir, e o nome
  aparece em quem assiste agora. Com alguém desmarcado, quem entra depois fica de fora
  até ser marcado.
- O som do que é mostrado não é enviado.

**Parar de mostrar**, **Sair da chamada** e desconectar do jogo são ações separadas.

## O que pode ser mostrado

| Sistema | Origem | Como |
|---|---|---|
| Linux, Wayland | janela ou monitor, conforme o ambiente | portal ScreenCast e PipeWire; a escolha é feita na janela do próprio sistema |
| Linux, X11 | uma janela ou uma tela | escolha na página; a janela é lida isolada, mesmo coberta |
| Android 14 ou mais novo | um aplicativo ou a tela inteira | escolha do próprio Android |
| Android 8 a 13 | a tela inteira | pergunta do próprio Android |

Fechar a janela, remover o monitor ou revogar a permissão encerra a imagem; ela nunca
passa a mostrar outra coisa e não volta sozinha. No Android, cada vez pede uma nova
permissão.

O portal do wlmaker (`xdg-desktop-portal-wlr`) só oferece monitor. Nesse ambiente, uma
janela só pode ser mostrada sozinha se usar X11 (Xwayland), como a maioria dos jogos; a
página lista essas janelas e avisa quando não há nenhuma.

Sem portal ScreenCast no Wayland não há o que mostrar, e a página diz para
instalá-lo. O Flatpak leva a captura do X11 junto; a do Wayland usa o portal.

## Qualidade

A imagem dos jogadores cede antes do jogo.

| Degrau (Linux) | Tamanho | Quadros | Taxa máxima |
|---|---|---|---|
| 1 | 1920×1080 | 15 | 2.500 kbit/s |
| 2 | 1280×720 | 15 | 1.400 kbit/s |
| 3 | 1280×720 | 8 | 700 kbit/s |
| 4 | 960×540 | 5 | 350 kbit/s |

Quem assiste informa a cada segundo, mais ou menos, quantos pacotes se perderam. A conta
soma os últimos seis segundos, porque um relatório também pode se perder. Acima de 8% de
perda a imagem desce um degrau; cerca de 12 s com menos de 2% sobem um. Se falta
processador, quadros são descartados em vez de atrasar.

No Android a tela sai com o lado maior em 1.280 a 15 quadros e, durante um jogo, 960 a
10 quadros; o WebRTC reduz a imagem dentro desses limites. São limites configurados, não
qualidade medida.

A Janela do Jogo continua independente: a captura daqui nunca reutiliza nem encerra a
dela.
