"""Swapfile provisioning on a dedicated, uncompressed btrfs subvolume.

Spec 8.7 / t_174b2cbe: a tiered-by-RAM swapfile lives on a dedicated btrfs
subvolume with compression disabled, is provisioned idempotently, activated
with `mkswap`/`swapon`, and persisted in /etc/fstab. Safety: an active
swapfile is never overwritten on size drift; an inactive one is replaced in
place; provisioning refuses when the subvolume is missing or not
compression-disabled, or when RAM is unreadable and no `[swap] max_gib` cap is
present.

Every host mutation goes through `hosttool.run` (so unit tests mock it), and
every filesystem path is a parameter so a private scratch tree can be staged
instead of the real host.
"""

from __future__ import annotations

from pathlib import Path

from guarden import errors, paths
from guarden import hosttool as h

# The dedicated, uncompressed btrfs subvolume that holds the host's swapfile
# (spec 8.7): /var/lib/guarden/swap. Compression is disabled on the subvolume
# via `btrfs property set compression none`; NOCOW is per-inode, so the
# swapfile itself gets `chattr -m` then `chattr +C` before allocation.
SWAP = paths.SWAP
SWAPFILE = "swapfile"

# Tiered-by-RAM sizing (spec 8.7), whole GiB:
#   <= 64 GiB RAM  -> 2x RAM
#   <= 128 GiB RAM -> 1x RAM
#   > 128 GiB RAM  -> 1/2x RAM (rounded up)
SMALL_RAM_GIB = 64
MEDIUM_RAM_GIB = 128

FSTAB_OPTS = "defaults,noatime,nofail"
FSTAB_FREQ_PASS = "0 0"


class SwapError(errors.GuardenError):
    """Swap provisioning cannot proceed on this host."""


# --------------------------------------------------------------------------
# sizing
# --------------------------------------------------------------------------


