"""What varlock makes of a native schema, and what guarden makes of the same text.

`varlock` is the answer of varlock 1.26.0 for the entry schema, recorded here so that
no varlock is needed to run this: `KEY:sr` is a sensitive and required key, `-` in
either place is the opposite, and `refused` is a schema varlock reports as invalid.
`guarden` is written only where the two differ, and there guarden may only be the
stricter one: it asks for more, or it refuses. Where varlock refuses, guarden may
still answer, since a deploy is not the place that teaches varlock's own rules.
"""

from __future__ import annotations

import contextlib
import io
import re
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from guarden import errors, secretschema

REFUSED = "refused"


@dataclass(frozen=True)
class Case:
    name: str
    text: str
    varlock: str
    guarden: str = ""
    base: str = ""
    other: str = ""


PLAIN = "# @defaultSensitive=false @defaultRequired=false\n# ---\n"
CASES = [
    Case(
        "value-only-sens",
        PLAIN + "# @sensitive=true\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "sens-after-text",
        PLAIN + "# some text @sensitive\nA=\n",
        varlock="A:--",
    ),
    Case(
        "multi-comment",
        PLAIN + "# doc text\n# @sensitive\n# more\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "blank-between",
        PLAIN + "# @sensitive\n\nA=\n",
        varlock="refused",
    ),
    Case(
        "no-divider",
        "# @defaultSensitive=false\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "no-divider-blank",
        "# @defaultSensitive=false\n\nA=plain-text-1\n",
        varlock="A:-r",
    ),
    Case(
        "header-item-nodiv",
        "# @defaultSensitive=false\n# @sensitive\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "inline-comment-dec",
        PLAIN + "A= # @sensitive\nB=plain-text-1 # @sensitive @required\n",
        varlock="A:s- B:sr",
    ),
    Case(
        "inline-dec-val",
        PLAIN + "A=foo # @required @sensitive\n",
        varlock="A:sr",
    ),
    Case(
        "multiline",
        PLAIN + "A=\"\"\"\n# @public\nB=plain-text-1\n\"\"\"\n# @sensitive\nC=\n",
        varlock="A:-- C:s-",
    ),
    Case(
        "fn-val",
        PLAIN + "A=fallback($B, \"x\")\nB=\n",
        varlock="A:-- B:--",
    ),
    Case(
        "type-opts",
        PLAIN + "# @type=string(minLength=1) @sensitive\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "type-paren-at",
        PLAIN + "# @type=string(startsWith=\"@sensitive\")\nA=\n",
        varlock="A:--",
    ),
    Case(
        "crlf",
        "# @defaultSensitive=false @defaultRequired=false\r\n"
        "# ---\r\n"
        "# @sensitive\r\n"
        "A=\r\n"
        "B=plain-text-1\r\n",
        varlock="A:s- B:--",
    ),
    Case(
        "tabs",
        "#\t@defaultSensitive=false\t@defaultRequired=false\n"
        "# ---\n"
        "#\t@sensitive\t@required\n"
        "\tA\t=\t\n",
        varlock="refused",
    ),
    Case(
        "nospace",
        "#@defaultSensitive=false\n#@defaultRequired=false\n#---\n#@sensitive\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "defaults-no-div-after-item",
        "A=\n# @defaultSensitive=false\nB=\n",
        varlock="refused",
    ),
    Case(
        "dup",
        PLAIN + "# @sensitive\nA=\nA=plain-text-1\n",
        varlock="A:--",
    ),
    Case(
        "dup2",
        PLAIN + "A=\n# @sensitive @required\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "sens-fn",
        PLAIN + "# @sensitive=eq(\"a\",\"a\")\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "public-false",
        PLAIN + "# @public=false\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "optional-false",
        PLAIN + "# @optional=false\nA=\n",
        varlock="A:-r",
    ),
    Case(
        "dashes-many",
        "# @defaultSensitive=false\n# ----------\n# @sensitive\nA=\nB=\n",
        varlock="A:sr B:-r",
    ),
    Case(
        "divider=",
        "# @defaultSensitive=false\n# ==========\n# @sensitive\nA=\nB=\n",
        varlock="A:sr B:-r",
    ),
    Case(
        "divider-mid",
        PLAIN + "# @sensitive\n# ---\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "divider-mid2",
        PLAIN + "# @sensitive\n# ------\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "hash2",
        PLAIN + "## @sensitive\nA=plain-text-1\n",
        varlock="A:--",
    ),
    Case(
        "hashcom",
        PLAIN + "# # @sensitive\nA=plain-text-1\n",
        varlock="A:--",
    ),
    Case(
        "quoted-dec",
        PLAIN + "# @docs(\"see @public\") @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "apos-desc",
        PLAIN + "# don't forget\n# @example=don't @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "apos-dec",
        PLAIN + "# @type=string @example=it's @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "backtick-example",
        PLAIN + "# @example=`a @public` @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "key-no-eq",
        PLAIN + "# @sensitive\nA\nB=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "yes",
        PLAIN + "# @sensitive=yes\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "defreq-TRUE",
        "# @defaultRequired=TRUE\n# ---\nA=\n",
        varlock="refused",
    ),
    Case(
        "name-with-comma",
        PLAIN + "# @sensitive, @required\nA=\n",
        varlock="refused",
    ),
    Case(
        "name-with-colon",
        PLAIN + "# @sensitive: x\nA=\n",
        varlock="refused",
    ),
    Case(
        "example-paren",
        PLAIN + "# @example=\"a)\" @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "multiln-dec",
        PLAIN + "# @type=enum(\n#   a, b\n# ) @sensitive\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "multiln-dec2",
        PLAIN + "# @type=enum(\n#   a,\n#   @public)\n# @sensitive\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "multiln-fn",
        PLAIN + "A=fallback(\n  \"x\",\n  \"y\"\n)\n# @sensitive\nB=\n",
        varlock="A:-- B:s-",
    ),
    Case(
        "internal",
        PLAIN + "# @internal\nA=plain-text-1\n",
        varlock="A:--",
    ),
    Case(
        "sens-obj",
        PLAIN + "# @sensitive={preventLeaks=false}\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "commented-out-key",
        PLAIN + "# @sensitive\n# OLD=plain-text-1\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "commented-out-key-last",
        PLAIN + "A=plain-text-1\n# OLD=1\n",
        varlock="A:--",
    ),
    Case(
        "next-line-character",
        PLAIN + "# text\u0085# @public\n# @sensitive\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "form-feed",
        PLAIN + "# @sensitive\n# doc\f\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "line-separator",
        PLAIN + "# @sensitive\n# doc\u2028more\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "line-separator-in-value",
        PLAIN + "A=plain-text-1\u2028B=plain-text-1\n",
        varlock="A:--",
    ),
    Case(
        "nbsp",
        PLAIN + "#\u00a0@sensitive\nA=plain-text-1\n",
        varlock="A:--",
    ),
    Case(
        "cr-in-decorator",
        PLAIN + "# @sensitive\rA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "slash",
        PLAIN + "// @sensitive\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "required-false-comment",
        PLAIN + "# @sensitive # x\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "sens-hash",
        PLAIN + "# @sensitive#x\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "sens-dot",
        PLAIN + "# @sensitive.\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "defs-after-blank",
        "# intro\n\n# @defaultSensitive=false\n\nA=plain-text-1\n",
        varlock="A:-r",
    ),
    Case(
        "defs-two-blocks",
        "# @defaultSensitive=false\n\n# @sensitive\nA=plain-text-1\nB=plain-text-1\n",
        varlock="A:sr B:-r",
    ),
    Case(
        "defs-attached",
        "# intro\n\n# @defaultSensitive=false\nA=plain-text-1\nB=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "name-with-bang",
        PLAIN + "# @!sensitive\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "example-unq",
        PLAIN + "# @example=foo bar @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "unq-value-at",
        PLAIN + "# @type=string @docsUrl=https://x.y/@public @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "indent",
        PLAIN + "  # @sensitive\n  A=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "sens-space-eq",
        PLAIN + "# @sensitive = true\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "sens-sp-false",
        "# @sensitive = false\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "sens-space-false",
        "# @sensitive false\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "req-space-false",
        "# @required false\nA=\n",
        varlock="A:sr",
    ),
    Case(
        "q-false",
        "# @sensitive=\"false\" @required=\"false\"\nA=\n",
        varlock="refused",
    ),
    Case(
        "defs-dup",
        "# @defaultSensitive=true\n# @defaultSensitive=false\n# ---\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "infer-hashq",
        "# @defaultRequired=infer\n# ---\nA=\"#\"\n",
        varlock="A:sr",
    ),
    Case(
        "infer-bt",
        "# @defaultRequired=infer\n# ---\nA=``\n",
        varlock="A:s-",
    ),
    Case(
        "infer-sp",
        "# @defaultRequired=infer\n# ---\nA=\" \"\n",
        varlock="A:sr",
    ),
    Case(
        "decorator-after-value",
        PLAIN + "A=plain-text-1 # @sensitive\nB= # @required\n",
        varlock="A:s- B:-r",
    ),
    Case(
        "reference-to-sensitive",
        PLAIN + "# @sensitive\nB=plain-text-1\nA=$B\nD=\"${B}-x\"\nE=concat(\"u:\", $B)\n",
        varlock="A:-- B:s- D:-- E:--",
    ),
    Case(
        "space-false",
        "# @sensitive false\n"
        "A=plain-text-1\n"
        "# @sensitive = false\n"
        "B=plain-text-1\n"
        "# @required false\n"
        "C=\n",
        varlock="A:sr B:sr C:sr",
    ),
    Case(
        "def-space-false",
        "# @defaultSensitive false\n# ---\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "def-space-eq",
        "# @defaultSensitive = false\n# ---\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "mid-divider-public",
        "Z=plain-text-1\n\n# @public @optional\n# ======\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "mid-divider-public2",
        "Z=plain-text-1\n\n# @public @optional\n# --- section\nA=\n",
        varlock="refused",
    ),
    Case(
        "env-import",
        "# @currentEnv=$APP_ENV @import(./.env.base)\n# ---\n# @public\nAPP_ENV=production\n",
        varlock="APP_ENV:-r S:sr",
        base="# ---\nS=plain-text-1\n",
    ),
    Case(
        "desc-import",
        "# shared @import(./.env.base)\n# ---\n# @public\nB=production\n",
        varlock="B:-r",
        base="# ---\nS=plain-text-1\n",
    ),
    Case(
        "bt-paren",
        PLAIN + "# @type=string(startsWith=`(`) @sensitive\nA=(plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "esc-quote",
        PLAIN + "# @type=string(startsWith=\"\\\"\") @sensitive\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "type-apos",
        PLAIN + "# @type=string(startsWith=it's) @sensitive\nA=it'splain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "docs-esc",
        PLAIN + "# @docs(\"a \\\" b\", https://x.y) @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "example-esc",
        PLAIN + "# @example=\"a \\\" b\" @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "multiline-dec",
        PLAIN + "# @type=enum(\n#   plain-text-1, b\n# ) @sensitive @required\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "record",
        "# ---\n# @public\nA={\n  api=https://a.b,\n  docs=https://c.d\n}\n",
        varlock="A:-r",
    ),
    Case(
        "ff-blank",
        PLAIN + "# @sensitive\f\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "file-separator",
        PLAIN + "# @sensitive \u001c# note\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "imp-default",
        "# @defaultSensitive=false\n# @import(./.env.base)\n# ---\nS=\n",
        varlock="S:-r",
        base="# ---\nS=plain-text-1\n",
    ),
    Case(
        "imp-default2",
        "# @import(./.env.base)\n# ---\nS=\n",
        varlock="S:-r",
        base="# @defaultSensitive=false\n# ---\nS=plain-text-1\n",
    ),
    Case(
        "imp-quoted",
        "# @import(\"./.env.base\", pick=[\"S\"]) # note\n# ---\nB=plain-text-1\n",
        varlock="B:sr S:sr",
        base="# ---\nS=plain-text-1\n",
    ),
    Case(
        "imp-after-div",
        "# @defaultSensitive=false\n# ---\n# @import(./.env.base)\n\nB=plain-text-1\n",
        varlock="B:-r S:sr",
        base="# ---\nS=plain-text-1\n",
    ),
    Case(
        "imp-spaced",
        "# @import (./.env.base)\n# ---\nB=plain-text-1\n",
        varlock="refused",
        base="# ---\nS=plain-text-1\n",
    ),
    Case(
        "imp-inline",
        "# @import(./.env.base)\nB=plain-text-1\n",
        varlock="refused",
        base="# ---\nS=plain-text-1\n",
    ),
    Case(
        "section-word",
        "# @defaultSensitive=false\n# ---\n\n# Database\nA=plain-text-1\n",
        varlock="A:-r",
    ),
    Case(
        "section-word2",
        "# @defaultSensitive=false\n# ---\n\n# Database settings\nA=plain-text-1\n",
        varlock="A:-r",
    ),
    Case(
        "req-comment",
        PLAIN
        + (
            "# @sensitive # per-tenant key\n"
            "A=plain-text-1\n"
            "# @required # same as @required=true\n"
            "B=plain-text-1\n"
        ),
        varlock="A:s- B:-r",
    ),
    Case(
        "sens-undef",
        "# @defaultSensitive=true @defaultRequired=true\n"
        "# ---\n"
        "# @sensitive=undefined\n"
        "A=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "pub-second-comment",
        "# @example=foo # was @public\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "type-comment-pub",
        "# @type=string # not @public or @optional\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "sens-comment-pub",
        "# @sensitive # never @public\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "req-comment-opt",
        "# @type=string(minLength=1) # @optional in dev\nA=\n",
        varlock="A:sr",
    ),
    Case(
        "docs-comment-pub",
        "# @docs(https://x.y) # @public docs @optional\nA=plain-text-1\n",
        varlock="A:sr",
    ),
    Case(
        "loc-default-vs-imp-explicit",
        "# @defaultSensitive=false @defaultRequired=false\n# @import(./.env.base)\n# ---\nA=\n",
        varlock="A:sr",
        base="# ---\n# @sensitive @required\nA=\n",
    ),
    Case(
        "loc-nodefault-vs-imp-explicit-weak",
        "# @import(./.env.base)\n# ---\nA=\n",
        varlock="A:--",
        base="# ---\n# @public @optional\nA=\n",
    ),
    Case(
        "loc-nodefault-vs-imp-default-weak",
        "# @import(./.env.base)\n# ---\nA=\n",
        varlock="A:--",
        base=PLAIN + "A=\n",
    ),
    Case(
        "loc-true-vs-imp-explicit-weak",
        "# @defaultSensitive=true @defaultRequired=true\n# @import(./.env.base)\n# ---\nA=\n",
        varlock="A:--",
        base="# ---\n# @public @optional\nA=\n",
    ),
    Case(
        "loc-weak-vs-imp-default",
        "# @defaultSensitive=false @defaultRequired=false\n# @import(./.env.base)\n# ---\nA=\n",
        varlock="A:--",
        base="# ---\nA=\n",
    ),
    Case(
        "loc-explicit-weak",
        "# @import(./.env.base)\n# ---\n# @public @optional\nA=\n",
        varlock="A:--",
        base="# ---\n# @sensitive @required\nA=\n",
    ),
    Case(
        "two-imports",
        "# @import(./.env.base)\n# @import(./.env.c)\n# ---\n",
        varlock="A:--",
        base="# ---\n# @sensitive @required\nA=\n",
        other=(
            "# ---\n# @public @optional\nA=\n"
        ),
    ),
    Case(
        "infer-loc-empty",
        "# @defaultRequired=infer\n# @import(./.env.base)\n# ---\nA=\n",
        varlock="A:s-",
        base="# @defaultRequired=infer\n# ---\nA=plain-text-1\n",
    ),
    Case(
        "infer-loc-empty2",
        "# @defaultRequired=infer\n# @import(./.env.base)\n# ---\nA=\n",
        varlock="A:s-",
        base="# ---\nA=\n",
    ),
    Case(
        "infer-imp-empty",
        "# @defaultRequired=infer\n# @import(./.env.base)\n# ---\nA=plain-text-1\n",
        varlock="A:sr",
        base="# @defaultRequired=infer\n# ---\nA=\n",
    ),
    Case(
        "infer-imp-empty-loc-val-nodef",
        "# @import(./.env.base)\n# ---\nA=plain-text-1\n",
        varlock="A:s-",
        base="# @defaultRequired=infer\n# ---\nA=\n",
    ),
    Case(
        "dup-strong-first",
        PLAIN + "# @sensitive @required\nA=\nA=\n",
        varlock="A:--",
    ),
    Case(
        "dup-weak-first",
        "# ---\n# @public @optional\nA=\nA=\n",
        varlock="A:sr",
    ),
    Case(
        "dup-infer",
        "# @defaultRequired=infer\n# ---\nA=plain-text-1\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "undefined-pub",
        "# ---\n# @public=undefined @optional=undefined\nA=\n",
        varlock="A:sr",
    ),
    Case(
        "infer-undefined",
        "# @defaultRequired=infer\n# ---\nA=undefined\nB=\"undefined\"\nC=null\n",
        varlock="A:s- B:sr C:sr",
    ),
    Case(
        "bulk-infer",
        "# @defaultRequired=infer\n# @setValuesBulk(\"A=\", format=env)\n# ---\nA=\nB=\n",
        varlock="A:s- B:s-",
    ),
    Case(
        "bulk-infer2",
        "# @defaultRequired=infer\n"
        "# @setValuesBulk(\"{\\\"A\\\":\\\"\\\"}\", format=json)\n"
        "# ---\n"
        "A=\n"
        "B=\n",
        varlock="A:s- B:s-",
    ),
    Case(
        "unknown-dec",
        "# ---\n# @foo @Sensitive=false\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "wrong-case",
        PLAIN + "# @Sensitive\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "wrong-case-false",
        "# ---\n# @sensitive=False\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "sens-type-url",
        PLAIN + "# @type=url\nA=https://a.b\n# @type=md5\nB=\n# @type=uuid\nC=\n",
        varlock="A:-- B:-- C:--",
    ),
    Case(
        "indent-comment",
        "# ---\n  # note\nA=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "json",
        "# ---\nA={\"a\":\"b\"}\nB=plain-text-1\n",
        varlock="A:sr B:sr",
    ),
    Case(
        "fnbad",
        "# ---\nA=fn(foo bar)\nB=plain-text-1\n",
        varlock="refused",
    ),
    Case(
        "pick-empty",
        "# @import(./.env.base, pick=[])\n# ---\nB=plain-text-1\n",
        varlock="refused",
        base="# ---\nA=plain-text-1\n",
    ),
    Case(
        "post-div",
        "# ---\nA=plain-text-1 # ---\n",
        varlock="refused",
    ),
    Case(
        "import-only",
        "# @import(./.env.base)\n",
        varlock="A:sr",
        base="# ---\nA=plain-text-1\n",
    ),
    Case(
        "import-loc-type",
        "# @defaultSensitive=false @defaultRequired=false\n"
        "# @import(./.env.base)\n"
        "# ---\n"
        "# @type=string\n"
        "A=plain-text-1\n",
        varlock="A:--",
        base="# ---\nA=\n",
    ),
    Case(
        "export",
        "# ---\n# @public\nexport A=plain-text-1\n export  B = plain-text-1\n",
        varlock="A:-r B:sr",
    ),
    Case(
        "crlf-comment",
        "# @public\r\nA=plain-text-1\r\n",
        varlock="A:-r",
    ),
    Case(
        "triple",
        PLAIN + "A=\"\"\"\n# @sensitive\nX=1\n\"\"\"\nB=\n# @sensitive\nC=\n",
        varlock="A:-- B:-- C:s-",
    ),
    Case(
        "triple-bt",
        PLAIN + "A=```\nX=\"\n```\n# @sensitive\nC=\n",
        varlock="A:-- C:s-",
    ),
    Case(
        "single-multi",
        PLAIN + "A='x\nY=1'\n# @sensitive\nC=\n",
        varlock="A:-- C:s-",
    ),
    Case(
        "array-items",
        PLAIN + "A=[\n  a, # one\n  # b,\n  c,\n]\n# @sensitive\nB=\n",
        varlock="A:-- B:s-",
    ),
    Case(
        "import-multi",
        "# @import(\n"
        "#   ./.env.base,\n"
        "#   pick=[\n"
        "#     A, # first\n"
        "#     # B,\n"
        "#   ],\n"
        "# )\n"
        "# ---\n"
        "C=plain-text-1\n",
        varlock="A:sr C:sr",
        base="# ---\nA=plain-text-1\nB=plain-text-1\n",
    ),
    Case(
        "multi-nohash",
        "# @type=enum(\n  a)\nA=a\n",
        varlock="refused",
    ),
    Case(
        "jwt",
        PLAIN + "# @type=string(matches=regex(\"^a(b|c)#$\")) @sensitive\nA=plain-text-1\n",
        varlock="A:s-",
    ),
    Case(
        "post-text",
        "A=\"plain-text-1\" tail\n",
        varlock="refused",
    ),
    Case(
        "array-infer",
        "# @defaultRequired=infer\n# ---\nA=[]\nB={}\nC=\"\"\nD=[a]\n",
        varlock="A:sr B:sr C:s- D:sr",
    ),
    Case(
        "open-bracket-one-line",
        PLAIN + "# @sensitive\nA=[plain-text-1 b\nB=\n",
        varlock="A:s- B:--",
    ),
    Case(
        "open-reference",
        PLAIN + "# @sensitive\nA=[${plain-text-1]\nB=\n",
        varlock="A:s- B:--",
    ),
    Case(
        "bulk",
        "# @setValuesBulk(`{}`, format=json)\n"
        "# @defaultSensitive=false @defaultRequired=false\n"
        "# ---\n"
        "A=\n",
        varlock="A:--",
    ),
    Case(
        "example-words",
        PLAIN + "# @example=change me now @sensitive\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "example-hash",
        PLAIN + "# @example=\"a # b\" @sensitive\nA=\n",
        varlock="A:s-",
    ),
    Case(
        "bom",
        "\ufeff# @defaultSensitive=false @defaultRequired=false\n"
        "# ---\n"
        "# @sensitive\n"
        "A=\n"
        "B=plain-text-1\n",
        varlock="refused",
        guarden="A:s- B:--",  # a byte order mark is dropped, as editors write it
    ),
    Case(
        "defsens-prefix",
        "# @defaultSensitive=inferFromPrefix(PUBLIC_)\n"
        "# ---\n"
        "PUBLIC_A=plain-text-1\n"
        "B=plain-text-1\n",
        varlock="B:sr PUBLIC_A:-r",
        guarden="B:sr PUBLIC_A:sr",  # computed
    ),
    Case(
        "req-forEnv",
        PLAIN + "# @required=forEnv(production)\nA=\n",
        varlock="refused",
        guarden="A:-r",  # computed
    ),
    Case(
        "opt-forEnv",
        "# @defaultSensitive=false\n# ---\n# @optional=forEnv(development)\nA=\n",
        varlock="refused",
        guarden="A:-r",  # computed
    ),
    Case(
        "key-dots",
        PLAIN
        + (
            "# @sensitive\nA.B=plain-text-1\n# @sensitive\nA-B=plain-text-1\n# @sensitive\nC=z\n"
        ),
        varlock="A-B:s- A.B:s- C:s-",
        guarden="refused",  # no environment variable is spelled so
    ),
    Case(
        "pubthen",
        PLAIN + "# @sensitive @public\nA=plain-text-1\n",
        varlock="refused",
        guarden="A:s-",
    ),
    Case(
        "multiln-fn2",
        PLAIN + "A=concat(\n  B=\"x\",\n  \"y\"\n)\n# @sensitive\nB=\n",
        varlock="refused",
        guarden="A:-- B:s-",
    ),
    Case(
        "sens-call",
        PLAIN + "# @sensitive(preventLeaks=false)\nA=plain-text-1\n",
        varlock="refused",
        guarden="A:s-",
    ),
    Case(
        "type-infer",
        PLAIN + "# @type=opServiceAccountToken\nA=\n",
        varlock="refused",
        guarden="A:s-",
    ),
    Case(
        "hdr-sens-nat-first",
        "# @defaultSensitive=false\n# ---\n# @public\n# @sensitive\nA=plain-text-1\n",
        varlock="refused",
        guarden="A:sr",
    ),
    Case(
        "infer-tq",
        "# @defaultRequired=infer\n# ---\nA=\"\"\"\"\"\"\n",
        varlock="refused",
        guarden="A:s-",
    ),
    Case(
        "record-c",
        PLAIN + "# @type=object\nA=[\n  a,\n  # note\n  b\n]\n",
        varlock="refused",
        guarden="A:s-",
    ),
    Case(
        "imp-legacybase",
        "# @import(./.env.base)\n# ---\nB=plain-text-1\n",
        varlock="B:sr",
        guarden="refused",  # varlock sees no key there
        base="# ---\n# S\n",
    ),
    Case(
        "imp-glob",
        "# @import(./.env.base, pick=[S*])\n# ---\nB=plain-text-1\n",
        varlock="B:sr S:sr",
        guarden="refused",  # no patterns
        base="# ---\nS=plain-text-1\n",
    ),
    Case(
        "dec-then-text",
        "# @type=string was once @public\nA=plain-text-1\n",
        varlock="A:-r",
        guarden="refused",  # a weakening beside other text
    ),
    Case(
        "type-space-env",
        "# ---\n# @type env\nA=plain-text-1\n",
        varlock="refused",
        guarden="A:sr",  # guarden's own word
    ),
    Case(
        "type-env",
        "# ---\n# @type=env\nA=plain-text-1\n",
        varlock="refused",
        guarden="A:sr",  # guarden's own word
    ),
    Case(
        "undefined-sens",
        PLAIN + "# @sensitive=undefined\nA=\n# @required=undefined\nB=\n",
        varlock="A:-- B:--",
        guarden="A:s- B:-r",  # undefined is not evaluated
    ),
    Case(
        "enabled-false",
        "# ---\n# @sensitive={enabled=false}\nA=plain-text-1\n",
        varlock="A:-r",
        guarden="A:sr",  # an object is not evaluated
    ),
    Case(
        "twice",
        "# ---\n# @sensitive\n# @sensitive=false\nA=plain-text-1\n",
        varlock="refused",
        guarden="A:sr",
    ),
    Case(
        "disable",
        "# @import(./.env.base)\n# ---\nA=plain-text-1\n",
        varlock="A:sr",
        guarden="refused",  # not supported
        base="# @disable\n# ---\n# @public\nA=\n",
    ),
    Case(
        "hdr-type",
        "# @type=string\n# @docs(x)\n\n# ---\nA=plain-text-1\n",
        varlock="refused",
        guarden="A:sr",
    ),
    Case(
        "detached-docs",
        "# ---\nA=plain-text-1\n\n# @docs(https://x.y)\n\nB=plain-text-1\n",
        varlock="refused",
        guarden="A:sr B:sr",
    ),
    Case(
        "strayweak",
        "# ---\n# @public because\nA=plain-text-1\n",
        varlock="A:-r",
        guarden="refused",  # a weakening beside other text
    ),
    Case(
        "q-in-args",
        "# ---\n# @docs('tis) @public\nA=plain-text-1\n",
        varlock="A:-r",
        guarden="refused",  # an open quote
    ),
    Case(
        "nested-pick",
        "# @import(./.env.base, pick=[A, N])\n# ---\nB=plain-text-1\n",
        varlock="A:sr B:sr",
        guarden="refused",  # a picked key must exist
        base="# ---\nA=plain-text-1\n",
    ),
    Case(
        "cr-alone",
        "# note\r# @public\nA=plain-text-1\n",
        varlock="A:sr",
        guarden="refused",  # where a line ends is unsure
    ),
    Case(
        "nested-type",
        PLAIN + "# @type=array(enum(a, b), opts={x=1}) @sensitive\nA=[a]\n",
        varlock="refused",
        guarden="A:s-",
    ),
    Case(
        "unknown-name",
        PLAIN + "# @team=payments @sensitive\nA=plain-text-1\n",
        varlock="refused",
        guarden="A:s-",
    ),
    Case(
        "open-bracket",
        PLAIN + "# @sensitive\nA=[plain-text-1,\nB=\n",
        varlock="A:s- B:--",
        guarden="refused",  # a bracket left open over a line end
    ),
    Case(
        "open-reference-dec",
        PLAIN + "# @example=[${plain-text-1] @sensitive\nA=\n",
        varlock="A:s-",
        guarden="refused",  # an open reference
    ),
    Case(
        "bulk-create",
        "# @setValuesBulk(`{\"NEW\":\"x\"}`, format=json, createMissing=true)\n"
        "# @defaultSensitive=false @defaultRequired=false\n"
        "# ---\n"
        "A=\n",
        varlock="A:-- NEW:--",
        guarden="refused",  # keys no schema declares
    ),
    Case(
        "type-space-other",
        PLAIN + "# @type opServiceAccountToken\nA=\n",
        varlock="refused",
        guarden="A:s-",  # only @type env needs no `=`
    ),
]


