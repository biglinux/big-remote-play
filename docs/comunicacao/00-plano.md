# 00 — Plano: conversas, chamadas e telas entre jogadores

**Jogadores** permite que duas ou mais pessoas conversem, liguem e mostrem a tela
uma para a outra, no Big Remote Play (Linux) e no Big Remote Play Controller
(Android), com ou sem um jogo aberto. Este conjunto de documentos descreve o que
existe no código; o que não foi demonstrado está marcado em
[07 — Testes e desempenho](07-testes-e-desempenho.md).

## O que o recurso faz

| | Linux ↔ Linux | Linux ↔ Android | Android ↔ Android |
|---|---|---|---|
| Conversa individual e em grupo | sim | sim | sim |
| Chamada de voz e câmera | sim | sim | sim |
| Mostrar janela, monitor ou celular | sim | sim | sim |

## O que o recurso não faz

- Não controla o outro aparelho: não há teclado, mouse, controle, arquivos, área de
  transferência nem pareamento por este canal.
- Não usa servidor, conta, STUN nem TURN. Só fala com endereços locais ou de rede
  privada.
- Não envia arquivos nem faz transmissão pública.
- Não envia o som do que é mostrado.

## Etapas

| Etapa | Documento | Resultado |
|---|---|---|
| Diagnóstico dos três projetos | [01](01-diagnostico.md) | o que foi aproveitado do BigLace e por quê |
| Protocolo e identidade | [02](02-arquitetura-e-protocolo.md) | contrato versão 1, com vetores comuns |
| Convite, pessoas e conversas | [03](03-jogadores-e-chat.md) | histórico, fila, grupos, bloqueio |
| Chamadas | [04](04-chamadas-e-salas.md) | voz, câmera, até quatro pessoas |
| Mostrar a tela | [05](05-compartilhamento.md) | janela, monitor, celular, troca de apresentador |
| Interface | [06](06-interface-e-acessibilidade.md) | desktop, celular e dentro do jogo |
| Testes e medidas | [07](07-testes-e-desempenho.md) | matriz com o estado de cada item |
| Entrega | [08](08-entrega.md) | dependências, pacotes e limites |

O lado Android está em `docs/big-remote-play-controller/12-players.md`, no
repositório do aplicativo. O contrato entre os dois vive só no documento 02.
