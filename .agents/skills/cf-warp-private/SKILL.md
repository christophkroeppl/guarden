---
name: cf-warp-private
description: How WARP / Cloudflare Tunnel / Zero Trust private hostnames reach a guarden container (Gateway, cloudflared, pasta, kernel DNAT, Traefik warpsecure). Use when touching or debugging tunnel routes, private names, cloudflared, `/etc/hosts` sync, `[ingress]` or firewall DNAT.
---

# guarden WARP routing

```mermaid
flowchart TD
  C["WARP client requests<br/>app.guarden"] --> G["Cloudflare Gateway<br/>private hostname route → tunnel"]
  G -->|"initial resolved IP<br/>172.64.128.0/20 by default"| T["cloudflared-production"]
  T -->|"container /etc/resolv.conf"| P1["pasta DNS<br/>169.254.1.1"]
  P1 --> S["host systemd-resolved stub<br/>127.0.0.53:53"]
  S --> H["host /etc/hosts fenced block<br/>10.0.2.2 app.guarden"]
  H -->|"A → 10.0.2.2"| T
  T -->|"TCP :443 to 10.0.2.2"| P2["pasta in cloudflared pod<br/>maps 10.0.2.2 to host loopback"]
  P2 --> D["kernel nat OUTPUT<br/>uid-owner cloudflared-production<br/>127.0.0.1:443 → warpsecure publication"]
  D --> E["Traefik edge<br/>warpsecure entrypoint"]
  E -->|"Host(`app.guarden`)"| R["Traefik service router<br/>registry-derived publication"]
  R --> A["application container"]
```

```mermaid
flowchart LR
  R["roots sync"] --> U["tunnel_http_entries<br/>dashboard first, HTTP tunnel routes,<br/>lowercase + dedupe, TCP excluded"]
  U --> C["/var/lib/guarden/tunnel/config.yml<br/>ingress rows"]
  U --> H["/var/lib/guarden/tunnel/hosts<br/>&lt;ingress.alias&gt; &lt;host&gt;"]
  C --> W["/run/guarden/tunnel-restart/generation<br/>rewritten when config bytes change"]
  W --> RP["cloudflared-production-restart.path"]
  RP --> RS["cloudflared-production-restart.service<br/>systemctl --user restart cloudflared-pod.service"]
  H --> WP["guarden-hosts.path"]
  WP --> WS["guarden-hosts.service<br/>weedr hosts sync"]
  WS --> F["host /etc/hosts<br/>single fenced block"]
  K["/etc/guarden/guarden.toml<br/>[ingress] alias, tunnel_domain, tunnel_auth"] --> WS
  K --> R
```

- **Names:** any DNS-shaped string (`app.guarden`, `bastion`), no registered domain needed. Routes are created in Cloudflare, never by guarden.
- **List them:** `cf network routes hostname list --per-page 1000` (`warp-cli` cannot).
- **Client:** WARP must carry `172.64.128.0/20`; the TLD must not be in Local Domain Fallback.
- **cloudflared:** only dials out. With `tunnel_auth = "token"`, `config.yml` rows are inert.
- **pasta:** `10.0.2.2` becomes host `127.0.0.1` before the kernel, so firewall rules never match `10.0.2.2`.
- **DNAT:** public ports in `PREROUTING`; cloudflared in uid-matched `OUTPUT` (443 → `warpsecure`, 80 → `web`). No masquerade.
- **Traefik:** `websecure` = public, ACME. `warpsecure` = tunnel, default certificate, **no auth middleware even with `auth: true`**; restrict access in Cloudflare.

## Sources

- Routes, tunnel config, hosts list: [`roots.py`](../../../src/guarden/roots.py), [`tunnel-ingress.yml.j2`](../../../src/guarden/templates/tunnel-ingress.yml.j2)
- `/etc/hosts` fence: [`hostfence.py`](../../../src/guarden/hostfence.py), [`weedr.py`](../../../src/guarden/weedr.py), [`guarden-hosts.path`](../../../src/guarden/templates/guarden-hosts.path), [`guarden-hosts.service`](../../../src/guarden/templates/guarden-hosts.service), [`hostprep.py`](../../../src/guarden/hostprep.py), [`furrow.py`](../../../src/guarden/furrow.py)
- DNAT and accepts: [`firewall.py`](../../../src/guarden/firewall.py)
- Settings: [`config.py`](../../../src/guarden/config.py), [`guarden.toml`](../../../src/guarden/templates/guarden.toml)
- Units: [`cloudflared`](../../../modules/cloudflared/cloudflared-production/.guarden/quadlet/), [`traefik.container`](../../../modules/gate-traefik/traefik-production/.guarden/quadlet/traefik.container)
- Tests: [`test_hosts_fence.py`](../../../tests/test_hosts_fence.py), [`t463`](../../../tests/t463-tunnel-resolver.sh), [`t464`](../../../tests/t464-tunnel-restart.sh), [`t465`](../../../tests/t465-test-guarden-warp.sh), [`tunnel_dns_probe.py`](../../../tests/tunnel_dns_probe.py), [`warp-e2e`](../../../tools/warp-e2e)
- Cloudflare: [private hostname](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/private-net/cloudflared/connect-private-hostname/), [routes](https://developers.cloudflare.com/cloudflare-one/networks/routes/add-routes/), [get started](https://developers.cloudflare.com/tunnel/get-started/)
