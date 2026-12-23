import ctypes
import hashlib
import os
import shutil
import struct
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from nupstudio import core


def nacp_bytes(title="", publisher="", version=""):
    data = bytearray(0x3070)
    for offset, value in ((0, title), (0x200, publisher), (0x3060, version)):
        encoded = value.encode("utf-8")
        data[offset:offset + len(encoded)] = encoded
    return bytes(data)


class ContainerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.files = {
            "base/exefs/main": b"base program" * 50,
            "base/romfs/exefs/odd.bin": b"asset",
            "base/romfs/empty.bin": b"",
            "updates/5/exefs/main": b"legacy" * 50,
            "updates/5/program1/exefs/main": b"native" * 50,
            "updates/5/romfs/shared.bin": b"base program" * 50,
            "dlc/0100000000001001/2/base/program/0/romfs/dlc.bin": b"dlc" * 50,
        }
        for rel, data in self.files.items():
            path = self.root / "dump" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.nup = self.root / "test.nup"
        core.pack_folder(self.root / "dump", self.nup, compression_level=3)
        self.out = self.root / "new" / "out"

    def extracted(self):
        return {p.relative_to(self.out).as_posix(): p.read_bytes()
                for p in self.out.rglob("*") if p.is_file()}

    def expected(self, *prefixes):
        return {rel: data for rel, data in self.files.items() if rel.startswith(prefixes)}

    def test_extract_everything_or_a_selection(self):
        core.extract_nup(self.nup, self.out)
        self.assertEqual(self.extracted(), self.files)
        for packages, subtree, prefixes in (
            ([1], "", ("updates/",)),
            ([2, 0], "", ("base/", "dlc/")),
            (None, "exefs", ("base/exefs", "updates/5/exefs", "updates/5/program1/exefs")),
            (None, "romfs", ("base/romfs", "updates/5/romfs", "dlc/")),
            ([2], "romfs", ("dlc/",)),
        ):
            with self.subTest(packages=packages, subtree=subtree):
                self.out = self.root / f"out-{packages}-{subtree}".replace(" ", "")
                core.extract_nup(self.nup, self.out, packages=packages, subtree=subtree)
                self.assertEqual(self.extracted(), self.expected(*prefixes))

    def test_invalid_selection_creates_nothing(self):
        for arguments in ({"packages": []}, {"packages": [3]}, {"packages": [-1]},
                          {"subtree": "data"}, {"packages": [2], "subtree": "exefs"}):
            with self.subTest(**arguments), self.assertRaises(core.NupError):
                core.extract_nup(self.nup, self.out, **arguments)
        self.assertFalse(self.out.parent.exists())

    def test_verify_reports_every_damaged_file(self):
        counts = core.verify_nup(self.nup)
        self.assertEqual(counts, {"packages": 3, "files": len(self.files),
                                  "bytes": sum(map(len, self.files.values()))})
        entry = next(e for e in core._read_container(self.nup).packages[0].entries
                     if e.rel == "exefs/main")
        for level in (0, 3):
            with self.subTest(level=level):
                core.pack_folder(self.root / "dump", self.nup, compression_level=level)
                entry = next(e for e in core._read_container(self.nup).packages[0].entries
                             if e.rel == "exefs/main")
                data = bytearray(self.nup.read_bytes())
                data[entry.offset + entry.stored // 2] ^= 0xFF
                self.nup.write_bytes(data)
                with self.assertRaises(core.NupError) as raised:
                    core.verify_nup(self.nup)
                self.assertIn("2 damaged", str(raised.exception))
                self.assertIn("base/exefs/main", str(raised.exception))
                self.assertIn("updates/5/romfs/shared.bin", str(raised.exception))

    def test_failed_extraction_does_not_replace_a_good_file(self):
        core.pack_folder(self.root / "dump", self.nup)
        entry = next(e for e in core._read_container(self.nup).packages[0].entries
                     if e.rel == "exefs/main")
        data = bytearray(self.nup.read_bytes())
        data[entry.offset] ^= 0xFF
        self.nup.write_bytes(data)
        target = self.out / "base/exefs/main"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"good")
        with self.assertRaisesRegex(core.NupError, "SHA-256"):
            core.extract_nup(self.nup, self.out)
        self.assertEqual(self.extracted(), {"base/exefs/main": b"good"})

    def cancel_at(self, message):
        def progress(_percent, text):
            if message in text:
                raise core.OperationCancelled("stop")
        return progress

    def test_cancelled_extraction_removes_only_what_it_created(self):
        with self.assertRaises(core.OperationCancelled):
            core.extract_nup(self.nup, self.out, self.cancel_at("dlc.bin"))
        self.assertFalse(self.out.parent.exists())
        keep = self.out / "updates" / "mine.txt"
        keep.parent.mkdir(parents=True)
        keep.write_bytes(b"mine")
        with self.assertRaises(core.OperationCancelled):
            core.extract_nup(self.nup, self.out, self.cancel_at("dlc.bin"))
        self.assertEqual(self.extracted(), {"updates/mine.txt": b"mine"})
        self.assertEqual([p.name for p in self.out.iterdir()], ["updates"])

    def test_cancelled_pack_edit_and_verify_leave_the_archive_alone(self):
        before = self.nup.read_bytes()
        operations = (
            ("Scanning", lambda p: core.pack_folder(self.root / "dump", self.nup, progress=p)),
            ("Writing", lambda p: core.pack_folder(self.root / "dump", self.nup,
                                                   compression_level=3, progress=p)),
            ("Writing", lambda p: core.pack_folder(self.root / "dump", self.nup, progress=p)),
            ("Writing", lambda p: core.edit_metadata(self.nup, title="New", progress=p)),
            ("Verifying", lambda p: core.verify_nup(self.nup, p)),
        )
        for message, operation in operations:
            with self.subTest(message=message), self.assertRaises(core.OperationCancelled):
                operation(self.cancel_at(message))
            self.assertEqual(self.nup.read_bytes(), before)
            self.assertEqual({p.name for p in self.root.iterdir()}, {"dump", "test.nup"})

    def test_scanning_can_be_cancelled_at_every_entry(self):
        seen = []

        def progress(_percent, text):
            seen.append(text)
            if len(seen) == 3:
                raise core.OperationCancelled("stop")

        with self.assertRaises(core.OperationCancelled):
            core.pack_folder(self.root / "dump", self.nup, progress=progress)
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(text.startswith("Scanning ") for text in seen))

    def large_archive(self):
        """Pack as if the test files were large enough to get spare metadata room."""
        with patch.object(core, "RESERVE_THRESHOLD", 1):
            core.pack_folder(self.root / "dump", self.nup, title="Old")
        return core._read_container(self.nup)

    def names(self):
        return {path.name for path in self.root.iterdir()}

    def test_metadata_is_edited_in_place_when_it_fits(self):
        container = self.large_archive()
        data = self.nup.read_bytes()[container.blob_offset:]
        icon = self.root / "icon.png"
        icon.write_bytes(os.urandom(100_000))
        with patch.object(core, "_rewrite_container") as rewrite:
            core.edit_metadata(self.nup, title="A much longer title " * 20, icon_path=str(icon),
                               title_id="0100000000002000", base_version="7")
            core.edit_metadata(self.nup, title="Short", package_index=1)
        rewrite.assert_not_called()
        after = self.nup.read_bytes()
        self.assertEqual(after[container.blob_offset:], data)
        packages = core.inspect_nup(self.nup)["packages"]
        self.assertEqual((packages[0]["title_id"], packages[0]["version"]),
                         ("0100000000002000", 7))
        self.assertEqual(packages[0]["icon_data"], icon.read_bytes())
        self.assertEqual(packages[1]["metadata"]["title"], "Short")
        core.verify_nup(self.nup)
        self.assertEqual(self.names(), {"dump", "test.nup", "icon.png"})

    def test_metadata_that_does_not_fit_rewrites_the_archive(self):
        core.pack_folder(self.root / "dump", self.nup)
        before = core._read_container(self.nup)
        with patch.object(core, "RESERVE_THRESHOLD", 1):
            core.edit_metadata(self.nup, title="Needs more room than there is")
        after = core._read_container(self.nup)
        self.assertGreater(after.blob_offset, before.blob_offset + core.METADATA_RESERVE)
        core.verify_nup(self.nup)
        with patch.object(core, "_rewrite_container") as rewrite:
            core.edit_metadata(self.nup, title="Now there is enough room for any title")
        rewrite.assert_not_called()
        other = self.root / "copy.nup"
        core.edit_metadata(self.nup, other, title="Copy")
        self.assertEqual(core.inspect_nup(other)["packages"][0]["metadata"]["title"], "Copy")

    def test_interrupted_edit_is_undone_at_every_step(self):
        self.large_archive()
        before = self.nup.read_bytes()
        sync = core._sync
        finished = 0
        for step in range(1, 6):
            calls = []

            def crash(file):
                calls.append(file)
                if len(calls) >= step:
                    file.flush()
                    raise KeyboardInterrupt  # not handled, like the process being killed
                sync(file)

            self.nup.write_bytes(before)
            with self.subTest(step=step):
                try:
                    with patch.object(core, "_sync", crash):
                        core.edit_metadata(self.nup, title="New")
                except KeyboardInterrupt:
                    pass
                else:
                    finished += 1
                title = core.inspect_nup(self.nup)["packages"][0]["metadata"]["title"]
                core.verify_nup(self.nup)
                # Steps: journal, magic cleared, tables written, magic restored, no crash.
                self.assertEqual(title, "New" if step >= 4 else "Old")
                if step < 4:
                    self.assertEqual(self.nup.read_bytes(), before)
                self.assertEqual(self.names(), {"dump", "test.nup"})
        self.assertEqual(finished, 1)

    def test_write_error_during_an_edit_restores_the_archive(self):
        self.large_archive()
        before = self.nup.read_bytes()
        write_head = core._write_head
        calls = []

        def fail_once(archive, head):
            calls.append(head)
            if len(calls) == 1:
                archive.seek(0)
                archive.write(bytes(200))
                raise OSError("disk error")
            write_head(archive, head)

        with patch.object(core, "_write_head", fail_once), self.assertRaises(OSError):
            core.edit_metadata(self.nup, title="New")
        self.assertEqual(self.nup.read_bytes(), before)
        self.assertEqual(self.names(), {"dump", "test.nup"})

    def test_opening_an_archive_during_an_edit_leaves_the_edit_alone(self):
        self.large_archive()
        sync = core._sync
        opened = []

        def sync_and_open(file):
            sync(file)
            for action in (lambda: core.inspect_nup(self.nup),
                           lambda: core.edit_metadata(self.nup, title="Other")):
                if Path(file.name) == core._full_path(self.nup) and len(opened) < 4:
                    with self.assertRaisesRegex(core.NupError, "is being saved"):
                        opened.append(action)
                        action()

        with patch.object(core, "_sync", sync_and_open):
            core.edit_metadata(self.nup, title="New")
        self.assertEqual(len(opened), 4)
        self.assertEqual(core.inspect_nup(self.nup)["packages"][0]["metadata"]["title"], "New")
        core.verify_nup(self.nup)
        self.assertEqual(self.names(), {"dump", "test.nup"})

    def test_edit_lock_is_exclusive_and_does_not_block_reading(self):
        with self.nup.open("r+b") as first, self.nup.open("r+b") as second:
            with core._edit_lock(first) as locked:
                self.assertTrue(locked)
                with self.assertRaises(core.NupError), core._edit_lock(second):
                    pass
                self.assertEqual(second.read(), self.nup.read_bytes())
            with core._edit_lock(second) as locked:
                self.assertTrue(locked)

    def test_archive_replaced_during_an_edit_is_not_overwritten(self):
        self.large_archive()
        place = core._place_metadata

        def replace(packages, *args):
            result = place(packages, *args)
            if not args:
                with patch.object(core, "_place_metadata", place):
                    core.pack_folder(self.root / "dump", self.nup, title="Other", title_id="1")
            return result

        with patch.object(core, "_place_metadata", replace), self.assertRaises(core.NupError):
            core.edit_metadata(self.nup, title="New")
        self.assertEqual(core.inspect_nup(self.nup)["packages"][0]["metadata"]["title"], "Other")
        core.verify_nup(self.nup)

    def test_editing_leaves_other_hard_links_alone(self):
        self.large_archive()
        backup = self.root / "backup.nup"
        try:
            os.link(self.nup, backup)
        except OSError:
            self.skipTest("no hard links here")
        before = backup.read_bytes()
        core.edit_metadata(self.nup, title="New")
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(core.inspect_nup(self.nup)["packages"][0]["metadata"]["title"], "New")

    @unittest.skipIf(os.name == "nt", "Windows cannot replace read-only files")
    def test_read_only_archive_is_replaced(self):
        self.large_archive()
        self.nup.chmod(0o444)
        core.edit_metadata(self.nup, title="New")
        self.assertEqual(core.inspect_nup(self.nup)["packages"][0]["metadata"]["title"], "New")

    def test_archive_is_copied_if_an_edit_in_place_would_be_unsafe(self):
        @contextmanager
        def no_lock(_archive):
            yield False

        for name, value in (("_sync_folder", Mock(side_effect=OSError("unsupported"))),
                            ("_edit_lock", no_lock)):
            with self.subTest(name):
                self.large_archive()
                with patch.object(core, name, value), \
                        patch.object(core, "_write_head") as write_head:
                    core.edit_metadata(self.nup, title="New")
                write_head.assert_not_called()
                self.assertEqual(self.names(), {"dump", "test.nup"})
                self.assertEqual(
                    core.inspect_nup(self.nup)["packages"][0]["metadata"]["title"], "New")

    def test_journal_is_safe_on_disk_before_the_archive_changes(self):
        self.large_archive()
        before = self.nup.read_bytes()

        def check(folder):
            self.assertEqual(folder, core._full_path(self.root))
            self.assertTrue(core._edit_journal(self.nup).is_file())
            self.assertEqual(self.nup.read_bytes(), before)

        with patch.object(core, "_sync_folder", side_effect=check) as sync_folder:
            core.edit_metadata(self.nup, title="New")
        sync_folder.assert_called_once()
        core._sync_folder(self.root)

    def test_base_with_only_numbered_programs_stays_whole(self):
        files = {"base/program1/exefs/main": b"1", "base/program2/romfs/x": b"2",
                 "base/control/control.nacp": nacp_bytes("Title", "Publisher", "1.0")}
        dump = self.root / "programs"
        for rel, data in files.items():
            (dump / rel).parent.mkdir(parents=True, exist_ok=True)
            (dump / rel).write_bytes(data)
        self.assertEqual(core.inspect_folder(dump)["title"], "Title")
        core.pack_folder(dump, self.nup)
        self.assertEqual(core.inspect_nup(self.nup)["packages"][0]["metadata"]["title"], "Title")
        core.extract_nup(self.nup, self.out)
        self.assertEqual(self.extracted(), files)

    def test_leftovers_of_an_edit_are_removed_but_not_those_of_a_running_one(self):
        self.large_archive()
        leftovers = (core._edit_journal(self.nup), core._partial_journal(self.nup))
        for path in leftovers:
            path.write_bytes(b"left over")
        with self.nup.open("r+b") as archive, core._edit_lock(archive):
            core.inspect_nup(self.nup)
            self.assertTrue(all(path.exists() for path in leftovers))
        core.inspect_nup(self.nup)
        self.assertFalse(any(path.exists() for path in leftovers))
        # They are never packed as part of a dump either.
        output = self.root / "dump/base/romfs/game.nup"
        for path in (core._edit_journal(output), core._partial_journal(output)):
            path.write_bytes(b"left over")
        core.pack_folder(self.root / "dump", output)
        core.extract_nup(output, self.out)
        self.assertEqual(self.extracted(), self.files)

    def test_saved_edit_succeeds_if_its_journal_cannot_be_deleted(self):
        self.large_archive()
        unlink = Path.unlink

        def refuse(path, *args, **kwargs):
            if ".nupstudio.journal" in path.name:
                raise PermissionError("in use")
            unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", refuse):
            core.edit_metadata(self.nup, title="New")
        self.assertEqual(core.inspect_nup(self.nup)["packages"][0]["metadata"]["title"], "New")
        self.assertEqual(self.names(), {"dump", "test.nup"})

    def test_archives_with_very_long_names_can_be_edited(self):
        for name in ("n" * 237 + ".nup", "\u30bc" * 79 + ".nup"):  # up to 241 bytes or characters
            with self.subTest(name[:3]), patch.object(core, "RESERVE_THRESHOLD", 1):
                nup = self.root / name
                core.pack_folder(self.root / "dump", nup)
                core.edit_metadata(nup, title="New")
                self.assertEqual(core.inspect_nup(nup)["packages"][0]["metadata"]["title"], "New")

    def test_progress_counts_all_work_exactly_once(self):
        self.add_varied_files()
        report = core._PackWriter.report
        for level in (0, 3):
            for small in (0, 1 << 22):
                seen = []

                def record(writer):
                    seen.append((writer.processed, writer.total))
                    report(writer)

                finish = core._PackWriter.finish

                def finish_and_record(writer, entry):
                    finish(writer, entry)
                    seen.append((writer.processed, writer.total))

                with self.subTest(level=level, small=small), \
                        patch.object(core, "SMALL_FILE_SIZE", small), \
                        patch.object(core._PackWriter, "report", record), \
                        patch.object(core._PackWriter, "finish", finish_and_record):
                    core.pack_folder(self.root / "dump", self.nup, compression_level=level)
                    self.assertEqual([done for done, _ in seen], sorted(done for done, _ in seen))
                    self.assertEqual(*seen[-1])

    def test_location_of_a_dump_does_not_change_its_package(self):
        identity = "0100000000001001"
        cases = {
            "updates/2024/GameA/base": (0, 0, 0), "updates/2024/GameA": (0, 0, 0),
            f"dlc/{identity}/2/Game/base": (0, 0, 0), "updates/x": (0, 0, 0),
            "game/updates/5": (1, 0, 5), "updates/2024/GameA/updates/7": (1, 0, 7),
            "updates/5/program1": (1, 0, 5), "updates/0": (1, 0, 0),
            f"dlc/{identity}": (2, int(identity, 16), 0),
            f"dlc/{identity}/2": (2, int(identity, 16), 2),
            f"dlc/{identity}/0/base/program/0": (2, int(identity, 16), 0),
            f"dlc/{identity}/2/updates/1": (1, 0, 1),
        }
        for path, expected in cases.items():
            with self.subTest(path):
                self.assertEqual(core._classify_package(Path("/dumps") / path), expected)

    def test_details_are_found_wherever_an_update_or_its_base_keeps_them(self):
        places = ("updates/5/romfs/control.nacp", "updates/5/control/Acd_0/control.nacp",
                  "base/control/Acd_0/control.nacp", "base/romfs/control.nacp")
        for index, place in enumerate(places):
            with self.subTest(place):
                dump = self.root / f"game{index}"
                for rel, data in (("base/exefs/main", b"1"), ("updates/5/exefs/main", b"2"),
                                  (place, nacp_bytes("Title", "Publisher", "1.5"))):
                    (dump / rel).parent.mkdir(parents=True, exist_ok=True)
                    (dump / rel).write_bytes(data)
                self.assertEqual(core.inspect_folder(dump)["title"], "Title")
                core.pack_folder(dump, self.nup)
                update = core.inspect_nup(self.nup)["packages"][1]
                self.assertEqual(update["metadata"]["title"], "Title")
        # An update's own details come before those of its base.
        (dump / "base/control").mkdir()
        (dump / "base/control/control.nacp").write_bytes(nacp_bytes("Base", "Publisher", "1.0"))
        (dump / "updates/5/romfs").mkdir()
        (dump / "updates/5/romfs/control.nacp").write_bytes(nacp_bytes("Update", "", "1.5"))
        found = core.inspect_folder(dump)
        self.assertEqual((found["title"], found["publisher"], found["display_version"]),
                         ("Update", "Publisher", "1.5"))

    def test_packages_that_would_overwrite_each_other_are_refused(self):
        (self.root / "dump/updates/6/exefs").mkdir(parents=True)
        (self.root / "dump/updates/6/exefs/main").write_bytes(b"six")
        core.pack_folder(self.root / "dump", self.nup)
        before = self.nup.read_bytes()
        with self.assertRaisesRegex(core.NupError, "updates/6"):
            core.edit_metadata(self.nup, update_version="6", package_index=1)
        self.assertEqual(self.nup.read_bytes(), before)
        # Such an archive from elsewhere can be repaired, and extracted one package at a time.
        with patch.object(core, "_check_distinct"):
            core.edit_metadata(self.nup, update_version="6", package_index=1)
        with self.assertRaisesRegex(core.NupError, "one at a time"):
            core.extract_nup(self.nup, self.out)
        self.assertFalse(self.out.exists())
        core.extract_nup(self.nup, self.out, packages=[2])
        self.assertEqual((self.out / "updates/6/exefs/main").read_bytes(), b"six")
        core.edit_metadata(self.nup, title="Only a title", package_index=1)
        core.edit_metadata(self.nup, update_version="5", package_index=1)
        core.extract_nup(self.nup, self.root / "all")
        (self.root / "dump/updates/06/exefs").mkdir(parents=True)
        (self.root / "dump/updates/06/exefs/main").write_bytes(b"again")
        with self.assertRaisesRegex(core.NupError, "updates/6"):
            core.pack_folder(self.root / "dump", self.nup)

    def test_names_differing_in_case_are_not_merged(self):
        build = core._make_build_packages

        def rename(*args):
            packages = build(*args)
            for entry in packages[0].entries:
                if entry.rel == "romfs/empty.bin":
                    entry.name, entry.rel = "MAIN.bin", "romfs/MAIN.bin"
            return packages

        (self.root / "dump/base/romfs/main.bin").write_bytes(b"lower")
        with patch.object(core, "_make_build_packages", rename), \
                patch.object(core, "ensure_no_legacy_overwrite"):
            core.pack_folder(self.root / "dump", self.nup)
        core.verify_nup(self.nup)
        with patch.object(core, "_ignores_case", return_value=True), \
                self.assertRaisesRegex(core.NupError, "MAIN.bin and romfs/main.bin"):
            core.extract_nup(self.nup, self.out)
        self.assertFalse(self.out.exists())
        (self.root / "Probe").touch()
        ignores_case = (self.root / "pROBE").exists()
        self.assertEqual(core._ignores_case(self.root), ignores_case)
        if ignores_case:
            with self.assertRaises(core.NupError):
                core.extract_nup(self.nup, self.out)
        else:
            core.extract_nup(self.nup, self.out)
            self.assertEqual((self.out / "base/romfs/main.bin").read_bytes(), b"lower")
            self.assertEqual((self.out / "base/romfs/MAIN.bin").read_bytes(), b"")

    def test_stale_journal_never_touches_another_archive(self):
        self.large_archive()
        journal = core._edit_journal(self.nup)
        previous = bytes(500)
        journal.write_bytes(b"NUPJ" + self.nup.stat().st_size.to_bytes(8, "little")
                            + hashlib.sha256(previous).digest() + previous)
        before = self.nup.read_bytes()
        core.verify_nup(self.nup)
        self.assertEqual(self.nup.read_bytes(), before)
        self.assertFalse(journal.exists())
        # A damaged journal is not used either.
        self.nup.write_bytes(bytes(4) + before[4:])
        journal.write_bytes(b"NUPJ" + self.nup.stat().st_size.to_bytes(8, "little")
                            + hashlib.sha256(previous).digest() + previous[:-1] + b"x")
        with self.assertRaises(core.NupError):
            core.verify_nup(self.nup)
        self.assertEqual(self.nup.read_bytes(), bytes(4) + before[4:])

    def add_varied_files(self):
        for index in range(24):
            folder = "base" if index % 2 else "updates/5"
            # Compressible, incompressible, repeated, and same-sized but different content.
            data = (bytes([index]) * 5000, os.urandom(500 + index), b"same" * 900,
                    os.urandom(3000))[index % 4]
            name = f"{folder}/romfs/varied/{index}.bin"
            path = self.root / "dump" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            self.files[name] = data

    def test_every_writing_path_produces_the_same_archive(self):
        self.add_varied_files()
        for level in (0, 3):
            archives = set()
            # Small limits send files through the paths meant for large ones.
            for small, copy, queued in ((1 << 22, 1 << 22, 1 << 29), (0, 700, 1 << 29),
                                        (1000, 64, 1), (1 << 22, 1 << 22, 1)):
                with self.subTest(level=level, small=small), \
                        patch.object(core, "SMALL_FILE_SIZE", small), \
                        patch.object(core, "COPY_CHUNK_SIZE", copy), \
                        patch.object(core, "MAX_QUEUED_BYTES", queued):
                    core.pack_folder(self.root / "dump", self.nup, compression_level=level)
                    archives.add(self.nup.read_bytes())
                    core.verify_nup(self.nup)
            self.assertEqual(len(archives), 1)
            entries = {f"{core._package_label(p)}/{e.rel}": e
                       for p in core._read_container(self.nup).packages
                       for e in p.entries if not e.is_dir}
            repeated = {entries[name].offset for name, data in self.files.items()
                        if data == b"same" * 900}
            self.assertEqual(len(repeated), 1)
            self.out = self.root / f"out{level}"
            core.extract_nup(self.nup, self.out)
            self.assertEqual(self.extracted(), self.files)

    def test_oversized_files_stay_raw_when_compressing(self):
        with patch.object(core, "MAX_ZSTD_FILE_SIZE", 300), patch.object(core, "SMALL_FILE_SIZE", 0):
            core.pack_folder(self.root / "dump", self.nup, compression_level=3)
        codecs = {e.rel: e.codec for e in core._read_container(self.nup).packages[1].entries
                  if not e.is_dir}
        self.assertEqual(codecs, {"exefs/main": 0, "program1/exefs/main": 0,
                                  "romfs/shared.bin": 0})
        core.verify_nup(self.nup)

    def test_failed_or_changed_source_leaves_the_archive_and_no_threads(self):
        before = self.nup.read_bytes()
        scan = core._make_build_packages
        changed = self.root / "dump/base/exefs/main"
        original = changed.read_bytes()

        def grow(*args):
            packages = scan(*args)
            changed.write_bytes(original + b"more")
            return packages

        def remove(*args):
            packages = scan(*args)
            changed.unlink()
            return packages

        def touch(*args):
            packages = scan(*args)
            changed.write_bytes(bytes(len(original)))
            status = changed.stat()
            os.utime(changed, ns=(status.st_atime_ns, status.st_mtime_ns + 10**9))
            return packages

        cases = ((grow, core.NupError), (touch, core.NupError), (remove, OSError))
        for small, level in ((0, 0), (0, 3), (1 << 22, 0), (1 << 22, 3)):
            for change, error in cases:
                changed.write_bytes(original)
                with self.subTest(small=small, level=level, change=change.__name__), \
                        patch.object(core, "SMALL_FILE_SIZE", small), \
                        patch.object(core, "_make_build_packages", change), \
                        self.assertRaises(error):
                    core.pack_folder(self.root / "dump", self.nup, compression_level=level)
                self.assertEqual(self.nup.read_bytes(), before)
                self.assertEqual({p.name for p in self.root.iterdir()}, {"dump", "test.nup"})
        self.assertFalse([t for t in threading.enumerate() if t.name.startswith("nup-")])


