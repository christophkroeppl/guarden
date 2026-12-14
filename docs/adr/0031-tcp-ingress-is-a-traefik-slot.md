# ADR-0031: TCP ingress is a Traefik slot, never a direct publication

Status: accepted
Date: 2026-12-13

## Context

A service may need an opaque TCP listener (a SOCKS5 proxy, a database proxy,
a game or peer port) reachable from outside the host. Guarden's existing
ingress is HTTP-shaped: `roots` renders Traefik HTTP routers keyed by hostname,
and a public `[ports] open` grant translates a public port directly onto the
service's loopback publication.

That direct translation is the wrong answer for TCP that must go through the
edge. It bypasses Traefik, and the objective that produced this ADR is explicit
that Traefik is the proxy and direct exposure of the container is not an
option.

Traefik cannot be a SOCKS5 server, but it carries SOCKS5 as opaque TCP. Plain
TCP has no SNI, so a TCP router is a catch-all: one entrypoint carries one
upstream. Per-service TCP routing therefore needs one entrypoint per active
route.

## Decision

1. The edge module declares a pool of TCP entrypoints with a new service key,
   `tcp_ingress = [ "<entrypoint>:<port>/tcp", ... ]`. They are allocated a
   loopback publication and bound on the edge pod exactly like the tunnel
   entrypoint, but they are **not** in `ingress`, so `soil` does not forward
   them unconditionally.
2. A manifest route may say `protocol: tcp`. It is rendered in the shared
   slice and its label and destination are recorded like any route's.
   `auth: true` is refused: Traefik TCP routers have no HTTP middleware.
3. The admin claims a slot per route in the root-owned
   `[tcp] routes = { <label> = "<entrypoint>" }` table, through
   `weedr tcp open|close|list`. The claim is persisted once and read by both
   `roots` and the firewall.
4. `roots` renders a Traefik TCP router on the claimed entrypoint, targeting
   `<service>:<publication>`. HTTP routers are never attached to a TCP slot.
5. The firewall renders a public DNAT and INPUT accept **only** when the
   route's recorded destination is `edge`. A `tunnel` claim gets no public
   DNAT; cloudflared gets an OUTPUT accept on the slot publication, and the
   edge gets an accept on the service publication. `loopback` is refused.
6. `share` issuances skip TCP routes: an Access policy is HTTP, and a TCP
   tunnel client is `cloudflared access tcp`, configured outside guarden.

## Consequences

- A client never dials a container. Every TCP path is client -> Traefik ->
  service publication, whether it arrived from the internet or from
  cloudflared.
- The pool is finite and root-owned. A repository cannot choose a slot or a
  public port; the admin can. Unused slots still consume loopback
  publications and are bound on the edge, but nothing is forwarded to them.
- Adding the pool to an edge that is already running needs the edge unit
  restarted. `units.install` reloads systemd but does not restart a running
  container, so an operator re-adding `gate-traefik` on an existing host must
  restart `traefik-production` before the new entrypoints exist.
- A TCP route has no edge login. The container's own authentication (for
  SOCKS5, its username/password or source rules) is the protection, and the
  destination is the exposure control.
- Preview instances do not get TCP slots: one slot is one upstream and every
  preview of a service shares the service's slot. A TCP claim on an instance
  is inert.
- One container carries either HTTP or TCP routes, never both. The firewall's
  accept set is keyed by container and publication, so a container that was
  both would make the tunnel-uid exclusion ambiguous.
