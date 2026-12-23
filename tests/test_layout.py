import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from nupstudio import core
from nupstudio.layout import LayoutError, ensure_no_legacy_overwrite, resolve_layout
from test_core import nacp_bytes


def touch(root: Path, rel: str, data: bytes = b"x") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def cross_gen(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "base/control/control.nacp", nacp_bytes("Legacy", "Pub", "1.0"))
        touch(self.root, "updates/5/exefs/main")
        touch(self.root, "updates/5/program1/exefs/main")
        touch(self.root, "updates/5/program1/control/Acd_1/control.nacp",
              nacp_bytes("Native", "NPub", "2.0"))
        touch(self.root, "dlc/0100000000001001/romfs/a.bin")

    def test_priority_order(self):
        touch(self.root, "exefs/main")
        self.assertEqual(resolve_layout(self.root).kind, "root")
        touch(self.root, "base/exefs/main")
        self.assertEqual(resolve_layout(self.root).kind, "legacy_base")
        touch(self.root, "updates/3/exefs/main")
        self.assertEqual(resolve_layout(self.root).kind, "legacy_update")
        touch(self.root, "updates/2/program1/exefs/main")
        layout = resolve_layout(self.root)
        self.assertEqual((layout.kind, layout.version), ("native", 2))

    def test_native_metadata_and_dlc(self):
        self.cross_gen()
        layout = resolve_layout(self.root)
        self.assertTrue(layout.is_native)
        self.assertEqual(layout.metadata_dir.name, "Acd_1")
        self.assertEqual([d.name for d in layout.dlc_dirs], ["0100000000001001"])
        info = core.inspect_folder(self.root)
        self.assertEqual(info["title"], "Native")

    def test_legacy_update_metadata_fallback(self):
        touch(self.root, "base/control/control.nacp", nacp_bytes("Base", "P", "1"))
        touch(self.root, "updates/1/exefs/main")
        layout = resolve_layout(self.root)
        self.assertEqual(layout.metadata_dir, self.root / "base" / "control")

    def test_native_falls_back_per_field_in_inspection_and_pack(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "base/control/control.nacp", nacp_bytes("Base", "Base publisher", "1"))
        touch(self.root, "updates/5/program1/exefs/main")
        touch(self.root, "updates/5/program1/control/Acd_1/control.nacp",
              nacp_bytes("Native", "", ""))
        touch(self.root, "updates/5/program1/control/control.nacp",
              nacp_bytes("Other title", "Native publisher", ""))
        touch(self.root, "updates/5/control/Acd_1/control.nacp",
              nacp_bytes("Legacy update", "Other publisher", "2"))
        touch(self.root, "updates/5/control/Acd_1/icon_AmericanEnglish.dat", b"legacy icon")
        touch(self.root, "dlc/0100000000001001/control/control.nacp",
              nacp_bytes("DLC", "DLC publisher", "9"))

        info = core.inspect_folder(self.root)
        self.assertEqual((info["title"], info["publisher"], info["display_version"]),
                         ("Native", "Native publisher", "2"))
        self.assertEqual(Path(info["icon_file"]),
                         self.root / "updates/5/control/Acd_1/icon_AmericanEnglish.dat")
        archive = self.root.parent / (self.root.name + ".nup")
        self.addCleanup(archive.unlink, missing_ok=True)
        core.pack_folder(self.root, archive)
        update = next(p for p in core._read_container(archive).packages if p.kind == 1)
        values = core._metadata_values(update.metadata)
        self.assertEqual((values["title"], values["publisher"], values["version"]),
                         ("Native", "Native publisher", "2"))
        self.assertEqual(core._parse_metadata(update.metadata)[3], b"legacy icon")

    def test_missing_native_metadata_uses_legacy_not_dlc(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "base/control/control.nacp", nacp_bytes("Base", "Base publisher", "1"))
        touch(self.root, "updates/5/program1/exefs/main")
        touch(self.root, "updates/5/control/control.nacp", nacp_bytes("Update", "", "2"))
        touch(self.root, "dlc/0100000000001001/control/control.nacp",
              nacp_bytes("DLC", "DLC publisher", "9"))
        info = core.inspect_folder(self.root)
        self.assertEqual((info["title"], info["publisher"], info["display_version"]),
                         ("Update", "Base publisher", "2"))

    def test_native_values_and_icon_win_and_pack_overrides_remain(self):
        self.cross_gen()
        touch(self.root, "updates/5/program1/control/Acd_1/icon_AmericanEnglish.dat", b"native")
        touch(self.root, "updates/5/control/control.nacp", nacp_bytes("Legacy", "Old", "9"))
        touch(self.root, "updates/5/control/icon_AmericanEnglish.dat", b"legacy")
        info = core.inspect_folder(self.root)
        self.assertEqual((info["title"], info["publisher"], info["display_version"]),
                         ("Native", "NPub", "2.0"))
        self.assertEqual(Path(info["icon_file"]).read_bytes(), b"native")
        update = next(p for p in core._make_build_packages(
            self.root, title="Manual", display_version="3") if p.kind == 1)
        fields = core._metadata_values(update.metadata)
        self.assertEqual((fields["title"], fields["publisher"], fields["version"]),
                         ("Manual", "NPub", "3"))
        self.assertEqual(core._parse_metadata(update.metadata)[3], b"native")

    def test_legacy_update_unreadable_version_falls_back_to_base(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "base/control/control.nacp", nacp_bytes("Base", "Publisher", "1"))
        touch(self.root, "updates/5/exefs/main")
        invalid = bytearray(nacp_bytes("Update", "", ""))
        invalid[0x3060:0x3062] = b"\xff\x01"
        touch(self.root, "updates/5/control/Acd_1/control.nacp", bytes(invalid))
        touch(self.root, "updates/5/control/control.nacp", b"short")
        info = core.inspect_folder(self.root)
        self.assertEqual((info["title"], info["publisher"], info["display_version"]),
                         ("Update", "Publisher", "1"))
        update = next(p for p in core._make_build_packages(self.root) if p.kind == 1)
        values = core._metadata_values(update.metadata)
        self.assertEqual((values["title"], values["publisher"], values["version"]),
                         ("Update", "Publisher", "1"))

    def test_missing_metadata_does_not_fall_back_to_dlc(self):
        touch(self.root, "updates/5/program1/exefs/main")
        touch(self.root, "dlc/0100000000001001/control/control.nacp",
              nacp_bytes("DLC", "DLC publisher", "9"))
        info = core.inspect_folder(self.root)
        self.assertEqual((info["title"], info["publisher"], info["display_version"]),
                         ("", "", ""))
        update = next(p for p in core._make_build_packages(self.root) if p.kind == 1)
        self.assertNotIn(2, core._parse_metadata(update.metadata))

    def test_legacy_control_not_packed_with_native(self):
        self.cross_gen()
        packages = core._make_build_packages(self.root)
        update = next(p for p in packages if p.kind == 1)
        rels = {e.rel for e in update.entries}
        self.assertIn("program1/exefs/main", rels)
        # The legacy program stays: it is what an ExecuteProgram into program index 0 boots.
        self.assertIn("exefs/main", rels)
        self.assertFalse(any(r.split("/")[0] == "control" for r in rels))
        self.assertEqual(sum(p.kind == 2 for p in packages), 1)
        ensure_no_legacy_overwrite(packages)

    def test_update_boots_program1_and_keeps_its_title_next_to_the_legacy_program(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "base/exefs/main.npdm", npdm(0x0100000000001000))
        touch(self.root, "updates/5/exefs/legacy.bin")
        touch(self.root, "updates/5/exefs/main.npdm", npdm(0x0100000000001000))
        touch(self.root, "updates/5/program1/exefs/native.bin")
        touch(self.root, "updates/5/program1/exefs/main.npdm", npdm(0x0400000000001001))
        archive = self.root.parent / (self.root.name + ".nup")
        self.addCleanup(archive.unlink, missing_ok=True)
        core.pack_folder(self.root, archive)

        toc = read_toc(archive)
        update = next(p for p in toc.packages if p[1] == 1)
        self.assertEqual(update[0], 0x0400000000001001)
        self.assertEqual(toc.files_below(update[3]), {"native.bin", "main.npdm"})

    def test_native_program1_exefs_is_recorded_in_the_container(self):
        self.cross_gen()
        archive = self.root / "out.nup"
        core.pack_folder(self.root, archive)
        data = archive.read_bytes()
        package_count = struct.unpack_from("<I", data, 72)[0]
        toc_offset = struct.unpack_from("<Q", data, 8)[0]
        records = [struct.unpack_from("<QIIIIBB", data, toc_offset + 48 + i * 64)
                   for i in range(package_count)]
        update = next(r for r in records if r[5] == 1)
        base = next(r for r in records if r[5] == 0)
        self.assertNotEqual(base[2], 0xFFFFFFFF)  # legacy base keeps its own exefs
        self.assertNotEqual(update[2], 0xFFFFFFFF)  # update boots program1/exefs

    def test_encrypted_title_fields_are_ignored(self):
        data = bytearray(nacp_bytes("x", "y", "1.2.1"))
        data[0:0x300] = bytes([0x2A, 0x01, 0xED, 0xD6, 0x41, 0x4A, 0xC3, 0x40]) * 96
        fields = core._decode_nacp(bytes(data))
        self.assertNotIn("title", fields)
        self.assertEqual(fields["version"], "1.2.1")

    def test_overwrite_block(self):
        entry = SimpleNamespace(
            is_dir=False, rel="program1/exefs/main",
            source=self.root / "base" / "exefs" / "main",
        )
        with self.assertRaises(LayoutError):
            ensure_no_legacy_overwrite([SimpleNamespace(entries=[entry])])

    def test_nested_upgrade_pack_romfs_is_recorded(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "base/romfs/base.bin")
        touch(self.root, "updates/5/romfs/System/AddressTable")
        touch(self.root, "updates/5/program1/exefs/main")
        touch(self.root, "updates/5/program1/romfs/System/RegionLangMask.txt")
        pack = "dlc/0100000000001001/0"
        touch(self.root, f"{pack}/base/program/0/romfs/old.bin")
        touch(self.root, f"{pack}/updates/2/program/0/romfs/stale.bin")
        touch(self.root, f"{pack}/updates/10/program/0/romfs/System/heap.byml")
        touch(self.root, f"{pack}/updates/notes/program/0/romfs/ignored.bin")
        touch(self.root, "dlc/0100000000001002/0/base/program/0/romfs/only.bin")
        touch(self.root, "dlc/0100000000001003/0/romfs/flat.bin")
        archive = self.root.parent / (self.root.name + ".nup")
        self.addCleanup(archive.unlink, missing_ok=True)
        core.pack_folder(self.root, archive)

        toc = read_toc(archive)
        romfs = {title_id: toc.files_below(pointer) for title_id, kind, pointer, _ in toc.packages
                 if kind == 2}
        self.assertEqual(romfs[0x0100000000001001], {"System/heap.byml"})
        self.assertEqual(romfs[0x0100000000001002], {"only.bin"})
        self.assertEqual(romfs[0x0100000000001003], {"flat.bin"})
        # The edition update keeps its legacy RomFS: loaders serve it as program 0 and find
        # program1/romfs next to program1/exefs themselves.
        update = next(pointer for _, kind, pointer, _ in toc.packages if kind == 1)
        self.assertIn("System/AddressTable", toc.files_below(update))

    def pack(self) -> Path:
        archive = self.root.parent / (self.root.name + ".nup")
        self.addCleanup(archive.unlink, missing_ok=True)
        core.pack_folder(self.root, archive)
        return archive

    def test_native_update_metadata_describes_program1(self):
        for folder, title_id, build in (("exefs", 0x0100000000001000, b"L"),
                                        ("program1/exefs", 0x0400000000001001, b"N")):
            touch(self.root, f"updates/5/{folder}/main.npdm", npdm(title_id))
            touch(self.root, f"updates/5/{folder}/main", b"NSO0" + bytes(0x3C) + build * 0x20)
        update, = core._read_container(self.pack()).packages
        fields = core._parse_metadata(update.metadata)
        self.assertEqual(fields[1], npdm(0x0400000000001001))
        self.assertEqual(fields[7], b"N" * 0x20)

    def test_multi_program_base_uses_its_root_program(self):
        touch(self.root, "base/exefs/main.npdm", npdm(0x0100000000001000))
        touch(self.root, "base/exefs/first.bin")
        touch(self.root, "base/program1/exefs/main.npdm", npdm(0x0100000000001001))
        touch(self.root, "base/program1/romfs/second.bin")
        touch(self.root, "updates/5/exefs/main")
        toc = read_toc(self.pack())
        self.assertEqual([p[0] for p in toc.packages], [0x0100000000001000] * 2)
        self.assertEqual(toc.files_below(toc.packages[0][3]), {"main.npdm", "first.bin"})
        self.assertEqual(toc.packages[0][2], 0xFFFFFFFF)

    def test_empty_program1_exefs_falls_back_to_the_legacy_program(self):
        touch(self.root, "updates/5/exefs/main")
        touch(self.root, "updates/5/control/control.nacp", nacp_bytes("Legacy", "Pub", "1"))
        (self.root / "updates/5/program1/exefs").mkdir(parents=True)
        self.assertEqual(resolve_layout(self.root).kind, "legacy_update")
        archive = self.pack()
        toc = read_toc(archive)
        self.assertEqual(toc.files_below(toc.packages[0][3]), {"main"})
        update, = core._read_container(archive).packages
        self.assertIn("control/control.nacp", {e.rel for e in update.entries})

    def test_empty_patch_romfs_falls_back_to_the_next_populated_one(self):
        pack = "dlc/0100000000001001/0"
        touch(self.root, f"{pack}/base/program/0/romfs/base.bin")
        (self.root / pack / "updates/3/program/0/romfs/empty").mkdir(parents=True)
        toc = read_toc(self.pack())
        self.assertEqual(toc.files_below(toc.packages[0][2]), {"base.bin"})
        touch(self.root, f"{pack}/updates/2/program/0/romfs/patch.bin")
        toc = read_toc(self.pack())
        self.assertEqual(toc.files_below(toc.packages[0][2]), {"patch.bin"})

    def test_metadata_edit_keeps_the_recorded_pointers(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "updates/5/exefs/legacy.bin")
        touch(self.root, "updates/5/romfs/a/legacy.dat")
        touch(self.root, "updates/5/program1/exefs/native.bin")
        touch(self.root, "updates/5/program1/romfs/b/native.dat")
        packages = core._make_build_packages(self.root)
        ids = {e.rel: e.dir_id for e in packages[1].entries if e.is_dir}
        # A container from another tool may point anywhere in the package, or nowhere.
        for pointers, exefs, romfs in (
            ((ids["exefs"], ids["program1/romfs"]), {"legacy.bin"}, {"b/native.dat"}),
            ((ids["program1/exefs"], None), {"native.bin"}, set()),
        ):
            packages[1].pointers = pointers
            archive = self.root.parent / (self.root.name + ".nup")
            self.addCleanup(archive.unlink, missing_ok=True)
            with tempfile.TemporaryDirectory() as stage:
                core._prepare_entries(packages, 0, None, Path(stage))
                core._write_container(packages, archive)
            core.edit_metadata(archive, title="Renamed", package_index=1)
            toc = read_toc(archive)
            self.assertEqual(toc.files_below(toc.packages[1][3]), exefs)
            self.assertEqual(toc.files_below(toc.packages[1][2]), romfs)

    def test_update_folder_opened_directly_uses_its_native_title_and_metadata(self):
        touch(self.root, "updates/5/exefs/main.npdm", npdm(0x0100000000001000))
        touch(self.root, "updates/5/control/control.nacp", nacp_bytes("Legacy", "Legacy pub", "1"))
        touch(self.root, "updates/5/program1/exefs/main.npdm", npdm(0x0400000000001001))
        touch(self.root, "updates/5/program1/control/Acd_1/control.nacp",
              nacp_bytes("Native", "", "2"))
        folder = self.root / "updates/5"
        info = core.inspect_folder(folder)
        self.assertEqual(info["title_id"], "0400000000001001")
        self.assertEqual((info["title"], info["publisher"], info["display_version"]),
                         ("Native", "Legacy pub", "2"))
        package, = core._make_build_packages(folder)
        values = core._metadata_values(package.metadata)
        self.assertEqual(package.title_id, 0x0400000000001001)
        self.assertEqual((values["title"], values["publisher"], values["version"]),
                         ("Native", "Legacy pub", "2"))
        self.assertFalse(any(e.rel.startswith("control") for e in package.entries))

    def test_multi_program_base_keeps_its_control_folder(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "base/program1/exefs/main")
        touch(self.root, "base/control/control.nacp", nacp_bytes("Collection", "Pub", "1"))
        package, = core._make_build_packages(self.root)
        self.assertIn("control/control.nacp", {e.rel for e in package.entries})
        self.assertEqual(core._metadata_values(package.metadata)["title"], "Collection")

    def test_version_overrides_apply_or_are_refused(self):
        touch(self.root, "base/exefs/main")
        touch(self.root, "updates/5/exefs/main")
        touch(self.root, "dlc/0100000000001001/3/romfs/a")
        packages = core._make_build_packages(self.root, base_version="2", update_version="77")
        self.assertEqual([p.version for p in packages], [2, 77, 3])
        touch(self.root, "updates/6/exefs/main")
        with self.assertRaisesRegex(core.NupError, "exactly one update"):
            core._make_build_packages(self.root, update_version="77")
        with self.assertRaisesRegex(core.NupError, "no base package"):
            core._make_build_packages(self.root / "updates/5", base_version="1")
        dlc, = core._make_build_packages(self.root / "dlc/0100000000001001/3", update_version="8")
        self.assertEqual(dlc.version, 8)

    def test_out_of_range_version_folder_is_reported(self):
        touch(self.root, "updates/4294967296/exefs/main")
        for action in (core.inspect_folder, core._make_build_packages):
            for folder in (self.root, self.root / "updates/4294967296"):
                with self.assertRaisesRegex(core.NupError, "out of range"):
                    action(folder)

    def test_output_inside_the_package_is_not_packed_into_itself(self):
        touch(self.root, "exefs/main")
        touch(self.root, "other.nup", b"NUP\x01 kept")
        archive = self.root / "out.nup"
        touch(self.root, "out.nup.nupstudio.tmp")
        for _ in range(2):
            core.pack_folder(self.root, archive)
            package, = core._read_container(archive).packages
            self.assertEqual({e.rel for e in package.entries if not e.is_dir},
                             {"exefs/main", "other.nup"})
        with self.assertRaisesRegex(core.NupError, "overwrite a file being packed"):
            core.pack_folder(self.root, self.root / "exefs/main")
        self.assertEqual((self.root / "exefs/main").read_bytes(), b"x")


