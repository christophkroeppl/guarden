# Phase 0: private-hostname resolver verification

Date: 2026-12-19
Status: superseded and historical. The private-route model this verified was removed on 2026-12-20
(`2026-12-20-remove-cloudflare-api-reconciler.md`): hostnames and Access are the operator's and
every tunnel route is an ingress row. The later `2026-12-22-retire-tunnel-sidecar-plan.md` (v5)
retired the pod-local DNS sidecar and `--dns-resolver-addrs` as well: cloudflared's default
resolver path reaches host systemd-resolved, so root `weedr hosts sync` writes the fenced
`/etc/hosts` block from `/var/lib/guarden/tunnel/hosts`. This document is kept only as historical
VM evidence about `/etc/hosts` versus raw DNS queries (the later host fence carries every tunnel-carried HTTP host, TCP tunnel routes are excluded); its sidecar recommendation is
superseded.

## Verdict

**Approach B is viable. Proceed with the pod-local DNS sidecar and `--dns-resolver-addrs`; do not switch to host-global approach A.**

The VM proves that `/etc/hosts` entries (including `AddHost=`-style entries) are visible only to libc/Go hosts lookup and are not answered by raw DNS queries sent to the resolver named in `/etc/resolv.conf`. Source inspection of `cloudflare/cloudflared` at tag `2026.11.0` proves that private-hostname virtual DNS forwards raw DNS to its configured resolver and never consults Go's hosts lookup. A same-pod sidecar bound to `127.0.0.1:5353` was reached on UDP and TCP, answered A, returned AAAA NODATA, and forwarded other names upstream.

## VM evidence

All commands were run inside a throwaway LXD VM cut from the golden snapshot, as `ubuntu` for rootless podman and with the pinned pasta options:

```
--network pasta:--map-gw,--ipv4-only,-a,10.0.2.100,-n,24,-g,10.0.2.2
```

The image was built locally inside the VM from files already on the machine (`/bin/busybox`, `/usr/bin/dig`, `/usr/bin/getent`, `/usr/bin/python3.14`, `/usr/lib/python3.14` and their `ldd` shared libraries), packed with `tar`, and imported with `podman import`; no image was fetched and no system tool was stubbed.

### `/etc/hosts` entries are not DNS answers

Container `/etc/hosts`:

```
127.0.0.1 localhost
::1 localhost
10.0.2.77 hosts-only.phase0.test
```

