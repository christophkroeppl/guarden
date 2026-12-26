"""`hose.unpack` refuses an archive that is too large, too deep, or sparse."""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from guarden import errors, hose


def archive(members) -> io.BytesIO:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as stream:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if data is None:
                info.type = tarfile.DIRTYPE
                stream.addfile(info)
            else:
                info.size = len(data)
                stream.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    return buffer


def sparse_archive() -> io.BytesIO:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as stream:
        info = tarfile.TarInfo("big")
        info.size = 5
        info.pax_headers = {
            "GNU.sparse.map": "0,5",
            "GNU.sparse.realsize": "1000000",
        }
        stream.addfile(info, io.BytesIO(b"hello"))
    buffer.seek(0)
    return buffer


class UnpackTest(unittest.TestCase):
    def setUp(self) -> None:
        self._umask = os.umask(0o022)
        self._directory = tempfile.TemporaryDirectory()
        self.target = Path(self._directory.name) / "tree"

    def tearDown(self) -> None:
        os.umask(self._umask)
        self._directory.cleanup()

    def unpack(self, members) -> int:
        return hose.unpack(archive(members), self.target)

    def mode(self, relative: str) -> int:
        return stat.S_IMODE((self.target / relative).stat().st_mode)

    def refusal(self, members, **limits) -> errors.GuardenError:
        patches = [
            mock.patch.object(hose, name, value, create=True)
            for name, value in limits.items()
        ]
        for patch in patches:
            patch.start()
        try:
            with self.assertRaises(errors.GuardenError) as raised:
                self.unpack(members)
        finally:
            for patch in patches:
                patch.stop()
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
        self.assertNotIn("\n", raised.exception.message)
        return raised.exception

    def test_an_ordinary_tree_unpacks_with_normalised_modes(self) -> None:
        written = self.unpack(
            [
                ("a.txt", b"hi", 0o644),
                ("deep/nested/b.txt", b"x", 0o644),
                ("run.sh", b"#!/bin/sh\n", 0o755),
                ("private", None, 0o755),
            ]
        )
        self.assertEqual(written, 3)
        self.assertEqual(self.mode("."), 0o755)
        self.assertEqual(self.mode("a.txt"), 0o644)
        self.assertEqual(self.mode("deep"), 0o755)
        self.assertEqual(self.mode("deep/nested"), 0o755)
        self.assertEqual(self.mode("deep/nested/b.txt"), 0o644)
        self.assertEqual(self.mode("run.sh"), 0o755)
        self.assertEqual(self.mode("private"), 0o755)

    def test_special_bits_from_the_archive_do_not_survive(self) -> None:
        self.unpack(
            [
                ("suid.sh", b"x", 0o4755),
                ("stickydir", None, 0o1755),
            ]
        )
        self.assertEqual(self.mode("suid.sh"), 0o755)
        self.assertEqual(self.mode("stickydir"), 0o755)

    def test_a_file_where_a_directory_is_needed_is_refused(self) -> None:
        failure = self.refusal(
            [("a", b"x", 0o644), ("a/b", b"y", 0o644)]
        )
        self.assertEqual(failure.code, errors.REJECTED_INPUT)

    def test_a_file_where_a_directory_member_was_is_refused(self) -> None:
        failure = self.refusal(
            [("a/b", b"x", 0o644), ("a", b"y", 0o644)]
        )
        self.assertEqual(failure.code, errors.REJECTED_INPUT)

    def test_a_directory_where_a_file_was_is_refused(self) -> None:
        failure = self.refusal(
            [("a", b"x", 0o644), ("a", None, 0o755)]
        )
        self.assertEqual(failure.code, errors.REJECTED_INPUT)

    def test_a_member_over_the_per_member_limit_is_refused(self) -> None:
        failure = self.refusal(
            [("big", b"0123456789", 0o644)], MAX_MEMBER_BYTES=4
        )
        self.assertIn("per-member", failure.message)
        self.assertIn("4", failure.message)
        written = self.target / "big"
        if written.exists():
            self.assertLessEqual(written.stat().st_size, 4)

    def test_the_total_limit_is_counted_across_members(self) -> None:
        failure = self.refusal(
            [("one", b"12345678", 0o644), ("two", b"12345678", 0o644)],
            MAX_TOTAL_BYTES=12,
            MAX_MEMBER_BYTES=1000,
        )
        self.assertIn("total", failure.message)
        self.assertIn("12", failure.message)

    def test_members_over_the_count_limit_are_refused(self) -> None:
        failure = self.refusal(
            [(f"f{index}", b"", 0o644) for index in range(4)],
            MAX_MEMBERS=3,
        )
        self.assertIn("member", failure.message)
        self.assertIn("3", failure.message)

    def test_a_path_over_the_depth_limit_is_refused(self) -> None:
        failure = self.refusal(
            [("a/b/c.txt", b"x", 0o644)], MAX_PATH_DEPTH=2
        )
        self.assertIn("depth", failure.message)

    def test_a_path_over_the_length_limit_is_refused(self) -> None:
        failure = self.refusal(
            [("ééé", b"x", 0o644)], MAX_PATH_LENGTH=5
        )
        self.assertIn("length", failure.message)

    def test_a_component_over_255_bytes_is_refused(self) -> None:
        failure = self.refusal([("é" * 128, b"x", 0o644)])
        self.assertIn("255", failure.message)

    def test_a_long_name_is_shortened_in_the_diagnostic(self) -> None:
        failure = self.refusal([("a" * 300, b"x", 0o644)])
        self.assertIn("...", failure.message)
        self.assertLess(len(failure.message), 250)

    def test_a_nul_in_a_member_name_is_refused(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(
            fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT
        ) as stream:
            info = tarfile.TarInfo("x")
            info.size = 1
            info.pax_headers = {"path": "a\x00b"}
            stream.addfile(info, io.BytesIO(b"x"))
        buffer.seek(0)
        with self.assertRaises(errors.GuardenError) as raised:
            hose.unpack(buffer, self.target)
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
        self.assertIn("NUL", raised.exception.message)

    def test_a_regular_file_naming_the_staging_directory_is_refused(self) -> None:
        for name in (".", "./", ".//"):
            with self.subTest(name=name):
                with self.assertRaises(errors.GuardenError) as raised:
                    self.unpack([(name, b"x", 0o644)])
                self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)

    def test_an_extended_header_over_the_header_limit_is_refused(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(
            fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT
        ) as stream:
            info = tarfile.TarInfo("big")
            info.size = 1
            info.pax_headers = {"comment": "x" * 70000}
            stream.addfile(info, io.BytesIO(b"x"))
        buffer.seek(0)
        with self.assertRaises(errors.GuardenError) as raised:
            hose.unpack(buffer, self.target)
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
        self.assertIn("header", raised.exception.message)

    def test_many_extended_headers_count_against_the_member_limit(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(
            fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT
        ) as stream:
            for index in range(5):
                info = tarfile.TarInfo(f"f{index}")
                info.size = 0
                info.pax_headers = {"comment": "y"}
                stream.addfile(info, io.BytesIO(b""))
        buffer.seek(0)
        with mock.patch.object(hose, "MAX_MEMBERS", 3, create=True):
            with self.assertRaises(errors.GuardenError) as raised:
                hose.unpack(buffer, self.target)
        self.assertIn("extended", raised.exception.message)

    def test_a_directory_member_declaring_a_body_is_refused(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(
            fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT
        ) as stream:
            info = tarfile.TarInfo("somedir")
            info.size = 8
            stream.addfile(info, io.BytesIO(b"12345678"))
        data = bytearray(buffer.getvalue())
        data[156:157] = b"5"
        data[148:156] = b"        "
        data[148:156] = f"{sum(data[:512]):06o}\x00 ".encode()
        with self.assertRaises(errors.GuardenError) as raised:
            hose.unpack(io.BytesIO(bytes(data)), self.target)
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)

    def test_a_sparse_member_is_refused_by_name(self) -> None:
        with self.assertRaises(errors.GuardenError) as raised:
            hose.unpack(sparse_archive(), self.target)
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
        self.assertIn("sparse", raised.exception.message)

    def test_directories_a_name_implies_count_as_entries(self) -> None:
        with mock.patch.object(hose, "MAX_MEMBERS", 5):
            self.assertEqual(self.unpack([("a/b/c/f", b"", 0o644)]), 1)
            with self.assertRaises(errors.GuardenError) as raised:
                self.unpack([("x/y/z/f", b"", 0o644), ("p/q/f", b"", 0o644)])
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
        self.assertIn("member limit", raised.exception.message)

    def test_a_sparse_map_is_refused_before_it_is_read(self) -> None:
        body = b"400000\n" + b"0\n1\n" * 400000
        buffer = io.BytesIO()
        with tarfile.open(
            fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT
        ) as stream:
            info = tarfile.TarInfo("big")
            info.size = len(body)
            info.pax_headers = {
                "GNU.sparse.major": "1",
                "GNU.sparse.minor": "0",
                "GNU.sparse.realsize": "5",
            }
            stream.addfile(info, io.BytesIO(body))
        buffer.seek(0)
        with self.assertRaises(errors.GuardenError) as raised:
            hose.unpack(buffer, self.target)
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
        self.assertIn("sparse", raised.exception.message)
        self.assertLess(buffer.tell(), 100_000)

    def test_a_pax_size_that_disagrees_with_the_body_is_refused(self) -> None:
        for size in ("-5", "-512", "-100000000", "0"):
            with self.subTest(size=size):
                buffer = io.BytesIO()
                with tarfile.open(
                    fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT
                ) as stream:
                    for name in ("a", "b"):
                        info = tarfile.TarInfo(name)
                        info.size = 5
                        info.pax_headers = {"size": size}
                        stream.addfile(info, io.BytesIO(b"hello"))
                buffer.seek(0)
                with self.assertRaises(errors.GuardenError) as raised:
                    hose.unpack(buffer, self.target)
                self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)

    def test_a_corrupt_stream_is_refused_not_a_traceback(self) -> None:
        valid = archive([("a.txt", b"hello world" * 20, 0o644)]).getvalue()
        compressed = gzip.compress(valid)
        damaged = bytearray(compressed)
        damaged[-5] ^= 0xFF
        two = archive(
            [("a", b"x" * 512, 0o644), ("b", b"y" * 512, 0o644)]
        ).getvalue()
        cases = {
            "random bytes": (b"this is not a tar archive at all" * 20, "could not be read"),
            "empty stream": (b"", "could not be read"),
            "truncated plain tar": (valid[:600], "could not be read"),
            "truncated after a complete member": (
                two[:1124],
                "could not be read",
            ),
            "ends at a member boundary": (two[:1024], "could not be read"),
            "a damaged second header": (
                two[:1024] + b"\xff" * 8 + two[1032:],
                "could not be read",
            ),
            "gzip stream": (compressed, "git archive --format=tar"),
            "truncated gzip": (
                compressed[: len(compressed) // 2],
                "git archive --format=tar",
            ),
            "corrupt gzip checksum": (
                bytes(damaged),
                "git archive --format=tar",
            ),
            "bzip2 stream": (bz2.compress(valid), "git archive --format=tar"),
            "xz stream": (lzma.compress(valid), "git archive --format=tar"),
            "zstd magic": (
                b"\x28\xb5\x2f\xfd" + valid,
                "git archive --format=tar",
            ),
        }
        for label, (data, expected) in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(errors.GuardenError) as raised:
                    hose.unpack(io.BytesIO(data), self.target)
                self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
                self.assertIn(expected, raised.exception.message)
                self.assertNotIn("\n", raised.exception.message)

    def test_a_write_failure_is_the_host_not_a_refusal(self) -> None:
        real_chmod = os.chmod

        def fail_on_file(path, mode, *args, **kwargs):
            if str(path).endswith("a.txt"):
                raise OSError(28, "No space left on device")
            return real_chmod(path, mode, *args, **kwargs)

        with mock.patch.object(os, "chmod", side_effect=fail_on_file):
            with self.assertRaises(errors.GuardenError) as raised:
                self.unpack([("a.txt", b"x", 0o644)])
        self.assertEqual(raised.exception.code, errors.HOST_NOT_AS_ASSUMED)

    def test_a_large_global_header_is_refused_and_a_small_one_passes(self) -> None:
        def with_global(comment, members):
            buffer = io.BytesIO()
            record = f"comment={comment}\n".encode()
            length = len(record) + 2
            while len(str(length)) + 1 + len(record) != length:
                length = len(str(length)) + 1 + len(record)
            record = b"%d " % length + record
            with tarfile.open(
                fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT
            ) as stream:
                global_info = tarfile.TarInfo("global")
                global_info.type = tarfile.XGLTYPE
                global_info.size = len(record)
                stream.addfile(global_info, io.BytesIO(record))
                for name in members:
                    info = tarfile.TarInfo(name)
                    info.size = 1
                    stream.addfile(info, io.BytesIO(b"x"))
            buffer.seek(0)
            return buffer

        with self.assertRaises(errors.GuardenError) as raised:
            hose.unpack(with_global("x" * 9000, ["a"]), self.target)
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
        self.assertIn("header", raised.exception.message)
        written = hose.unpack(
            with_global("ok", [f"f{index}" for index in range(20)]), self.target
        )
        self.assertEqual(written, 20)

    def test_too_many_pax_records_are_refused(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(
            fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT
        ) as stream:
            info = tarfile.TarInfo("a")
            info.size = 1
            info.pax_headers = {f"k{index}": "v" for index in range(33)}
            stream.addfile(info, io.BytesIO(b"x"))
        buffer.seek(0)
        with self.assertRaises(errors.GuardenError) as raised:
            hose.unpack(buffer, self.target)
        self.assertEqual(raised.exception.code, errors.REJECTED_INPUT)
        self.assertIn("PAX records", raised.exception.message)

    def test_header_rules_count_globals_consecutive_and_negative_sizes(self) -> None:
        from types import SimpleNamespace

        strict = hose._StrictTarInfo
        strict.extended_headers = 0
        strict.global_headers = 0
        strict.consecutive_extended = 0
        with self.assertRaises(errors.GuardenError):
            strict._check_header(
                SimpleNamespace(type=tarfile.REGTYPE, size=-1, name="x")
            )
        strict._check_header(
            SimpleNamespace(type=tarfile.XGLTYPE, size=4, name="g")
        )
        with self.assertRaises(errors.GuardenError):
            strict._check_header(
                SimpleNamespace(type=tarfile.XGLTYPE, size=4, name="g")
            )
        strict.consecutive_extended = 0
        for _ in range(3):
            strict._check_header(
                SimpleNamespace(type=tarfile.XHDTYPE, size=4, name="pax")
            )
        with self.assertRaises(errors.GuardenError):
            strict._check_header(
                SimpleNamespace(type=tarfile.XHDTYPE, size=4, name="pax")
            )

    def test_a_link_member_is_still_refused(self) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as stream:
            info = tarfile.TarInfo("link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            stream.addfile(info)
        buffer.seek(0)
        with self.assertRaises(errors.GuardenError) as raised:
            hose.unpack(buffer, self.target)
        self.assertIn("link", raised.exception.message)


if __name__ == "__main__":
    unittest.main()
