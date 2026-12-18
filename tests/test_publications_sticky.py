"""Two-pass sticky publication allocation."""

from __future__ import annotations

import unittest

from guarden import errors, publications


class StickyAllocationTest(unittest.TestCase):
    def test_a_new_earlier_name_does_not_take_an_existing_number(self) -> None:
        current = {"web": 20000, "websecure": 20001}
        allocated = publications.allocate(
            ["warpsecure", "web", "websecure"],
            current,
            set(),
            (20000, 20005),
            "traefik-production",
        )
        self.assertEqual(allocated["web"], 20000)
        self.assertEqual(allocated["websecure"], 20001)
        self.assertEqual(allocated["warpsecure"], 20002)

    def test_existing_names_all_keep_their_numbers(self) -> None:
        current = {
            "api": 20005,
            "cloudflared": 20017,
            "tcp0": 20010,
            "tcp1": 20011,
            "tcp2": 20012,
            "tcp3": 20013,
            "web": 20006,
            "websecure": 20007,
        }
        wanted = ["api", "cloudflared", "tcp0", "tcp1", "tcp2", "tcp3", "warpsecure", "web", "websecure"]
        allocated = publications.allocate(
            wanted, current, set(), (20000, 21000), "traefik-production"
        )
        for name, port in current.items():
            self.assertEqual(allocated[name], port)
        self.assertEqual(allocated["warpsecure"], 20000)

    def test_new_names_use_remaining_free_ports_in_sorted_order(self) -> None:
        allocated = publications.allocate(
            ["websecure", "warpsecure", "web"],
            {},
            {20000},
            (20000, 20003),
            "traefik-production",
        )
        self.assertEqual(
            allocated,
            {"warpsecure": 20001, "web": 20002, "websecure": 20003},
        )

    def test_a_used_current_number_is_reallocated(self) -> None:
        allocated = publications.allocate(
            ["web", "websecure"],
            {"web": 20000, "websecure": 20001},
            {20000},
            (20000, 20002),
            "traefik-production",
        )
        self.assertEqual(allocated["websecure"], 20001)
        self.assertEqual(allocated["web"], 20002)

    def test_an_invalid_span_is_refused(self) -> None:
        with self.assertRaises(errors.GuardenError):
            publications.allocate(["web"], {}, set(), (21000, 20000), "app")

    def test_no_free_port_names_the_unallocated_name(self) -> None:
        with self.assertRaises(errors.GuardenError) as caught:
            publications.allocate(
                ["web", "warpsecure"],
                {"web": 20000},
                {20001},
                (20000, 20001),
                "traefik-production",
            )
        self.assertIn("warpsecure", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