Container `/etc/resolv.conf` (mounted nameserver `10.0.2.2`, which pasta maps to the VM's `127.0.0.1:53` test responder):

```
search lxd
nameserver 10.0.2.2
```

Commands inside the container:

```sh
/usr/bin/getent hosts hosts-only.phase0.test
/usr/bin/dig +time=2 +tries=1 +noall +answer +comments hosts-only.phase0.test A
/usr/bin/dig +time=2 +tries=1 +noall +answer +comments hosts-only.phase0.test AAAA
/usr/bin/dig +time=2 +tries=1 +noall +answer +comments dns-only.phase0.test A
```

Output:

```
10.0.2.77       hosts-only.phase0.test

;; ->>HEADER<<- opcode: QUERY, status: NXDOMAIN, id: 39330
;; flags: qr rd ra; QUERY: 1, ANSWER: 0, AUTHORITY: 0, ADDITIONAL: 0

;; ->>HEADER<<- opcode: QUERY, status: NXDOMAIN, id: 55023
;; flags: qr rd ra; QUERY: 1, ANSWER: 0, AUTHORITY: 0, ADDITIONAL: 0

;; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 32896
;; ANSWER SECTION:
dns-only.phase0.test.   60      IN      A       198.51.100.42
```

The host-side responder log showed the queries arriving as raw DNS (`1 hosts-only.phase0.test -> NXDOMAIN`, `A dns-only.phase0.test -> 198.51.100.42`), confirming the nameserver in `/etc/resolv.conf` was the answering path and that the `/etc/hosts` entry was not a DNS record. The default container `/etc/resolv.conf` (`169.254.1.1`, `10.26.102.1`) also resolved `example.com` normally, so pasta DNS forwarding works.

### Same-pod sidecar answers the hosts record

The sidecar ran in a rootless pasta pod sharing the network namespace with the client container:

```sh
runuser -u ubuntu -- env -C /tmp podman pod create \
  --name phase0-pod --share=net \
  --network 'pasta:--map-gw,--ipv4-only,-a,10.0.2.100,-n,24,-g,10.0.2.2'

runuser -u ubuntu -- env -C /tmp podman run -d --log-level=error \
  --pod phase0-pod --name phase0-sidecar \
  -v /tmp/phase0/sidecar.py:/sidecar.py:ro \
  localhost/phase0-root /usr/bin/python3 /sidecar.py \
  --bind 127.0.0.1 --port 5353 \
  --name hosts-only.phase0.test --answer 203.0.113.77 \
  --upstream 10.0.2.2:53

runuser -u ubuntu -- env -C /tmp podman run --rm --log-level=error \
  --pod phase0-pod \
  -v /tmp/phase0/hosts:/etc/hosts:ro \
  -v /tmp/phase0/resolv.conf:/etc/resolv.conf:ro \
  localhost/phase0-root /bin/sh /client.sh 127.0.0.1 5353
```

Queries to the sidecar:

```sh
/usr/bin/dig @127.0.0.1 -p 5353 +time=2 +tries=1 +noall +answer +comments hosts-only.phase0.test A
/usr/bin/dig @127.0.0.1 -p 5353 +time=2 +tries=1 +noall +answer +comments hosts-only.phase0.test AAAA
/usr/bin/dig +tcp @127.0.0.1 -p 5353 +time=2 +tries=1 +noall +answer +comments hosts-only.phase0.test A
/usr/bin/dig @127.0.0.1 -p 5353 +time=2 +tries=1 +noall +answer +comments dns-only.phase0.test A
```

Output:

```
;; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 7021
;; flags: qr rd ra; QUERY: 1, ANSWER: 1, AUTHORITY: 0, ADDITIONAL: 0
hosts-only.phase0.test. 60 IN A 203.0.113.77

;; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 53519
;; flags: qr rd ra; QUERY: 1, ANSWER: 0, AUTHORITY: 0, ADDITIONAL: 0

;; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 16058
;; flags: qr rd ra; QUERY: 1, ANSWER: 1, AUTHORITY: 0, ADDITIONAL: 0
hosts-only.phase0.test. 60 IN A 203.0.113.77

;; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 33681
;; flags: qr rd ra; QUERY: 1, ANSWER: 1, AUTHORITY: 0, ADDITIONAL: 0
dns-only.phase0.test. 60 IN A 198.51.100.42
```

The sidecar log confirmed `A hosts-only.phase0.test -> 203.0.113.77`, `AAAA ... -> NODATA`, and `1 dns-only.phase0.test -> FORWARDED 10.0.2.2:53`. The same pod's client still saw `getent hosts hosts-only.phase0.test` return `10.0.2.77`, while its default DNS path returned NXDOMAIN for `hosts-only.phase0.test`.

## Source verification

Inspected repository `https://github.com/cloudflare/cloudflared` at tag `2026.11.0` (annotated tag object `71319b1dd12a2dae1a34f344aa747170145a9b1f`, checked-out commit `b0297f0b24c60a4cef743b7b878e2da3798cb839`).

- `ingress/origins/dns.go:18-29`: `region1.v2.argotunnel.com` is the lookup host used to discover the local resolver; lines 22-23 state the DNS request must go to the local DNS resolver over any local `/etc/hosts` configuration.
- `ingress/origins/dns.go:37-42`: `VirtualDNSServiceAddr` is `2606:4700:0cf1:2000:0000:0000:0000:0001:53`; default resolver is `127.0.0.1:53`.
- `ingress/origins/dns.go:67-86`: `NewStaticDNSResolverService` replaces the resolver address list and marks it static; `DialTCP` and `DialUDP` ignore the requested destination (`_ netip.AddrPort`) and dial the configured resolver address instead.
- `ingress/origins/dns.go:88-138`: without static addresses, the refresh loop resolves `region1.v2.argotunnel.com` and updates the captured resolver address.
- `ingress/origins/dns.go:179-204`: resolver discovery uses `net.Resolver{PreferGo: true, Dial: r.peekDial}` only to discover/capture the raw DNS resolver address; it is not the answering path for private queries.
- `cmd/cloudflared/flags/flags.go:170-171`: flag `dns-resolver-addrs` (`VirtualDNSServiceResolverAddresses`).
- `cmd/cloudflared/tunnel/configuration.go:217-228`: when `--dns-resolver-addrs` is supplied, a static DNS resolver service is constructed from those `netip.AddrPort` values and registered as the reserved service for `origins.VirtualDNSServiceAddr`; line 257 puts it on `TunnelConfig.OriginDNSService`.
- `cmd/cloudflared/tunnel/configuration.go:509-523`: `parseResolverAddrPorts` accepts literal `host:port` values, max 10.
- `ingress/origin_dialer.go:66-72, 96-112`: reserved TCP/UDP services are keyed by exact `netip.AddrPort`; the virtual DNS address dispatches to the DNS resolver service.
- `ingress/origin_dialer.go:132-143`: the default dialer dials `dest.String()` literally, with no hostname resolution or `/etc/hosts` consultation.
- `cmd/cloudflared/tunnel/subcommands.go`: `dnsResolverAddrsFlag` is defined on the `run` subcommand (`--dns-resolver-addrs` follows `run`).

## Current pod `AddHost=` entries

- `render._pod_unit` writes `AddHost=<name>:<ingress.alias>` for a pod's edge/sibling/routed hosts (`src/guarden/render.py:1351-1358, 1583`). The cloudflared service manifest has no routes or `needs:`, so its pod currently gets no `AddHost=` entries; private names are supplied by the `Volume=/var/lib/guarden/tunnel/hosts:/etc/hosts:ro` mount (`modules/cloudflared/cloudflared-production/.guarden/quadlet/cloudflared-production.container:11`).
- Even when podman writes `/etc/hosts` entries (from `AddHost=` or that file mount), the VM experiment shows they are not visible to raw DNS queries forwarded by the virtual DNS path. The virtual DNS dialer goes to its configured resolver address, not to a hosts lookup.

## Phase 3 implementation requirements confirmed

1. Convert `cloudflared-production` to a pod with cloudflared plus a pinned DNS sidecar sharing the pod network namespace, with the sidecar listening on IPv4 loopback (for example `127.0.0.1:5353`).
2. Run cloudflared as `tunnel --config /etc/cloudflared/config.yml run --dns-resolver-addrs=127.0.0.1:5353` so the virtual DNS service statically dials the sidecar and skips resolver discovery.
3. Sidecar must parse the generated hosts lines `<ingress.alias> <hostname>`, answer A queries for those names with the configured alias, answer AAAA with NOERROR and zero answers (NODATA), serve UDP and TCP, forward all other queries to a reachable upstream resolver (the container `/etc/resolv.conf` nameservers worked in the VM), and default/manage missing or empty hosts.
4. Mount the tunnel directory (not the single `hosts` file) into the sidecar and re-read the hosts path so `roots`' atomic temp+rename writes become visible live; remove or document the now-unused `/etc/hosts` single-file mount.
5. Keep the pod-local IPv4 `host:port` literal spelling required by `parseResolverAddrPorts`; do not rely on Go resolver or podman `AddHost=`/hosts entries for private resolution.
