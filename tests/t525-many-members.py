#!/usr/bin/env python3
"""Write a tar of empty members, for the hose member-count refusal."""

import io
import sys
import tarfile


def main() -> None:
    count = int(sys.argv[1])
    path = sys.argv[2]
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as stream:
        for index in range(count):
            info = tarfile.TarInfo(f"m{index:06d}")
            info.size = 0
            stream.addfile(info, io.BytesIO(b""))


if __name__ == "__main__":
    main()
