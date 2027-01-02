"""Portable tests for package verification, dependency rejection, and kernel table parsing."""
from datetime import datetime, timezone
import gzip
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import native_smoke as smoke
import pgdg_prepare as prep


HEADER4 = "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode\n"
HEADER6 = HEADER4.replace("rem_address", "remote_address")
LISTENER = " 0: 00000000:1234 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 1001\n"
ESTABLISHED = LISTENER.replace("0A ", "01 ").replace("1001\n", "1002\n")


class PackageTests(unittest.TestCase):
    def test_archive_size_and_digest(self):
        content = b"test archive"
        pin = {"Size": str(len(content)), "SHA256": hashlib.sha256(content).hexdigest()}
        prep.verify_archive(content, pin)
        for changed in (b"test archivE", b"test"):
            with self.subTest(changed=changed), self.assertRaisesRegex(prep.PreparationError, "archive_hash"):
                prep.verify_archive(changed, pin)

    def release(self, date, expiry=""):
        return (
            "Origin: apt.postgresql.org\nSuite: noble-pgdg\nCodename: noble-pgdg\n"
            "Architectures: amd64 arm64\n" + f"Date: {date}\n" + expiry + "\nSHA256:\n "
            + "a" * 64 + " 48 " + prep.INDEX + "\nSHA512:\n"
        ).encode()

    def test_signed_index_identity_and_freshness(self):
        now = datetime(2027, 1, 2, tzinfo=timezone.utc)
        entry = self.release("Sat, 26 Dec 2026 17:32:14 UTC")
        self.assertEqual(prep.signed_index_entry(entry, now), ("a" * 64, 48))
        for changed in (entry.replace(b"noble", b"jammy"), entry.replace(b"amd64 ", b""),
                        entry.replace(b" 48 ", b" 9000000 ")):
            with self.subTest(changed=changed), self.assertRaises(prep.PreparationError):
                prep.signed_index_entry(changed, now)

    def test_stale_future_and_expired_metadata_rejected(self):
        now = datetime(2027, 1, 2, tzinfo=timezone.utc)
        for metadata in (self.release("Sat, 5 Dec 2026 17:32:14 UTC"),
                         self.release("Sat, 2 Jan 2027 17:32:14 UTC"),
                         self.release("Sat, 26 Dec 2026 17:32:14 UTC",
                                      "Valid-Until: Thu, 31 Dec 2026 00:00:00 UTC\n")):
            with self.subTest(metadata=metadata), self.assertRaises(prep.PreparationError):
                prep.signed_index_entry(metadata, now)

    def test_signed_package_records_must_match_exactly(self):
        pins = prep.get_lock()["packages"]
        records = [f"Package: {name}\n" + "".join(f"{key}: {value}\n" for key, value in pin.items())
                   for name, pin in pins.items()]
        index = "\n".join(records)
        prep.verify_records(gzip.compress(index.encode()), pins)
        bad = (index.replace("17.12", "17.11"), index + "\n" + records[0],
               index.replace("amd64", "arm64"), index.replace("libc6", "unexpected-dependency"))
        for changed in bad:
            with self.subTest(changed_length=len(changed)), self.assertRaises(prep.PreparationError):
                prep.verify_records(gzip.compress(changed.encode()), pins)

    def test_unresolved_and_unidentified_loader_rejected(self):
        for rows in (["libpq.so.5 => not found"], ["linux-vdso.so.1 (0x011)"], ["bad data"]):
            with self.subTest(rows=rows), self.assertRaises(prep.PreparationError):
                prep.parse_ldd(rows)

    def test_libpq_host_fallback_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            payload = Path(folder).resolve()
            elf = {}
            for name in ("initdb", "postgres", "psql", "pg_dump", "pg_dumpall"):
                p = payload / prep.BINDIR / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"tool")
                elf[(prep.BINDIR / name).as_posix()] = {
                    "sha256": prep.digest(b"tool"), "needed": ["libpq.so.5"]}
            libpq = payload / prep.LIBPQ
            libpq.parent.mkdir(parents=True)
            libpq.write_bytes(b"libpq")
            (libpq.parent / "libpq.so.5").write_bytes(b"test-double")
            elf[prep.LIBPQ.as_posix()] = {"sha256": prep.digest(b"libpq"), "needed": []}
            with patch.object(prep, "get_lock", return_value={"elf": elf}), patch.object(
                prep.Path, "resolve", autospec=True, side_effect=lambda path, **kwargs: (
                    libpq if path.name == "libpq.so.5" else path
                )
            ), patch.object(prep, "checked_command", return_value=b""), patch.object(
                prep, "parse_ldd", return_value={"libpq.so.5": Path("/usr/lib/x86_64-linux-gnu/libpq.so.5")}
            ):
                with self.assertRaisesRegex(prep.PreparationError, "host_libpq_fallback"):
                    prep.verify_runtime(payload)


class SocketObservationTests(unittest.TestCase):
    def test_tcp4_and_tcp6_rows_distinguish_listening_from_connected(self):
        for header in HEADER4, HEADER6:
            with self.subTest(header=header):
                self.assertEqual(smoke.tcp_listener_inodes(io.StringIO(header + LISTENER + ESTABLISHED)), {1001})

    def test_bad_kernel_table_prevents_an_absence_claim(self):
        for table in ("unexpected header\n", HEADER6 + "malformed row\n"):
            with self.subTest(table=table), self.assertRaises(smoke.SmokeError):
                smoke.tcp_listener_inodes(io.StringIO(table))

    def test_own_listener_detected_and_unrelated_listener_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = root / "4410"
            (proc / "fd").mkdir(parents=True)
            (proc / "net").mkdir()
            (proc / "fd" / "4").touch()
            (proc / "net" / "tcp").write_text(HEADER4 + LISTENER, encoding="ascii")
            (proc / "net" / "tcp6").write_text(HEADER6, encoding="ascii")
            cluster = smoke.Cluster(root / "unused")
            cluster.process = Mock(pid=4410)
            with patch.object(smoke, "PROC", root), patch.object(cluster, "verify_supervisor"), patch.object(
                smoke.os, "readlink", return_value="socket:[1002]"
            ) as readlink:
                cluster.verify_no_tcp_listener()
                readlink.return_value = "socket:[1001]"
                with self.assertRaisesRegex(smoke.SmokeError, "owns a TCP listener"):
                    cluster.verify_no_tcp_listener()


class RecipeEvidenceTests(unittest.TestCase):
    def test_pg17_timeout_statement_matches_reviewed_recipe_contract(self):
        smoke.verify_dump("schema", b"CREATE TABLE fixture(i int);\n")
        smoke.verify_dump("data", b"SET transaction_timeout = 0;\n")
        with self.assertRaisesRegex(smoke.SmokeError, "transaction_timeout"):
            smoke.verify_dump("schema", b"SET transaction_timeout = 0;\n")
        with self.assertRaisesRegex(smoke.SmokeError, "transaction_timeout"):
            smoke.verify_dump("data", b"RESET ALL;\n")