def answer(case: Case, root: Path) -> str:
    files = {".env.schema": case.text, ".env.base": case.base, ".env.c": case.other}
    for name, text in files.items():
        if text:
            (root / name).write_bytes(text.encode("utf-8"))
    with contextlib.redirect_stderr(io.StringIO()):
        schema = secretschema.read(root / ".env.schema", root=root)
    return " ".join(
        f"{key.name}:{'s' if key.sensitive else '-'}{'r' if key.required else '-'}"
        for key in sorted(schema.keys, key=lambda key: key.name)
    )


def flags(said: str) -> dict[str, str]:
    return dict(one.split(":") for one in said.split())


class VarlockAgreementTest(unittest.TestCase):
    def test_every_case(self) -> None:
        for case in CASES:
            with self.subTest(case=case.name), tempfile.TemporaryDirectory() as directory:
                expected = case.guarden or case.varlock
                if expected != REFUSED:
                    self.assertEqual(answer(case, Path(directory)), expected)
                    continue
                with self.assertRaises(errors.GuardenError) as caught:
                    answer(case, Path(directory))
                message = str(caught.exception)
                self.assertEqual(caught.exception.code, 2)
                self.assertRegex(message, r"/\.env\.(schema|base|c):\d+: ")
                self.assertNotIn("\n", message)
                self.assertIsNone(re.search("plain-text", message), message)

    def test_a_difference_is_only_ever_stricter(self) -> None:
        for case in CASES:
            if not case.guarden or REFUSED in (case.guarden, case.varlock):
                continue
            with self.subTest(case=case.name):
                ours, theirs = flags(case.guarden), flags(case.varlock)
                self.assertEqual(ours.keys(), theirs.keys())
                for name, said in theirs.items():
                    for mine, yours in zip(ours[name], said, strict=True):
                        self.assertIn(mine, {yours, "s", "r"})


if __name__ == "__main__":
    unittest.main()
