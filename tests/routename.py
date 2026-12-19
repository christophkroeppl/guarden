#!/usr/bin/env python3
"""The spec's route name, against the allocator that computes it.

usage: routename.py <spec.md>

**A document that says what a program computes has to be checked against that
program, not against a copy of its answer.** `docs/spec.md` §4 states what a
route's allocated name is, and the allocator that produces it is
`publications.claim_host`. A suite that asserted the spec says
`<host_prefix><base host>` would be asserting a string copied out of the spec —
so it would stay green the moment the allocator and the spec drifted apart,
which is the exact defect ticket 358 exists to close.

So this asks the allocator. It calls the real function with the real arguments
and compares what the SPEC SAYS to what the allocator RETURNS:

  * the spec must state the form — `<track host_prefix><base host>` — as the
    name, and must not offer the shape the allocator never produced;
  * the spec's own examples must be names the allocator can produce, so each
    is checked by ALLOCATING it rather than by reading it;
  * `host.domain` must be stated as the `${domain}` substitution source only;
    the repository states the base host, and guarden appends no domain;
  * `tunnel_domain` must not add a suffix to a route or preview host.

**It runs in a machine and not on the checkout.** It imports guarden's own
allocator, so it executes a program of this repository, and the rule is that a
program of this repository is executed in a cut machine and nowhere else
(AGENTS.md, "Test seam"). It is a helper rather than a suite because its
subject is a document and a function, not a host's state — the same shape as
`tests/registryhost.py`, which reads the registry a program wrote.

Run by tests/t480-doc-claims.sh.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from guarden import publications  # noqa: E402

CONTAINED = re.compile(
    r"\b(?:inside|outside|within|beyond|under)\s+(?:a\s+|the\s+)?`?host\.domain", re.IGNORECASE
)
HISTORICAL = re.compile(
    r"\b(?:earlier|previous|previously|formerly|used\s+to|no\s+longer)\b", re.IGNORECASE
)

FAILURES: list[str] = []


def host_domain_containment_ok(paragraph: str) -> bool:
    """Whether a paragraph avoids placing a name inside or outside `host.domain`.

    The claim the spec used to make has the shape `<a name> outside host.domain`.
    Prose about the earlier revision is allowed to describe that shape, but only
    after the paragraph has said it is describing history.
    """
    for match in CONTAINED.finditer(paragraph):
        if not HISTORICAL.search(paragraph[: match.start()]):
            return False
    return True


def check(condition: bool, what: str) -> None:
    if not condition:
        FAILURES.append(what)


def section(text: str, heading: str) -> str:
    """The text of one `## N.` section, up to the next one."""
    start = text.find(f"\n## {heading} ")
    if start < 0:
        return ""
    rest = text[start + 1 :]
    nxt = rest.find("\n## ", 1)
    return rest if nxt < 0 else rest[:nxt]


def allocated(base_host: str, prefix: str) -> str:
    """The name the allocator gives this route, from the allocator itself."""
    return publications.claim_host(base_host, prefix, {}, "svc")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: routename.py SPEC.md\n")
        return 2
    spec = Path(argv[1]).read_text(encoding="utf-8")
    four = section(spec, "4.")
    nine = section(spec, "9.")
    three = section(spec, "3.")

    production = allocated("example.com", "")
    staging = allocated("example.com", "staging.")
    preview = allocated("example.com", "preview.")
    stage_web = allocated("web", "staging.")
    preview_web = allocated("web", "preview.")

    check(
        "<track host_prefix><base host>" in four,
        "spec §4 does not state `<track host_prefix><base host>` as a route's name",
    )
    check(
        production == "example.com",
        f"the allocator computes {production!r} for production; expected `example.com`",
    )
    check(
        staging == "staging.example.com",
        f"the allocator computes {staging!r} for staging; expected `staging.example.com`",
    )
    check(
        preview == "preview.example.com",
        f"the allocator computes {preview!r} for preview; expected `preview.example.com`",
    )
    check(
        stage_web == "staging.web",
        f"the allocator computes {stage_web!r} for base host `web` on staging; "
        f"expected `staging.web`",
    )
    check(
        preview_web == "preview.web",
        f"the allocator computes {preview_web!r} for base host `web` on preview; "
        f"expected `preview.web`",
    )
    check(
        "web.myapp.com" not in four,
        "spec §4 offers `web.myapp.com` as a route's name; the allocator never produces it",
    )

    for example, where, name in (
        ("staging.example.com", four, "§4"),
        ("staging.example.com", three, "§3.4"),
        ("preview.example.com", nine, "§9"),
        ("preview.web", nine, "§9"),
    ):
        check(
            example in where,
            f"spec {name} does not carry the example {example!r}, which the allocator produces",
        )

    check("host.domain" in four, "spec §4 does not state `host.domain`'s role")
    check(
        "${domain}" in four,
        "spec §4 does not state that `host.domain` is the `${domain}` substitution",
    )
    paragraphs = re.split(r"\n\s*\n", spec)
    check(
        any(
            "host.domain" in paragraph
            and "substitution" in paragraph
            and "${domain}" in paragraph
            for paragraph in paragraphs
        ),
        "no paragraph in the spec states `host.domain` as the `${domain}` substitution source",
    )
    for paragraph in paragraphs:
        match = CONTAINED.search(paragraph)
        if not match:
            continue
        check(
            host_domain_containment_ok(paragraph),
            "the spec places a name inside or outside `host.domain`: "
            f"{match.group(0)!r}; `host.domain` is the `${{domain}}` substitution's source",
        )
    for sample, expected in (
        (
            "A repository therefore cannot claim a name outside `host.domain`, and the only "
            "way to serve another domain is for the operator to set `host.domain`.",
            False,
        ),
        ("The earlier revision made the full name the label inside `host.domain`.", True),
        (
            "The repository states the base host in full, and `host.domain` is the "
            "`${domain}` substitution source.",
            True,
        ),
    ):
        check(
            host_domain_containment_ok(sample) is expected,
            f"the `host.domain` rule does not judge its own sample {sample!r}: expected "
            f"{'acceptance' if expected else 'refusal'}",
        )

    flat_four = " ".join(four.split())
    flat_lower = flat_four.lower()
    check(
        "the repository states the base host, and guarden appends no domain" in flat_lower,
        "spec §4 does not say the repository states the base host, and guarden appends "
        "no domain",
    )
    check(
        "guarden appends no domain" in flat_lower,
        "spec §4 does not say guarden appends no domain",
    )
    check(
        "only way to serve another domain" not in flat_lower,
        "spec §4 still states the stale claim that host_prefix is the only way to "
        "serve another domain",
    )
    check("tunnel_domain" in four, "spec §4 does not mention `tunnel_domain`")
    check(
        "does not participate in route or preview host allocation" in flat_four,
        "spec §4 does not say `tunnel_domain` no longer participates in route host allocation",
    )
    check(
        "<track host_prefix><host:>.<tunnel_domain>" not in four,
        "spec §4 still states the removed tunnel-suffixed route name",
    )

    for failure in FAILURES:
        sys.stderr.write(f"error: {failure}\n")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