def read_toc(archive: Path) -> SimpleNamespace:
    data = archive.read_bytes()
    toc_offset, toc_size = struct.unpack_from("<QQ", data, 8)
    toc = data[toc_offset:toc_offset + toc_size]
    _, package_count, dir_count, file_count, pool_offset, _ = struct.unpack_from("<IIQQQQ", toc, 0)
    package_at = 48
    dir_at = package_at + package_count * 64
    file_at = dir_at + dir_count * 24
    children_at = file_at + file_count * 80

    def name(at: int) -> str:
        offset, length = struct.unpack_from("<II", toc, at)
        return toc[pool_offset + offset:pool_offset + offset + length].decode()

    def files_below(directory: int, prefix: str = "") -> set[str]:
        if directory == 0xFFFFFFFF:
            return set()
        _, _, first, count = struct.unpack_from("<IIII", toc, dir_at + directory * 24)
        found: set[str] = set()
        for slot in range(first, first + count):
            child = struct.unpack_from("<I", toc, children_at + slot * 4)[0]
            if child < dir_count:
                found |= files_below(child, f"{prefix}{name(dir_at + child * 24)}/")
            else:
                found.add(prefix + name(file_at + (child - dir_count) * 80))
        return found

    packages = []
    for index in range(package_count):
        at = package_at + index * 64
        title_id, _, exefs, romfs, _ = struct.unpack_from("<QIIII", toc, at)
        packages.append((title_id, toc[at + 24], romfs, exefs))
    return SimpleNamespace(packages=packages, files_below=files_below)


def npdm(title_id: int) -> bytes:
    data = bytearray(0x100)
    data[0x80:0x84] = b"ACI0"
    struct.pack_into("<Q", data, 0x90, title_id)
    return bytes(data)


if __name__ == "__main__":
    unittest.main()