@unittest.skipUnless(os.name == "nt", "only Windows limits path lengths")
class LongPathTests(unittest.TestCase):
    """Runs with long path support off, as it is by default in Windows."""

    def setUp(self):
        temp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, "\\\\?\\" + temp)
        self.root = Path(temp)
        ntdll = ctypes.windll.ntdll
        ntdll.RtlGetCurrentPeb.restype = ctypes.c_void_p
        flags = ctypes.c_ubyte.from_address(ntdll.RtlGetCurrentPeb() + 3)
        self.addCleanup(setattr, flags, "value", flags.value)
        flags.value &= 0x7F  # IsLongPathAwareProcess
        folder = "/".join(["deep" * 20] * 4)
        self.files = {
            "base/exefs/main": b"program" * 50,
            f"base/romfs/{'n' * 240}": b"long name" * 50,
            f"base/romfs/{folder}/file.bin": b"long folder" * 50,
            f"updates/5/romfs/{folder}/file.bin": b"update" * 50,
        }
        for rel, data in self.files.items():
            path = self.long(self.root / "dump" / rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        too_long = self.root / "dump" / list(self.files)[2]
        self.assertFalse(too_long.exists(), "long path support is still on")

    @staticmethod
    def long(path):
        return Path("\\\\?\\" + str(path))

    def test_long_paths_survive_packing_and_extracting(self):
        # The archive and the extraction folder are beyond the limit too.
        folder = self.root / ("out" * 40) / ("put" * 40)
        self.long(folder).mkdir(parents=True)
        nup = folder / "game.nup"
        for level in (0, 3):
            with self.subTest(level=level):
                core.pack_folder(self.root / "dump", nup, compression_level=level)
                core.edit_metadata(nup, title="Edited")
                core.verify_nup(nup)
                info = core.inspect_nup(nup)
                self.assertEqual(info["path"], str(nup))
                self.assertEqual(info["packages"][0]["metadata"]["title"], "Edited")
                out = folder / f"level{level}"
                core.extract_nup(nup, out)
                root = self.long(out)
                self.assertEqual({p.relative_to(root).as_posix(): p.read_bytes()
                                  for p in root.rglob("*") if p.is_file()}, self.files)

    def test_long_control_files_are_detected(self):
        control = self.root / "dump/base/control" / ("c" * 120) / ("d" * 120)
        self.long(control).mkdir(parents=True)
        (self.long(control) / "control.nacp").write_bytes(nacp_bytes("Title", "Publisher", "1.0"))
        (self.long(control) / "icon_AmericanEnglish.dat").write_bytes(b"icon")
        found = core.inspect_folder(self.root / "dump")
        self.assertEqual(found["title"], "Title")
        self.assertEqual(found["icon_file"], str(control / "icon_AmericanEnglish.dat"))
        nup = self.root / "game.nup"
        core.pack_folder(self.root / "dump", nup, icon_path=found["icon_file"])
        self.assertEqual(core.inspect_nup(nup)["packages"][0]["icon_data"], b"icon")

    def test_messages_show_ordinary_paths(self):
        for call in (lambda: core.inspect_nup(self.root / "missing.nup"),
                     lambda: core.pack_folder(self.root / "dump", self.root / "x.nup",
                                              icon_path=str(self.root / "missing.png"))):
            with self.assertRaises((core.NupError, OSError)) as caught:
                call()
            self.assertIn("missing", core.error_text(caught.exception))
            self.assertNotIn("?", core.error_text(caught.exception))
        for shown in (r"C:\folder\file", r"\\server\share\file"):
            full = shown.replace("\\\\", "\\\\?\\UNC\\") if shown[0] == "\\" else "\\\\?\\" + shown
            self.assertEqual(core._shown(full), shown)
            self.assertEqual(core._shown(repr(full)), repr(shown))

    def test_extracting_to_a_missing_drive_fails(self):
        nup = self.root / "game.nup"
        core.pack_folder(self.root / "dump", nup)
        missing = next(f"{letter}:\\" for letter in "ZYXWVUTSRQPONMLKJIHGFEDB"
                       if not os.path.exists(f"{letter}:\\"))
        with self.assertRaises(core.NupError):
            core.extract_nup(nup, missing + "out")


class CoreTests(unittest.TestCase):
    def test_nacp_rank_preferences_and_depth(self):
        def rank(path: str) -> tuple[int, int, str]:
            result = core._nacp_rank(path)
            self.assertIsNotNone(result)
            assert result is not None
            return result

        paths = [
            "other/control.nacp",
            "control.nacp",
            "updates/65536/other/control.nacp",
            "romfs/control.nacp",
            "updates/65536/program1/control/control.nacp",
        ]
        self.assertEqual(sorted(paths, key=rank), list(reversed(paths)))
        self.assertLess(
            rank("control/control.nacp"),
            rank("updates/65536/program1/control/control.nacp"),
        )
        self.assertEqual(rank("a/b/c/d/e/control.nacp")[1], 6)
        self.assertIsNone(core._nacp_rank("a/b/c/d/e/f/control.nacp"))
        self.assertIsNone(core._nacp_rank("control/other.nacp"))
        self.assertLess(rank("program1/x/control.nacp"), rank("control.nacp"))

    def test_nested_packages_metadata_and_packing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            base = root / "base"
            (base / "exefs").mkdir(parents=True)
            (base / "exefs" / "main.npdm").write_bytes(
                b"ACI0" + bytes(12) + struct.pack("<Q", 0x0100123456789000)
            )
            update = root / "updates" / "65536"
            control = update / "program1" / "control"
            control.mkdir(parents=True)
            (control / "control.nacp").write_bytes(nacp_bytes("Update", "Publisher", "1.2"))
            (control / "icon_americanenglish.dat").write_bytes(b"icon")
            dlc = root / "dlc" / "0100123456789001" / "2" / "assets"
            dlc.mkdir(parents=True)
            (dlc / "file.bin").write_bytes(b"dlc")

            detected = core.inspect_folder(root)
            self.assertEqual(detected["title_id"], "0100123456789000")
            self.assertEqual((detected["title"], detected["publisher"],
                              detected["display_version"]), ("Update", "Publisher", "1.2"))
            self.assertEqual(detected["icon_file"], str(control / "icon_americanenglish.dat"))
            self.assertEqual((detected["package_kinds"], detected["update_version"]), ("0,1,2", "65536"))

            archive = root / "test.nup"
            core.pack_folder(root, archive)
            container = core._read_container(archive)
            self.assertEqual([(p.kind, p.version, p.title_id) for p in container.packages], [
                (0, 0, 0x0100123456789000),
                (1, 65536, 0x0100123456789000),
                (2, 2, 0x0100123456789001),
            ])
            self.assertIn("program1/control/control.nacp",
                          [entry.rel for entry in container.packages[1].entries])
            self.assertEqual(core._parse_metadata(container.packages[1].metadata)[3], b"icon")

    def test_nacp_missing_short_disappeared_and_empty_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "exefs").mkdir()
            (root / "romfs").mkdir()
            (root / "main.npdm").write_bytes(
                b"ACI0" + bytes(12) + struct.pack("<Q", 0x0100123456789000)
            )
            nacp = root / "romfs" / "control.nacp"
            for content in (None, b"short"):
                if content is not None:
                    nacp.write_bytes(content)
                detected = core.inspect_folder(root)
                self.assertEqual([detected[key] for key in
                                  ("title_id", "title", "publisher", "display_version", "icon_file")],
                                 ["", "", "", "", ""])
            stale = core.Entry("control.nacp", 0, False, "control.nacp",
                               source=root / "missing.nacp", size=0x3070)
            truncated = core.Entry("control.nacp", 0, False, "romfs/control.nacp",
                                   source=nacp, size=0x3070)
            self.assertIsNone(core._find_nacp([stale, truncated]))
            nacp.write_bytes(nacp_bytes(publisher="Publisher"))
            self.assertEqual(core.inspect_folder(root)["publisher"], "Publisher")

    def test_candidate_selection_depth_and_adjacent_icon(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "exefs").mkdir()
            preferred = root / "a" / "b" / "c" / "d" / "control"
            preferred.mkdir(parents=True)
            (preferred / "control.nacp").write_bytes(b"short")
            (root / "control.nacp").write_bytes(nacp_bytes("Root"))
            (root / "icon_other.dat").write_bytes(b"root icon")
            (preferred / "icon_americanenglish.dat").write_bytes(b"preferred icon")
            detected = core.inspect_folder(root)
            self.assertEqual(detected["title"], "Root")
            self.assertEqual(detected["icon_file"], str(root / "icon_other.dat"))

            (preferred / "control.nacp").write_bytes(nacp_bytes("Six components"))
            detected = core.inspect_folder(root)
            self.assertEqual(detected["title"], "Six components")
            self.assertEqual(detected["icon_file"], str(preferred / "icon_americanenglish.dat"))
            too_deep = root / "a" / "b" / "c" / "d" / "e" / "control"
            too_deep.mkdir(parents=True)
            (too_deep / "control.nacp").write_bytes(nacp_bytes("Too deep"))
            (preferred / "control.nacp").unlink()
            self.assertEqual(core.inspect_folder(root)["title"], "Root")

    def test_metadata_crawl_prunes_assets_but_packing_keeps_them(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            assets = root / "romfs" / "textures" / "large"
            assets.mkdir(parents=True)
            (assets / "file.bin").write_bytes(b"asset")
            scanned = []
            scandir = os.scandir

            def record_scandir(path):
                scanned.append(Path(path))
                return scandir(path)

            with patch.object(core.os, "scandir", side_effect=record_scandir):
                self.assertEqual(core.inspect_folder(root)["title"], "")
            self.assertNotIn(assets.parent, scanned)
            archive = root.parent / (root.name + ".nup")
            try:
                core.pack_folder(root, archive)
                package = core._read_container(archive).packages[0]
                self.assertIn("romfs/textures/large/file.bin",
                              [entry.rel for entry in package.entries])
            finally:
                archive.unlink(missing_ok=True)

    def test_romfs_control_directory_is_not_pruned(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            control = root / "romfs" / "control"
            control.mkdir(parents=True)
            (control / "control.nacp").write_bytes(nacp_bytes("Nested"))
            self.assertEqual(core.inspect_folder(root)["title"], "Nested")

    def test_metadata_edit_preserves_deduplicated_file_storage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "base"
            romfs = package / "romfs"
            romfs.mkdir(parents=True)
            content = bytes(range(256)) * 256
            (romfs / "first.bin").write_bytes(content)
            (romfs / "second.bin").write_bytes(content)
            archive = root / "test.nup"

            core.pack_folder(package, archive, title="A")
            packed_size = archive.stat().st_size
            core.edit_metadata(archive, title="B")

            edited = core._read_container(archive)
            file_entries = [
                entry for entry in edited.packages[0].entries if not entry.is_dir
            ]
            self.assertEqual(len(file_entries), 2)
            self.assertEqual(file_entries[0].offset, file_entries[1].offset)
            self.assertEqual(archive.stat().st_size, packed_size)


if __name__ == "__main__":
    unittest.main()
