"""Backward-compatible shim: re-exports ``guarden.swap`` as ``swap_file``.

Kept so the helper namespace the swap provisioning work exposed
(`swap`/`swapfile`/`swap_file`) resolves for test discovery and any caller
that imported it.
"""

from __future__ import annotations

from guarden.swap import (  # noqa: F401
    FSTAB_FREQ_PASS,
    FSTAB_OPTS,
    MEDIUM_RAM_GIB,
    SMALL_RAM_GIB,
    SWAP,
    SWAPFILE,
    SwapError,
    activate_swapfile,
    create_swapfile,
    provision_swap_subvolume,
    provision_swapfile,
    read_memtotal_gib,
    recommended_swap_size_gib,
    storage_items,
    swap_size_gib,
)
