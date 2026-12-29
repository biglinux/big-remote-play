# 02 — Arquitetura e protocolo

Este é o único contrato entre os dois aplicativos: **versão 1**. Os dois rodam os
mesmos vetores de teste: `tests/fixtures/players-protocol.json` aqui e
`app/src/test/resources/players-protocol.json` no Android, arquivos idênticos. Uma
mudança do contrato altera este documento, `players/protocol.py`, `Protocol.java` e
os dois arquivos de vetores.

## Caminho dos dados

```text
  aparelho A                                               aparelho B
  Jogadores ── TLS mútuo, TCP 48210: convite, mensagens, ── Jogadores
      │          grupos, estado e sinais da chamada            │
      └───────── DTLS-SRTP, UDP direto: voz, câmera, tela ─────┘

  Sunshine  ── o jogo, sem relação com o canal acima ── Moonlight
```

Entrar numa conversa não concede nada no Sunshine: são chaves, portas e processos
diferentes. Nenhuma mensagem do protocolo carrega entrada, arquivo ou comando.

## Onde está o código

| Assunto | Linux (`src/big_remote_play/players/`) | Android (`com.limelight.brp.players`) |
|---|---|---|
| Contrato | `protocol.py` | `Protocol` |
| Chave do aparelho | `identity.py` | `Identity` |
| Conexões | `link.py` | `Link`, `Contact` |
| Pessoas, mensagens, fila | `store.py`, `chat.py` | `Store`, `Chat` |
| Quem está na chamada | `calls.py` | `CallHost`, `CallClient` |
| Som e imagem | `media.py`, `capture.py` | `RtcMedia`, `CallAudio` |
| Sessão que une tudo | `session.py` | `Players`, `PlayersHub` |

No Linux, uma linha de execução com `asyncio` é dona das conexões, do banco e da
chamada; a janela recebe o resultado na linha do GTK. O GStreamer só é carregado na
primeira chamada.

## Identidade e confiança

- Cada aparelho cria uma chave EC P-256 e um certificado autoassinado. O
  identificador é o SHA-256 do certificado. No Linux a chave fica no chaveiro (ou,
  sem chaveiro, num arquivo só do dono); no Android, no Android Keystore.
- No Linux, `device-id` guarda o identificador público. Se o chaveiro da sessão não
  tiver a chave dele, como em outra área de trabalho, Jogadores não liga nem cria
  outra chave por conta própria: os amigos seriam perdidos. A página explica e
  oferece **Recomeçar**, que encerra os grupos da chave antiga. Um chaveiro que
  continua trancado é outro caso: a página pede para destrancá-lo.
- Nome, endereço e estar na mesma rede ou VPN não provam nada: só vale o certificado
  aceito antes. Duas pessoas com o mesmo apelido são distinguidas pelo nome do
  aparelho e pelos **Dígitos de segurança**.
- TLS 1.2 ou mais novo, com certificado dos dois lados.

### Convite

`brpplayers://invite/<JSON em base64url>`: identificador, segredo, chave de quem
convida, nome, endereços e validade.

1. Vale uma vez, por 15 minutos, pode ser cancelado e existe só na memória. No
   máximo oito ao mesmo tempo.
2. Quem usa o convite só continua se o certificado do outro lado for o do convite.
3. As duas telas mostram os mesmos seis dígitos, e quem convidou aceita ou recusa.
4. Só então cada lado guarda o certificado do outro.

Conhecer um endereço não basta para chamar alguém: quem não foi aceito só consegue
apresentar um convite, com no máximo 16 conexões ainda não identificadas ao mesmo
tempo.

## Conexão

- Um quadro é o tamanho (4 bytes, big-endian) e um objeto JSON de até 128 KiB.
- Porta TCP 48210; ocupada, as nove seguintes; depois, qualquer uma. O endereço vai
  no convite e se atualiza em cada conexão.
- Só são discados e atendidos endereços locais, privados e 100.64.0.0/10 (Tailscale
  e Headscale). O programa não abre porta em roteador nem muda VPN.
