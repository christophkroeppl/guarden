# Container SSH exec scope beside the TUI scope

**Supersedes** the TUI-only container SSH contract (spec §6.7 / `weedr ssh`,
ADR-era implicit contract): a manifest SSH exposure is no longer limited to a
container TUI.

## Status

accepted (2026-12-05) — implemented on `fix/hermes-exec-scope`.

## The decision

**A second scope, `exec`, sits beside `tui`.** A service manifest may declare
`ssh:` entries with `scope: tui` or `scope: exec`. Each scope is a distinct
grant: distinct user, distinct helper, distinct sudoers rule, distinct forced
command. `tui` keeps the existing behavior (a PTY into the container TUI, no
client argv). `exec` runs one client-supplied command inside the container as
uid 10000 via a root-owned helper; the host does not re-parse or interpret the
command.

**Forced command and helper.** `tui` authorizes
`restrict,pty,command="sudo -n <helper>"` and the helper runs
`podman exec -it <service>-<container> hermes --tui`. `exec` authorizes
`restrict,command="sudo -n <helper> \"$SSH_ORIGINAL_COMMAND\""` (no pty) and
the helper captures `$1`, then runs
`podman exec --user hermes -e HOME=/opt/data -e HERMES_HOME=/opt/data -w /opt/data -i <service>-<container> bash -c "$cmd"`
under the service account with a clean environment. The allow file stores the
unescaped command form; the authorized_keys line stores the escaped form.

**Threat model.** The container is the boundary. `/opt/data` is mounted and
mutable inside the container. `exec` runs as uid 10000. `/opt/data/.env` is
readable to the exec context. `podman exec` inherits the container's secret
environment. The helper sets `HOME` and `HERMES_HOME`; the host performs no
re-parsing of the client command.

## Consequences

- A manifest can expose both a TUI and a constrained exec surface for the same
  container, but they must use distinct SSH users.
- Existing tui grants are migrated by deleting the old unscoped helper/sudoers
  paths when the scoped grant is enabled/disabled.
- The sshd Match block remains restrictive (no forwarding, no agent, no X11, no
  tunnel); pty is granted only by the tui forced-command option.