def read_memtotal_gib(path: Path | None = None) -> int:
    """MemTotal in whole GiB, rounded up.

    Raises :class:`SwapError` when the file is absent or has no `MemTotal:`
    line (RAM unreadable).
    """
    if path is None:
        path = paths.PREFIX / "proc" / "meminfo"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SwapError(f"cannot read {path}: {exc.strerror or exc}") from exc
    memtotal_kib = None
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) < 2:
                raise SwapError(f"malformed MemTotal line in {path}")
            try:
                memtotal_kib = int(parts[1])
            except ValueError as exc:
                raise SwapError(f"malformed MemTotal value in {path}") from exc
            break
    if memtotal_kib is None:
        raise SwapError(f"no MemTotal line in {path}")
    return -(-memtotal_kib // (1024 * 1024))


def swap_size_gib(mem_total_gib: int) -> int:
    """Tiered swap size in whole GiB for a given MemTotal (GiB)."""
    if mem_total_gib <= 0:
        raise SwapError(f"invalid MemTotal {mem_total_gib} GiB")
    if mem_total_gib <= SMALL_RAM_GIB:
        return mem_total_gib * 2
    if mem_total_gib <= MEDIUM_RAM_GIB:
        return mem_total_gib
    return -(-mem_total_gib // 2)


def recommended_swap_size_gib(meminfo_path: Path | None = None) -> int:
    """Swap size in whole GiB for this host's RAM."""
    return swap_size_gib(read_memtotal_gib(meminfo_path))


# --------------------------------------------------------------------------
# swap subvolume
# --------------------------------------------------------------------------


def _swap_subvolume_exists(subvolume: Path) -> bool:
    return h.run("btrfs", "subvolume", "show", str(subvolume)).ok


def _swap_compression_disabled(subvolume: Path) -> bool:
    result = h.run("btrfs", "property", "get", str(subvolume), "compression")
    return result.ok and result.line == "compression=none"


def _create_swap_subvolume(subvolume: Path) -> None:
    h.run_or_die("btrfs", "subvolume", "create", str(subvolume))
    h.run_or_die("btrfs", "property", "set", str(subvolume), "compression", "none")


def provision_swap_subvolume(subvolume: Path = paths.SWAP) -> None:
    """Idempotently ensure the swap subvolume exists with compression disabled."""
    if not _swap_subvolume_exists(subvolume):
        _create_swap_subvolume(subvolume)
    elif not _swap_compression_disabled(subvolume):
        _set_compression_disabled(subvolume)


# --------------------------------------------------------------------------
# swapfile
# --------------------------------------------------------------------------


def _swapfile_active(swapfile: Path) -> bool:
    result = h.run("swapon", "--show=NAME", "--noheadings")
    if not result.ok:
        return False
    target = str(swapfile)
    return any(line.strip() == target for line in result.out.splitlines())


def _swapfile_size(swapfile: Path) -> int | None:
    try:
        return swapfile.stat().st_size
    except FileNotFoundError:
        return None


def create_swapfile(swapfile: Path, size_gib: int) -> None:
    """Create (or replace an inactive) swapfile of ``size_gib`` GiB.

    Refuses to overwrite an active swapfile whose size differs from what is
    wanted (size drift). An active swapfile of the right size is left alone.
    An inactive or absent swapfile is created or replaced in place.
    """
    if size_gib <= 0:
        raise SwapError(f"invalid swapfile size {size_gib} GiB")
    wanted = size_gib * 1024 * 1024 * 1024
    if _swapfile_active(swapfile):
        current = _swapfile_size(swapfile)
        if current is not None and current != wanted:
            raise SwapError(
                f"active swapfile {swapfile} is {current} bytes, wanted {wanted}; "
                "refusing to overwrite"
            )
        return
    if not swapfile.parent.is_dir():
        raise SwapError(f"swap subvolume {swapfile.parent} does not exist")
    try:
        if swapfile.exists():
            swapfile.unlink()
        swapfile.touch()
    except OSError as exc:
        raise SwapError(f"cannot create swapfile {swapfile}: {exc.strerror or exc}") from exc
    for argv in (
        ("chattr", "-m", str(swapfile)),
        ("chattr", "+C", str(swapfile)),
        ("fallocate", "-l", str(wanted), str(swapfile)),
        ("chmod", "600", str(swapfile)),
        ("mkswap", str(swapfile)),
    ):
        result = h.run(*argv)
        if not result.ok:
            detail = (
                result.err.strip().splitlines()
                or result.out.strip().splitlines()
                or [str(result.code)]
            )[0]
            raise SwapError(f"{' '.join(argv)}: {detail}")


def activate_swapfile(swapfile: Path) -> None:
    """Activate the swapfile if it is not already active."""
    if not _swapfile_active(swapfile):
        h.run_or_die("swapon", str(swapfile))


def _fstab_line(swapfile: Path) -> str:
    return f"{swapfile} none swap {FSTAB_OPTS} {FSTAB_FREQ_PASS}\n"


def _fstab_device(line: str) -> str | None:
    stripped = line.lstrip()
    if not stripped or stripped.startswith("#"):
        return None
    parts = stripped.split()
    return parts[0] if parts else None


def _fstab_has_line(content: str, line: str) -> bool:
    wanted = line.rstrip("\n")
    return any(
        _fstab_device(existing) is not None and existing.rstrip("\n") == wanted
        for existing in content.splitlines()
    )


def _fstab_replace_or_append(content: str, swapfile: Path, line: str) -> str:
    wanted = line.rstrip("\n")
    device = str(swapfile)
    replaced = False
    out: list[str] = []
    for existing in content.splitlines(keepends=True):
        if _fstab_device(existing) == device:
            if not replaced:
                out.append(wanted + "\n")
                replaced = True
            continue
        out.append(existing)
    if replaced:
        return "".join(out)
    base = content
    if base and not base.endswith("\n"):
        base += "\n"
    return base + wanted + "\n"


def _persist_fstab(swapfile: Path, fstab: Path) -> None:
    line = _fstab_line(swapfile)
    with h.lock("swap-fstab"):
        content = fstab.read_text(encoding="utf-8") if fstab.is_file() else ""
        if _fstab_has_line(content, line):
            return
        updated = _fstab_replace_or_append(content, swapfile, line)
        mode = fstab.stat().st_mode & 0o777 if fstab.is_file() else 0o644
        h.write_file(fstab, updated, mode)


def provision_swapfile(
    swapfile: Path,
    size_gib: int | None = None,
    subvolume: Path = paths.SWAP,
    fstab: Path = paths.ETC / "fstab",
    meminfo_path: Path | None = None,
    max_gib: int | None = None,
) -> None:
    """Provision and activate the swapfile, persisting it in fstab.

    Refuses when the swap subvolume is missing or not compression-disabled.
    Raises :class:`SwapError`. When ``size_gib`` is ``None``, the size is
    computed from MemTotal and a :class:`SwapError` is raised when RAM is
    unreadable and no ``max_gib`` cap can be applied.
    """
    if size_gib is None:
        if max_gib is not None:
            try:
                size_gib = min(recommended_swap_size_gib(meminfo_path), max_gib)
            except SwapError:
                size_gib = max_gib
        else:
            size_gib = recommended_swap_size_gib(meminfo_path)
    if not _swap_subvolume_exists(subvolume):
        raise SwapError(f"swap subvolume {subvolume} does not exist")
    if not _swap_compression_disabled(subvolume):
        raise SwapError(f"swap subvolume {subvolume} is not compression-disabled")
    create_swapfile(swapfile, size_gib)
    activate_swapfile(swapfile)
    _persist_fstab(swapfile, fstab)


# --------------------------------------------------------------------------
# storage items (soil storage phase)
# --------------------------------------------------------------------------


def _swapfile_exists_sized_holds(swapfile: Path, wanted_bytes: int) -> bool:
    return swapfile.is_file() and _swapfile_size(swapfile) == wanted_bytes


def _set_compression_disabled(subvolume: Path) -> None:
    if not _swap_compression_disabled(subvolume):
        h.run_or_die("btrfs", "property", "set", str(subvolume), "compression", "none")


def storage_items(
    swapfile: Path = paths.SWAP / SWAPFILE,
    size_gib: int | None = None,
    subvolume: Path = paths.SWAP,
    fstab: Path = paths.ETC / "fstab",
    max_gib: int | None = None,
) -> list[h.Item]:
    """storage_items entries for the swap subvolume and swapfile.

    Six items: subvolume exists, compression disabled, subvolume provisioned,
    swapfile exists-sized-initialized, swapfile active, fstab persisted.
    """
    if size_gib is None:
        if max_gib is not None:
            try:
                size_gib = min(recommended_swap_size_gib(), max_gib)
            except SwapError:
                size_gib = max_gib
        else:
            size_gib = recommended_swap_size_gib()
    wanted_bytes = size_gib * 1024 * 1024 * 1024
    items: list[h.Item] = []

    def subvolume_holds() -> bool:
        return _swap_subvolume_exists(subvolume) and _swap_compression_disabled(
            subvolume
        )

    def subvolume_converge() -> None:
        provision_swap_subvolume(subvolume)

    def compression_holds() -> bool:
        return _swap_compression_disabled(subvolume)

    def compression_converge() -> None:
        _set_compression_disabled(subvolume)

    def swapfile_exists_sized_holds() -> bool:
        return _swapfile_exists_sized_holds(swapfile, wanted_bytes)

    def swapfile_exists_sized_converge() -> None:
        create_swapfile(swapfile, size_gib)

    def swapfile_active_holds() -> bool:
        return _swapfile_active(swapfile)

    def swapfile_active_converge() -> None:
        activate_swapfile(swapfile)

    def fstab_holds() -> bool:
        return fstab.is_file() and _fstab_has_line(
            fstab.read_text(encoding="utf-8"), _fstab_line(swapfile)
        )

    def fstab_converge() -> None:
        _persist_fstab(swapfile, fstab)

    items.append(
        h.Item(
            "swap subvolume exists",
            lambda: _swap_subvolume_exists(subvolume),
            subvolume_converge,
        )
    )
    items.append(
        h.Item(
            "swap subvolume compression disabled",
            compression_holds,
            compression_converge,
        )
    )
    items.append(h.Item("swap subvolume provisioned", subvolume_holds, subvolume_converge))
    items.append(
        h.Item(
            f"swapfile {swapfile} exists-sized-initialized",
            swapfile_exists_sized_holds,
            swapfile_exists_sized_converge,
        )
    )
    items.append(
        h.Item(f"swapfile {swapfile} active", swapfile_active_holds, swapfile_active_converge)
    )
    items.append(h.Item(f"swapfile {swapfile} fstab persisted", fstab_holds, fstab_converge))

    return items