- O ufw do BigLinux recusa conexões de entrada. Quando ele ou o firewalld barra a
  porta, a página avisa e oferece **Liberar no firewall**: só essa porta TCP, depois
  da confirmação e da senha. O UDP das chamadas não precisa de regra, porque os dois
  lados enviam primeiro e o firewall aceita a resposta.
- O menor identificador disca primeiro. Se os dois discarem juntos, fica uma conexão.
- Novas tentativas em 2, 5, 15, 45 e 120 s. Sinal de vida a cada 20 s; 50 s sem
  resposta encerram a conexão.
- Folga de 400 mensagens; depois disso a leitura desce a 40 por segundo, sem perder nem
  derrubar nada. O que esperou por um aparelho ausente vai em lotes de 50, em ordem.
- Anúncio na rede local (`_brp-players._tcp`), que a pessoa pode desligar: leva um
  pedaço do identificador, nunca o nome. Quando o anúncio não atravessa a rede, o
  convite leva os endereços.

### Motivos distintos na tela

| Situação | Texto |
|---|---|
| Sem caminho até o aparelho | Fora do alcance desta rede |
| O outro lado removeu você | Removeu você dos jogadores |
| Versões que não se entendem | Precisa atualizar o Big Remote Play |

### Versões e capacidades

`hello` traz a versão, a mais antiga aceita e as capacidades (`chat`, `voice`,
`camera`, `screen`). A conversa usa a maior versão comum; sem versão comum, a conexão
termina com o motivo `version`. Tipo de mensagem desconhecido é ignorado; mensagem
conhecida e malformada encerra a conexão. Quem não anuncia voz recebe mensagens, e a
chamada não toca lá.

## Mensagens do protocolo

| Grupo | Tipos |
|---|---|
| Conexão | `hello`, `bye`, `ping`, `pong` |
| Convite | `pair`, `pair.wait`, `pair.done`, `pair.no` |
| Conversa | `msg`, `msg.ok`, `msg.no` |
| Grupo | `group`, `group.invite`, `group.join`, `group.leave`, `group.gone` |
| Chamada | `call.start`, `call.ring`, `call.accept`, `call.decline`, `call.busy`, `call.leave`, `call.rejoin`, `call.self`, `call.stage`, `call.roster`, `call.signal`, `call.end` |

Os campos e limites de cada tipo são a tabela `MESSAGES` de `players/protocol.py`.

## Quem coordena

- **Conversa individual:** ninguém, é direta.
- **Grupo:** o aparelho que o criou guarda a lista e repassa as mensagens. Enquanto
  ele está fora, as mensagens do grupo esperam; se ele sai do grupo, o grupo termina.
- **Chamada:** o aparelho de quem ligou ou, num grupo, o que mantém o grupo. Ele só
  repassa a lista e os sinais; som e imagem vão direto entre as pessoas. Quem
  coordena pode sair da chamada, e os outros continuam enquanto o programa dele
  estiver aberto. Se ele some, quem ficou espera 30 s e a chamada termina.

Dois Android coordenam entre si do mesmo jeito, sem computador.

### Em quem se confia

Cada conexão é cifrada e autenticada entre os dois aparelhos que ela liga. Uma
conversa individual e a chamada que nasce dela passam só pelos dois. Num grupo, o
aparelho que o mantém **lê as mensagens que repassa** e informa quem está presente. Ele
também entrega os sinais que ligam o som e a imagem entre os outros, e um programa
adulterado ali poderia se colocar no meio. Vale o mesmo para quem coordena uma chamada
que recebeu mais gente. Entre num grupo só se confia em quem o criou.

## Mídia

- Três faixas fixas por conexão: voz (Opus, 111), câmera (VP8, 96) e tela (VP8, 98).
  Ligar ou desligar uma faixa é enviar ou não, sem renegociar.
- O lado de maior `rank` faz a oferta (Linux 20, Android 10; empate, o menor
  identificador). Conexão que falha é refeita com `gen` maior depois de 2 s.
- Só candidatos UDP do próprio aparelho, em endereço privado. Eles vêm em sinais
  `ice`; uma descrição com candidatos dentro é recusada.
- O remetente codifica uma vez para todos.
