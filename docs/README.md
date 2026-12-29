# Documentation

This directory is the maintained documentation set for Big Remote Play. Start with the document that matches the task instead of reading every file.

## Users

- [User guide](user-guide.md) — complete Share, Connect and internet-play walkthrough.
- [Troubleshooting](troubleshooting.md) — discovery, pairing, sound, credentials, icons, settings and recovery.
- [Host and network policy](host-network-policy.md) — ownership and precedence of host, client, audio, VPN and direct-access settings.
- [Router, NAT and firewall](router.md) — CGNAT, IPv6, UPnP and port forwarding, with the private-network alternative first.
- [Cloudflare](cloudflare.md) — what DNS, Tunnel and Access can and cannot do for internet play.
- [VPS and Headscale](vps-headscale.md) — running your own Headscale server.
- [Controlling the game PC from a phone](mobile-controls.md) — touch gestures, keyboard and leaving the game in Moonlight for Android, iPhone/iPad and computers.
- [Redesign](redesign/01-auditoria.md) — the move to AshyWall's visual language: audit, decisions per page, measurements and what was not validated (Portuguese).
- [Touch controls](touch/09-relatorio-final.md) — multi-touch from the phone to the Big WM Virtual Keyboard's on-screen controller: audit, design, tests and the Android test plan (Portuguese).
- [Jogo fechado na Janela do Jogo](jogo-fechado/01-diagnostico.md) — fechar o jogo pelo Moonlight não encerra mais o compartilhamento: a tela fica vazia e o jogo reabre quando um aparelho conecta. Diagnóstico, [solução](jogo-fechado/02-solucao.md) e [validação](jogo-fechado/03-validacao.md) (Portuguese).
- [PIN, telas e entradas no Moonlight](pin-telas-entradas/01-diagnostico.md) — a janela do PIN sem chaveiro, “Unknown Unknown”, Desktop Low / Steam / uma entrada por tela e a instalação do Headscale: diagnóstico, solução e validação (Portuguese). Celular no wlmaker e imagens: [04](pin-telas-entradas/04-celular-wlmaker.md). Headscale passo 6: [05](pin-telas-entradas/05-headscale-passo-6.md). Celular pelo Headscale: [06](pin-telas-entradas/06-celular-headscale.md). Sem VPN: [07](pin-telas-entradas/07-sem-vpn-upnp.md). Aprovar dispositivo sem terminal: [08](pin-telas-entradas/08-aprovar-dispositivo.md).
- [Players](comunicacao/00-plano.md) — conversas, chamadas e telas entre jogadores: diagnóstico, [protocolo](comunicacao/02-arquitetura-e-protocolo.md), [testes e medidas](comunicacao/07-testes-e-desempenho.md) e [entrega](comunicacao/08-entrega.md) (Portuguese). How to use it is in the [user guide](user-guide.md#talk-with-the-people-you-play-with).
- [Several screens](moonlight-multi-monitor.md) — the screen where Moonlight opens and the game PC's shared screen.
- [Moonlight entries](moonlight-entries.md) — Desktop Low, Steam Big Picture and one entry per screen, and the Sunshine build they need.
- [Game library](game-library-detection.md) — where installed games are found and how they are added to Moonlight.
- [Finding computers on a ZeroTier network](zerotier-discovery.md) — the search, its limits and what is remembered.
- [ZeroTier and Tailscale without repeated passwords](zerotier-permissions.md) — the narrow helper and its PolicyKit action.

## Contributors

- [Contributing](../CONTRIBUTING.md) — contribution workflow and pull-request expectations.
- [Development](development.md) — environment, commands, targeted tests and debugging.
- [Architecture](architecture.md) — component boundaries, data ownership and external integrations.
- [Private-network architecture](private-network-architecture.md) — providers, capabilities, state model and upstream contracts.
- [Private-network security](private-network-security.md) — credentials, privileges, legacy-file migration and validation.
- [Video quality](video-quality.md) — the Sunshine → Moonlight pipeline, HDR screens, scaling, codecs and measured results.
- [Game Window](game-window.md) — sharing one game window through a private screen: design, safety rules, following the game through fullscreen and new resolutions, limits and measurements.
- [Host input priority](host-input-priority.md) — this computer's own mouse and keyboard pause the other device's; device classification, the grab, permissions and limits.
- [Connection status](connection-status.md) — who is connected now, quality thresholds, the real route, the live latency chart and Share's connection history.
- [Audio architecture](audio-architecture.md) — what Sunshine records, the bridges Big Remote Play owns, Sunshine's recording level, recovery and Steam coexistence.
- [Translations](translations.md) — gettext workflow and regional catalog requirements.
- [Connect your devices](connect-your-devices.md) — one page per connection method (Devices | Advanced), the cards and their switches, device lists, removal capabilities and navigation without dialogs.
- [Headscale setup wizard](headscale-setup-wizard.md) — this computer or another server, public IP and CGNAT, DigitalPlat and Cloudflare, HTTPS, keys, progress and checks.
- [Installing what a task needs](dependency-installer.md) — detection, Pamac/PolicyKit installation and when the state is read again.
- [Pairing requests](pairing-requests.md) — what Sunshine can tell, the request dialog, Sunshine's password and the keyring, and the safety rules.
- [Mouse pointer compatibility](mouse-cursor-compatibility.md) — why the other device may not see the pointer, per capture method and symptom, and what the app checks.
- [Visual design](visual-design.md) — the Gamer appearance, its tokens and accessibility, and the icon rules.
- [Backup and restore](backup-restore.md) — storage inventory, archive format, validation, rollback and data ownership.
- [Service status cards](service-status-cards.md) — stable Share/Connect service cards and their state contract.

## Maintainers and coding agents

- [AGENTS.md](../AGENTS.md) — canonical repository instructions for coding agents and concise operational rules for maintainers.
- [Maintainer guide](maintainer-guide.md) — issue triage, documentation ownership, repository hygiene and release preparation.
- [Release acceptance](release-testing.md) — automated gates and mandatory target-machine checks.
- [Private-network testing](private-network-testing.md) — what is unit tested, simulated or verified on real services.
- [Audio testing](audio-testing.md) — measured Sunshine/PipeWire behavior, automated coverage and pending hardware tests.

## Documentation rules

- Keep user-facing explanations task-oriented and avoid assuming networking expertise.
- Put one source of truth in the most specific document; link to it instead of copying long sections.
- Update documentation and tests in the same change when behavior, labels, defaults or external contracts change.
- Use real interface labels and distinguish configured values from measured values.
- Do not commit session logs, audit reports, generated bundles or screenshots containing private information.
- Keep the repository root small. Durable guides belong here; temporary review evidence belongs outside the source tree.
