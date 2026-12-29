# 03 — Jogadores e conversas

## Pessoas

- **Convidar alguém** mostra o código QR e o texto do convite; **Usar um convite**
  recebe o texto ou, no celular, lê o QR. O link `brpplayers://` abre o aplicativo
  Android com o convite preenchido; a pessoa ainda precisa continuar.
- **Bloquear** interrompe mensagens e chamadas e mantém a pessoa na lista.
- **Remover** apaga a confiança e as mensagens com a pessoa neste aparelho. Só um
  novo convite devolve o acesso.
- **Outro aparelho de alguém daqui** faz os aparelhos da mesma pessoa tocarem juntos.

## Mensagens

| Estado | O que garante |
|---|---|
| Aguardando envio | está na fila deste aparelho |
| Enviada | saiu deste aparelho; ainda sem confirmação, ou nem todos do grupo a receberam |
| Entregue | o aparelho da pessoa guardou; não quer dizer que ela leu |
| Não enviada | a pessoa foi removida ou bloqueada, ou a fila encheu; dá para enviar de novo |

Num grupo, *Entregue* quer dizer que o aparelho que mantém o grupo guardou a mensagem;
só para quem mantém o grupo quer dizer que todos a receberam.

- Até 4.000 caracteres, com emoji e resposta a uma mensagem. O texto é sempre
  exibido como texto: marcação e links não são interpretados.
- Repetir um envio não duplica a mensagem: vale o par autor e identificador.
- A ordem é a de chegada neste aparelho. Um relógio adiantado mais de dois minutos
  não coloca a hora no futuro.
- A fila guarda 500 mensagens por aparelho e só entrega a quem ainda está autorizado.
  Num grupo, quem ficou fora por tempo demais perde só as mensagens novas; os outros
  continuam recebendo. Quando a fila de todos os destinatários está cheia, a mensagem
  aparece como *Não enviada* e um aviso diz por quê, também a cada **Tentar de novo**.
- O texto só sai do campo depois de guardado neste computador.

## Grupos

Até 16 pessoas. Quem cria convida; cada um aceita entrar. O convite espera quem está
ausente, também depois de reiniciar, e quem saiu pode ser convidado de novo. Quem recusa
enquanto o dono do grupo está ausente não é chamado outra vez por aquele convite: a recusa
fica guardada até o aparelho dele confirmar que a recebeu. Um convite feito depois dessa
confirmação aparece.
Bloquear alguém encerra o que depende dessa pessoa: ela sai dos grupos deste aparelho,
com convite pendente ou não, e nada é escrito nos grupos que ela mantém.
Numa conversa de grupo os membros não ficam conhecidos entre si para conversas
individuais: para isso, um convite próprio.

## Onde ficam as mensagens

Num banco SQLite só do dono: `~/.config/big-remote-play/players/` no Linux e o
armazenamento privado do aplicativo no Android, fora do backup do sistema. O
**Backup** do Big Remote Play também não inclui essa pasta. O arquivo não é cifrado:
quem entra na conta do computador consegue lê-lo.

**Guardar mensagens** oferece *Até eu apagar* (padrão), 90 dias e 30 dias. **Limpar
mensagens…** apaga uma conversa neste aparelho. Uma queda de energia pode perder as
últimas mensagens recebidas, mas não corrompe o histórico.

## Avisos

**Não perturbe durante o jogo** vem ligado: enquanto este computador compartilha ou
joga, as mensagens chegam em silêncio e a contagem de não lidas continua. O texto da
mensagem só aparece no aviso com **Mostrar o texto das mensagens**, desligado por
padrão. Os registros do programa não levam texto, nome, endereço nem segredo.
