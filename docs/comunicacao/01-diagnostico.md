# 01 — Diagnóstico

## Ponto de partida

| Projeto | O que já existia | Consequência |
|---|---|---|
| Big Remote Play (Python, GTK 4) | Sunshine e Moonlight fazem o jogo; o som passa por `utils/audio.py`; a Janela do Jogo já captura por portal e X11 | o canal entre jogadores precisa ser separado do jogo e não pode tocar no som que o Sunshine grava |
| Big Remote Play Controller (Java, fork do Moonlight) | tela de jogo (`Game`), **Control center**, minSdk 21, sem AndroidX no aplicativo | a chamada não pode viver dentro de `Game`, que termina com o jogo |
| BigLace (Rust, licença MIT) | conversa com confirmação, toque em todos os aparelhos, código de pareamento, captura e codificação próprias | referência de comportamento; o código não foi copiado |

O interruptor **Voice calls** de Compartilhar trata de programas de chamada externos
(Discord e outros) dentro do som do jogo. Ele não foi reaproveitado, e a escolha
salva da pessoa não muda.

## O que veio do BigLace e o que mudou

| Ideia do BigLace | Aqui |
|---|---|
| Mensagem confirmada e fila para quem está fora | igual, com limite de 500 mensagens por aparelho |
| Chamada toca em todos os aparelhos; o primeiro a atender fica com ela | igual, 45 s |
| A identidade é a chave do aparelho; código conferido pelas duas pessoas | chave P-256 dentro de um certificado TLS e código de seis dígitos |
| Codificar uma vez para todos os espectadores e pedir quadro-chave só quando falta | igual, com VP8 no WebRTC |
| Transporte e mídia próprios em Rust | trocados por TLS do sistema e WebRTC |

## Por que WebRTC

Os dois sistemas já têm uma implementação mantida: `webrtcbin` do GStreamer no
Linux e a biblioteca `org.webrtc` no Android. Ela traz criptografia (DTLS-SRTP),
correção de perdas, controle de atraso e cancelamento de eco, sem criptografia
escrita aqui. O Python continua puro: o pacote não ganhou código compilado.

O custo é o tamanho do APK, que carrega a biblioteca para quatro arquiteturas; os
números estão em [07](07-testes-e-desempenho.md).
