# 08 — Entrega

## Dependências novas

| Programa | Dependência | Para quê | Sem ela |
|---|---|---|---|
| Linux | OpenSSL (comando) | identidade do computador | **Jogadores** avisa e não liga; o resto funciona |
| Linux | GStreamer, plugins base, good e bad, `libnice` | som e imagem | conversas funcionam; chamadas dizem o que instalar |
| Linux | plugin `gtk4` do GStreamer | ver imagens na página | idem |
| Linux | plugin PipeWire do GStreamer | mostrar a tela no Wayland | idem |
| Android | `io.github.webrtc-sdk:android` | som e imagem | — |
| Android | `com.google.zxing:core` | QR Code | — |

O programa Linux continua só em Python: nenhum código compilado entrou no pacote. O
pacote do Arch/BigLinux declara as dependências em `pkgbuild/PKGBUILD`; o Nix, em
`default.nix`. O Flatpak depende do que o ambiente do GNOME traz, o que ainda precisa ser
conferido: nem ele nem o Nix foram construídos com estas mudanças.

## Pacote Linux

```sh
cd pkgbuild
makepkg -f
```

Confira com `pacman -Qlp` se `usr/lib/big-remote-play/big_remote_play/players/` está
presente e instale com `sudo pacman -U`. A publicação segue
[o teste de versão](../release-testing.md).

## APK de teste

```sh
./gradlew :app:assembleNonRootDebug
adb install -r app/build/outputs/apk/nonRoot/debug/app-nonRoot-debug.apk
```

O identificador termina em `.debug`: ele se instala **ao lado** do aplicativo assinado e
não toca nos dados dele. É assinado com a chave de testes do próprio computador.

## APK de distribuição

A chave fica fora do repositório e a senha nunca vai na linha de comando:

```sh
./gradlew clean :app:lintNonRootDebug :app:testNonRootDebugUnitTest :app:assembleNonRootRelease
apksigner sign --ks CHAVE.jks --ks-pass file:ARQUIVO_DA_SENHA \
  --out big-remote-play-controller-VERSÃO.apk \
  app/build/outputs/apk/nonRoot/release/app-nonRoot-release-unsigned.apk
apksigner verify --print-certs big-remote-play-controller-VERSÃO.apk
```

O arquivo da senha deve ser legível só pelo dono (`chmod 600`). Antes de publicar,
aumente `versionName` em `app/build.gradle` e compare o certificado com o da versão
anterior: se for outro, o Android recusa a atualização.

## Atualizar e voltar atrás

- Quem não liga **Jogadores** não vê mudança: nada escuta na rede.
- O histórico e a identidade ficam em arquivos próprios; as configurações do Sunshine,
  do Moonlight e das VPNs não são alteradas.
- Voltar à versão anterior mantém esses arquivos sem uso.
- Os dois aparelhos precisam falar uma versão comum do contrato. Quando não há, cada um
  mostra que o outro precisa ser atualizado.

## Limites conhecidos

- Quatro pessoas por chamada e dezesseis por grupo.
- Só rede local ou privada; sem servidor, quem está fora dela precisa de uma VPN.
- Android 8 ou mais novo; com o aplicativo fechado, chamadas podem não chegar.
- O som do que é mostrado não é enviado.
- Quem mantém um grupo repassa as mensagens dele e pode lê-las; veja
  [02](02-arquitetura-e-protocolo.md).
- Traduções além do português do Brasil não foram revisadas por falantes nativos.

O que ainda não foi testado está em [07](07-testes-e-desempenho.md).
