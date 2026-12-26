# Router, NAT and firewall

Why playing over the internet sometimes fails, explained without networking jargon, and the safest fix for each case. In Big Remote Play the same information, with what your computer shows, is under **Connect your devices → Internet, router and firewall**.

## The recommended path: a private network

Install **Tailscale**, **ZeroTier** or **Headscale** on both computers and join the same network (see the [user guide](user-guide.md#connect-your-devices)). This normally works behind any home router, including CGNAT, and needs **no port forwarding**. Sunshine stays invisible to the rest of the internet.

Use the rest of this page only if you choose direct access without a VPN, or to understand an error.

## Words you may meet

| Term | In plain words |
|---|---|
| **NAT** | Your router shares one internet address among every device at home. Other people on the internet cannot start a connection to a device inside unless the router is told where to send it. |
| **Port forwarding** | A router rule: “traffic arriving on port X goes to this computer”. |
| **UPnP** | A way for a program to ask the router to create that rule automatically. Many routers allow it; some disable it; it can silently fail. |
| **CGNAT** | Your internet provider also shares one public address among many customers. Then even a correct port forward on your router cannot work: the traffic stops at the provider. |
| **IPv6** | The newer internet address system. Devices often get their own global address, so NAT is not needed, but the router's IPv6 firewall still blocks incoming connections by default. |
| **DHCP reservation** | A router setting that gives a computer the same local address every time. Port forwards point at an address, so it must not change. |

## Is it CGNAT?

Signs that you are behind CGNAT:

- the router's status page shows a **WAN address starting with 100.64 to 100.127** (the `100.64.0.0/10` range), or a private range such as `10.x`/`192.168.x`;
- the WAN address differs from the public address that “what is my IP” websites show;
- you are on mobile data or a hotspot.

Big Remote Play shows “Possible CGNAT” when this computer itself has a carrier-grade address. It sees your router's WAN address only while it opens the game ports there ([UPnP](#upnp-big-remote-play-opens-the-ports-and-checks-them)); otherwise “not detected” does not prove there is no CGNAT upstream.

**Fix:** use a private network (it works through CGNAT), or ask your provider for a public IPv4 address. Port forwarding will not help.

## IPv6

If both computers have global IPv6 addresses, a private network often finds a **direct** path even behind CGNAT. For direct access without a VPN you would need to allow the Sunshine ports in the router's IPv6 firewall for this one computer. Big Remote Play never changes the router's IPv6 firewall; the only router setting it touches is the optional [UPnP](#upnp-big-remote-play-opens-the-ports-and-checks-them) forwarding of the game ports.

## Direct access without a VPN (advanced)

This exposes Sunshine's streaming ports to the whole internet. Keep Sunshine updated, approve only trusted devices and prefer a private network for routine use.

1. **Give the game computer a fixed local address** with a DHCP reservation in the router.
2. **Forward only the streaming ports** to that address. With Sunshine's default base port 47989:

   | Protocol | Ports | Use |
   |---|---|---|
   | TCP | 47984, 47989, 48010 | pairing (HTTPS), HTTP, RTSP |
   | UDP | 47998, 47999, 48000 | video, control, audio |

   If you changed Sunshine's port, every number moves with it (TCP base−5, base, base+21; UDP base+9 to base+11).
3. **Never forward 47990** (base+1). It is Sunshine's administration panel.
4. **Allow the same ports in the computer's firewall.** In **Share → Preferences → Network and access**, Big Remote Play can add the rules after showing you the exact list; the rules are permanent with firewalld or ufw, and last until the next restart on a computer with neither (Share says so). The administration port stays closed.
5. **Test from a different network**, for example a phone on mobile data. A local test does not prove outside access.
6. **Remove the forwards** when you no longer need them.

### UPnP: Big Remote Play opens the ports and checks them

**Share → Preferences → Network and access** → **Open the game ports on the router (without a VPN)**. It is off by default, and a Game Window share does not use it. While sharing, Big Remote Play (`host/router_ports.py`, with `upnpc` from miniupnpc):

1. finds the router: SSDP first, then the description addresses common routers publish, on the default gateway only. Measured on 2026-11-17 with a ZTE F6645P: the router supported UPnP, yet `upnpc` and Sunshine's own UPnP found "no IGD" because this computer's firewall (ufw) dropped the router's SSDP answers; the description address (`http://192.168.0.1:52869/gatedesc.xml`) worked without changing the firewall;
2. asks for the six game ports only (never 47990, the administration panel), each pointing at this computer, with the description *Big Remote Play* and a two-hour lease, renewed every 30 minutes while sharing;
3. **reads them back** from the router: *Game ports open on the router* is said only for forwards the router lists; a port another device already uses is left alone and reported;
4. compares the router's internet address with the public address seen from outside: CGNAT or a second router is said plainly, and then no address is offered;
5. shows **Address for Moonlight** (the public IPv4, and a domain set up in Big Remote Play that leads to it), to test from another network such as mobile data;
6. removes its own forwards when sharing stops (any other forward on the router is never touched); a forward left behind by a crash ends with its lease.

Sunshine's own `upnp` option stays off, so the ports are not requested twice. On that ZTE router all six ports opened, were listed pointing at this computer and were removed again, and the existing ZeroTier forward was kept. A real connection from mobile data still has to be tested by a person.

## Firewall on this computer

Linux distributions use different tools. Big Remote Play detects **firewalld** and **ufw** by their service state; rules managed directly with nftables or iptables need administrator rights to read and are not inspected.

- Over a **private network**, traffic arrives on the VPN interface (`tailscale0`, `zt…`). If a firewall blocks it, allow the streaming ports; nothing on the router changes.
- Big Remote Play never disables a firewall and never creates a rule without asking.
