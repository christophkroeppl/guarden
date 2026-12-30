#!/usr/bin/env python3
"""Print the golden's packages, one per line, from packages/packages.toml.

It runs on the bare image, before the packages `guarden` imports are there.
"""

import tomllib
from pathlib import Path

LIST = Path(__file__).resolve().parents[1] / "packages" / "packages.toml"


def main() -> None:
    document = tomllib.loads(LIST.read_text(encoding="utf-8"))
    substrate = document["families"]["debian"]["packages"]
    golden = document["golden"]["debian"]["golden"]
    print("\n".join(dict.fromkeys([*substrate, *golden])))


if __name__ == "__main__":
    main()
