from __future__ import annotations

import ctypes
import hashlib
import io
import os
import re
import struct
import sys
import tempfile
import threading
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator

import zstandard

if os.name != "nt":
    import fcntl

from .layout import (
    EditionLayout,
    LayoutError,
    child_folder,
    ensure_no_legacy_overwrite,
    legacy_exclusions,
    metadata_directories,
    resolve_layout,
)

HEADER_SIZE = 128
PACKAGE_SIZE = 64
DIRECTORY_SIZE = 24
FILE_SIZE = 80
MAX_ZSTD_FILE_SIZE = 256 * 1024 * 1024
SMALL_FILE_SIZE = 4 * 1024 * 1024
COPY_CHUNK_SIZE = 4 * 1024 * 1024
COMPRESS_STEP = 256 * 1024  # small, so that high levels stay responsive to cancelling
MAX_QUEUED_BYTES = 512 * 1024 * 1024
# Containers worth not copying again get room for metadata to grow, so edits can be made in place.
RESERVE_THRESHOLD = 64 * 1024 * 1024
METADATA_RESERVE = 256 * 1024
TLV_NAMES = {3: "icon", 4: "version", 5: "title", 6: "publisher"}
Progress = Callable[[int, str], None]


class NupError(Exception):
    """Raised when a NUP operation cannot be completed safely."""


class OperationCancelled(NupError):
    """Raised by a progress callback to stop the operation; unfinished output is removed."""


def _full_path(path: str | Path) -> Path:
    """Resolve a path so that it, and paths built from it, can have any length.

    Windows otherwise limits paths to about 260 characters, and reports longer ones as missing.
    """
    full = os.path.abspath(path)
    if os.name == "nt" and not full.startswith(("\\\\?\\", "\\\\.\\")):
        full = ("\\\\?\\UNC\\" + full[2:]) if full.startswith("\\\\") else "\\\\?\\" + full
    return Path(full).resolve()


def _shown(text: object) -> str:
    """Return a path, or a message holding paths, without the prefix that _full_path adds."""
    result = str(text)
    if os.name == "nt":
        for slash in ("\\\\", "\\"):  # messages can hold escaped paths
            prefix = f"{slash * 2}?{slash}"
            result = result.replace(f"{prefix}UNC{slash}", slash * 2).replace(prefix, "")
    return result


def error_text(exc: BaseException) -> str:
    """Return an error message for display."""
    if isinstance(exc, MemoryError):
        return "The computer ran out of memory. Close other programs or use a lower compression level."
    return _shown(exc) or type(exc).__name__


@dataclass
class Entry:
    name: str
    parent: int
    is_dir: bool
    rel: str
    source: Path | None = None
    size: int = 0
    stored: int = 0
    offset: int = 0
    digest: bytes = b""
    codec: int = 0
    dir_id: int = -1
    source_offset: int = 0
    modified: int | None = None  # of the source file, when it was scanned


@dataclass
class Package:
    title_id: int = 0
    version: int = 0
    kind: int = 0
    flags: int = 0
    entries: list[Entry] = field(default_factory=list)
    metadata: bytes = b""
    root_dir: int = 0
    meta_offset: int = 0
    # Local exefs/romfs directory ids read from an existing container (None: not set, -1: outside
    # the package tree). Left as None when packing a folder, so they are inferred from the layout.
    pointers: tuple[int | None, int | None] | None = None


@dataclass
class Container:
    path: Path
    packages: list[Package]
    file_size: int
    blob_offset: int = 0
    header: bytes = b""


def _progress(callback: Progress | None, percent: int, message: str) -> None:
    if callback:
        callback(max(0, min(percent, 100)), message)


def _align(value: int, boundary: int) -> int:
    return (value + boundary - 1) & ~(boundary - 1)


def _tlv(kind: int, value: bytes) -> bytes:
    if len(value) > 0xFFFFFFFF:
        raise NupError("A metadata field is too large.")
    return struct.pack("<HHI", kind, 0, len(value)) + value


def _parse_metadata(data: bytes) -> dict[int, bytes]:
    fields: dict[int, bytes] = {}
    offset = 0
    while offset < len(data):
        if len(data) - offset < 8:
            raise NupError("Package metadata contains a truncated field header.")
        kind, reserved, size = struct.unpack_from("<HHI", data, offset)
        offset += 8
        if reserved or size > len(data) - offset:
            raise NupError("Package metadata contains an invalid field.")
        value = data[offset : offset + size]
        offset += size
        fields[kind] = value
    return fields


def _metadata_values(data: bytes) -> dict[str, str | bool]:
    fields = _parse_metadata(data)
    values: dict[str, str | bool] = {"has_icon": 3 in fields}
    for kind, name in TLV_NAMES.items():
        if kind in fields and kind != 3:
            values[name] = fields[kind].decode("utf-8", errors="replace")
    if 2 in fields:
        nacp = _decode_nacp(fields[2])
        for key in ("title", "publisher", "version"):
            if not values.get(key) and nacp.get(key):
                values[key] = nacp[key]
    return values


def _decode_nacp(data: bytes) -> dict[str, str]:
    result: dict[str, str] = {}

    def decode_field(value: bytes) -> str:
        raw = value.split(b"\0", 1)[0]
        try:
            text = raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            return ""  # encrypted/corrupt text (e.g. Switch 2 control data) is not a real string
        if any(not char.isprintable() for char in text):
            return ""
        return text

    for offset in range(0, min(len(data), 16 * 0x300), 0x300):
        title = decode_field(data[offset : offset + 0x200])
        publisher = decode_field(data[offset + 0x200 : offset + 0x300])
        if title and not result.get("title"):
            result["title"] = title
        if publisher and not result.get("publisher"):
            result["publisher"] = publisher
        if result.get("title") and result.get("publisher"):
            break
    if len(data) >= 0x3070:
        result["version"] = decode_field(data[0x3060:0x3070])
    return result


def _make_metadata(
    *,
    title: str | None = None,
    publisher: str | None = None,
    version: str | None = None,
    icon_path: Path | None = None,
    source_name: str | None = None,
    dump_files: Iterable[Entry] = (),
    selected_nacp: Entry | None = None,
    package_kind: int = 0,
) -> bytes:
    additions: list[tuple[int, bytes]] = []
    for kind, value in ((5, title), (6, publisher), (4, version)):
        if value:
            additions.append((kind, value.encode("utf-8")))
    if icon_path:
        try:
            icon_data = icon_path.read_bytes()
        except OSError as exc:
            raise NupError(f"Cannot read icon file: {exc}") from exc
        if len(icon_data) > 64 * 1024 * 1024:
            raise NupError("Icon files larger than 64 MiB are not supported.")
        additions.append((3, icon_data))

    dump_files = list(dump_files)
    program = _boot_program(dump_files, package_kind)
    found_npdm = False
    found_build_id = False
    nacp_entry = selected_nacp
    if nacp_entry and nacp_entry.source:
        if nacp_entry.size > 64 * 1024 * 1024:
            raise NupError("NACP metadata larger than 64 MiB is not supported.")
        try:
            additions.append((2, nacp_entry.source.read_bytes()))
        except OSError as exc:
            raise NupError(f"Cannot read NACP file {nacp_entry.source}: {exc}") from exc
    for entry in dump_files:
        if entry.is_dir or not entry.source:
            continue
        key = entry.rel.casefold()
        if key in (f"{program}/main.npdm", "main.npdm") and not found_npdm:
            if entry.size > 64 * 1024 * 1024:
                raise NupError("NPDM metadata larger than 64 MiB is not supported.")
            additions.append((1, entry.source.read_bytes()))
            found_npdm = True
        elif key in (f"{program}/main", "main") and not found_build_id and entry.size >= 0x60:
            with entry.source.open("rb") as source:
                header = source.read(0x60)
            if header[:4] == b"NSO0" or header[0x10:0x14] == b"NRO0":
                additions.append((7, header[0x40:0x60]))
                found_build_id = True
    if source_name:
        additions.append((8, source_name.encode("utf-8")))
    metadata = b"".join(_tlv(kind, value) for kind, value in additions)
    if len(metadata) > 64 * 1024 * 1024:
        raise NupError("Combined package metadata larger than 64 MiB is not supported.")
    return metadata


def _parse_uint(text: str, *, base: int = 10, limit: int = 0xFFFFFFFF) -> int:
    try:
        value = int(text, 16 if base == 0 and text.lower().startswith("0x") else
                    10 if base == 0 else base)
    except ValueError as exc:
        raise NupError("Enter a valid numeric value.") from exc
    if value < 0 or value > limit:
        raise NupError("Numeric value is outside the supported range.")
    return value


# Folders inside a package that can be selected on their own and still belong to it.
_INNER_FOLDERS = ("program1", "program", "base", "0")


def _classify_package(path: Path) -> tuple[int, int, int]:
    """Return the kind, DLC title ID, and version that a package folder's own location gives it.

    Folders further up say where the dump is kept, not what it is.
    """
    parts = [part.casefold() for part in path.parts]
    while parts:
        if len(parts) >= 2 and parts[-2] == "updates" and parts[-1].isdecimal():
            return 1, 0, int(parts[-1])
        if (len(parts) >= 3 and parts[-3] == "dlc" and parts[-1].isdecimal()
                and re.fullmatch(r"[0-9a-f]{16}", parts[-2])):
            return 2, int(parts[-2], 16), int(parts[-1])
        if len(parts) >= 2 and parts[-2] == "dlc" and re.fullmatch(r"[0-9a-f]{16}", parts[-1]):
            return 2, int(parts[-1], 16), 0
        if parts[-1] not in _INNER_FOLDERS:
            break
        parts.pop()
    return 0, 0, 0


def _safe_iterdir(path: Path) -> list[Path]:
    try:
        return list(path.iterdir())
    except OSError:
        return []


def _is_package(path: Path) -> bool:
    parts = path.parts
    update_root = (
        len(parts) >= 2 and parts[-2].casefold() == "updates"
        and parts[-1].isdecimal()
    )
    dlc_root = (
        len(parts) >= 3 and parts[-3].casefold() == "dlc"
        and re.fullmatch(r"[0-9a-fA-F]{16}", parts[-2]) is not None
        and parts[-1].isdecimal()
    )
    # Unversioned root-level dlc/<title_id>/ blocks are retained as DLC packages.
    dlc_unversioned = (
        len(parts) >= 2 and parts[-2].casefold() == "dlc"
        and re.fullmatch(r"[0-9a-fA-F]{16}", parts[-1]) is not None
        and not any(c.is_dir() and c.name.isdecimal() for c in _safe_iterdir(path))
    )
    # A base may hold nothing but numbered programs, which must stay in their own folders.
    programs = [path] if path.name.casefold() != "base" else [path, *(
        child for child in _safe_iterdir(path)
        if re.fullmatch(r"program[0-9]+", child.name.casefold())
    )]
    return update_root or dlc_root or dlc_unversioned or any(
        (program / name).is_dir() for program in programs for name in ("exefs", "romfs")
    )


def _has_packable_files(path: Path) -> bool:
    pending = [path]
    while pending:
        current = pending.pop()
        try:
            children = current.iterdir()
            for child in children:
                if child.name.casefold() == ".listing" or child.is_symlink():
                    continue
                if child.is_file():
                    return True
                if child.is_dir():
                    pending.append(child)
        except OSError as exc:
            raise NupError(f"Cannot inspect package folder {current}: {exc}") from exc
    return False


def _excluded_names(root: Path) -> frozenset[str]:
    """Top-level folders left out of a package; only updates have a legacy layer to drop."""
    return legacy_exclusions(root) if _classify_package(root)[0] == 1 else frozenset()


def _checked_versions(roots: list[Path]) -> list[Path]:
    for root in roots:
        version = _classify_package(root)[2]
        if version > 0xFFFFFFFF:
            raise NupError(
                f"Version folder {root} is out of range: {version}. "
                "Versions must be between 0 and 4,294,967,295."
            )
    return roots


def _find_packages(
    source: Path,
    *,
    require_packable_files: bool = True,
    scanned_entries: dict[Path, list[Entry]] | None = None,
    output: Path | None = None,
    progress: Progress | None = None,
) -> list[Path]:
    def is_packable(path: Path) -> bool:
        if not require_packable_files:
            return True
        if scanned_entries is None:
            return _has_packable_files(path)
        entries = _scan_package(path, 0, skip_top=_excluded_names(path), output=output,
                                progress=progress)
        if any(not entry.is_dir for entry in entries):
            scanned_entries[path] = entries
            return True
        return False

    if not source.is_dir():
        raise NupError("Select an existing package folder or dump root.")
    if _is_package(source) and is_packable(source):
        return _checked_versions([source])
    found: list[Path] = []
    pending = [(source, 0)]
    while pending:
        current, depth = pending.pop()
        if depth > 64:
            raise NupError("Package discovery exceeded the maximum folder depth.")
        try:
            children = sorted(current.iterdir(), key=lambda item: item.name.encode("utf-8"))
        except OSError as exc:
            raise NupError(f"Cannot read folder {current}: {exc}") from exc
        for child in children:
            if child.name.casefold() == ".listing" or child.is_symlink() or not child.is_dir():
                continue
            if _is_package(child):
                if is_packable(child):
                    found.append(child)
            else:
                pending.append((child, depth + 1))
    found = list(dict.fromkeys(found))  # one entry per workspace folder
    found.sort(key=lambda path: (
        _classify_package(path)[0],
        _classify_package(path)[2],
        _classify_package(path)[1],
        path.as_posix().casefold(),
    ))
    if not found:
        raise NupError("No package folders containing exefs/ or romfs/ were found.")
    base_packages = [path for path in found if _classify_package(path)[0] == 0]
    if len(base_packages) > 1:
        base_paths = "\n  • ".join(p.relative_to(source).as_posix() for p in base_packages)
        raise NupError(f"A NUP container can contain at most one base package, but found {len(base_packages)}:\n  • {base_paths}")
    return _checked_versions(found)


def _boot_program(entries: Iterable[Entry], kind: int) -> str:
    """Return the folder of the program a package boots, ignoring folders without files.

    A cross-generation update boots program1; its legacy exefs/ is the Switch 1 program. Elsewhere
    program1 is a secondary program, used only when there is no root exefs/.
    """
    folders = {
        "/".join(parts[:-1][:2 if parts[0] == "program1" else 1])
        for parts in (entry.rel.casefold().split("/") for entry in entries if not entry.is_dir)
    }
    order = ("program1/exefs", "exefs") if kind == 1 else ("exefs", "program1/exefs")
    return next((folder for folder in order if folder in folders), "exefs")


def _npdm_title_id(entries: list[Entry], kind: int = 0) -> int:
    for folder in dict.fromkeys((_boot_program(entries, kind), "exefs")):
        title_id = _npdm_title_id_at(entries, f"{folder}/main.npdm")
        if title_id:
            return title_id
    return 0


def _npdm_title_id_at(entries: list[Entry], wanted: str) -> int:
    for entry in entries:
        if entry.is_dir or not entry.source or entry.rel.casefold() != wanted:
            continue
        try:
            data = entry.source.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise NupError(f"Cannot read NPDM file {entry.source}: {exc}") from exc
        position = data.find(b"ACI0")
        while position >= 0 and position + 24 <= len(data):
            title_id = struct.unpack_from("<Q", data, position + 16)[0]
            if title_id:
                return title_id
            position = data.find(b"ACI0", position + 1)
    return 0


_NACP_MIN_SIZE = 0x3070
_NACP_MAX_DEPTH = 6


def _nacp_rank(rel: str) -> tuple[int, int, str] | None:
    parts = rel.casefold().split("/")
    if parts[-1] != "control.nacp" or len(parts) > _NACP_MAX_DEPTH:
        return None
    parent = parts[-2] if len(parts) > 1 else ""
    if parent == "control":
        preferred = 0
    elif parent == "romfs":
        preferred = 1
    elif any(part == "updates" or part.startswith("program") for part in parts[:-1]):
        preferred = 2
    elif not parent:
        preferred = 3
    else:
        preferred = 4
    return preferred, len(parts), "/".join(parts)


def _nacp_candidates(entries: Iterable[Entry]) -> Iterable[tuple[Entry, dict[str, str]]]:
    """Yield readable, sufficiently sized control files in rank order."""
    ranked = []
    for entry in entries:
        if entry.is_dir or not entry.source or entry.size < _NACP_MIN_SIZE:
            continue
        rank = _nacp_rank(entry.rel)
        if rank:
            ranked.append((rank, entry))
    for _, entry in sorted(ranked, key=lambda item: item[0]):
        try:
            with entry.source.open("rb") as source:
                data = source.read(_NACP_MIN_SIZE)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise NupError(f"Cannot read NACP file {entry.source}: {exc}") from exc
        if len(data) >= _NACP_MIN_SIZE:
            yield entry, _decode_nacp(data)


def _find_nacp(entries: Iterable[Entry]) -> tuple[Entry, dict[str, str]] | None:
    return next(iter(_nacp_candidates(entries)), None)


def _metadata_entries(root: Path) -> list[Entry]:
    entries: list[Entry] = []

    def onerror(exc: OSError) -> None:
        raise NupError(f"Cannot read package folder {exc.filename}: {exc}") from exc

    for current, dirs, files in os.walk(root, topdown=True, onerror=onerror):
        directory = Path(current)
        relative = directory.relative_to(root)
        depth = len(relative.parts)
        dirs[:] = [
            name for name in dirs
            if name.casefold() != ".listing" and not (directory / name).is_symlink()
        ]
        if depth >= _NACP_MAX_DEPTH - 1:
            dirs.clear()
        elif directory.name.casefold() == "romfs":
            if not any(name.casefold() == "control.nacp" for name in files) and not any(
                name.casefold() == "control" for name in dirs
            ):
                dirs.clear()
        for name in files:
            folded = name.casefold()
            rel = (relative / name).as_posix()
            if not (
                rel.casefold() in ("exefs/main.npdm", "program1/exefs/main.npdm")
                or folded == "control.nacp"
                or (folded.startswith("icon_") and folded.endswith(".dat"))
            ):
                continue
            path = directory / name
            if path.is_symlink():
                continue
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise NupError(f"Cannot inspect file {path}: {exc}") from exc
            entries.append(Entry(name, 0, False, rel, source=path, size=size))
    return entries


def _find_icon(entries: Iterable[Entry], nacp: Entry) -> Entry | None:
    """Return the control icon (icon_*.dat) stored beside the chosen control.nacp."""
    folder = nacp.rel.rpartition("/")[0].casefold()
    icons = [entry for entry in entries
             if not entry.is_dir and entry.source and 0 < entry.size <= 64 * 1024 * 1024
             and entry.rel.rpartition("/")[0].casefold() == folder
             and entry.name.casefold().startswith("icon_")
             and entry.name.casefold().endswith(".dat")]
    if not icons:
        return None
    icons.sort(key=lambda item: (item.name.casefold() != "icon_americanenglish.dat",
                                 item.name.casefold()))
    return icons[0]


def _collect_metadata(groups: Iterable[list[Entry]]) -> tuple[dict[str, str], Entry | None, Entry | None]:
    fields: dict[str, str] = {}
    first_nacp = None
    icon = None
    seen: set[Path] = set()
    for entries in groups:
        for nacp, values in _nacp_candidates(entries):
            if nacp.source in seen:
                continue
            if nacp.source:
                seen.add(nacp.source)
            if first_nacp is None:
                first_nacp = nacp
            for key, value in values.items():
                if value and not fields.get(key):
                    fields[key] = value
            if icon is None:
                icon = _find_icon(entries, nacp)
    return fields, first_nacp, icon


def _layout_metadata(layout: EditionLayout) -> tuple[dict[str, str], Entry | None, Entry | None]:
    """Metadata of the newest update: its preferred folders, the rest of it, then the base."""
    update = layout.native_root.parent if layout.native_root else layout.exefs.parent
    own, inherited = [], []
    for directory in metadata_directories(layout):
        group = [entry for entry in _metadata_entries(directory)
                 if entry.source and entry.source.parent == directory]
        (own if directory.is_relative_to(update) else inherited).append(group)
    base = child_folder(layout.workspace, "base")
    return _collect_metadata([
        *own, *_metadata_groups(update), *inherited, *([_metadata_entries(base)] if base else ()),
    ])


def _is_previous_output(path: Path, output: Path) -> bool:
    """Whether a source file is an earlier archive (or its partial copy) at the output path."""
    if path in (_temporary_output(output), _edit_journal(output), _partial_journal(output)):
        return True
    if path != output:
        return False
    try:
        with path.open("rb") as archive:
            magic = archive.read(4)
    except OSError as exc:
        raise NupError(f"Cannot inspect output file {path}: {exc}") from exc
    if magic != b"NUP\x01":
        raise NupError(f"The output would overwrite a file being packed: {path}")
    return True


def _temporary_output(output: Path) -> Path:
    return output.with_name(output.name + ".nupstudio.tmp")


def _edit_journal(archive: Path) -> Path:
    return archive.with_name(archive.name + ".nupstudio.journal")


def _partial_journal(archive: Path) -> Path:
    return archive.with_name(archive.name + ".nupstudio.journal.tmp")


def _discard(*paths: Path) -> None:
    """Delete files that are no longer needed, but do no harm if they stay a while longer."""
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # for example, a virus scanner has it open; opening the archive tries again


def _metadata_groups(root: Path, packed: list[Entry] | None = None) -> list[list[Entry]]:
    """Metadata sources of one package: its packed files, then any legacy layer left out."""
    excluded = _excluded_names(root)
    if packed is not None and not excluded:
        return [packed]
    entries = _metadata_entries(root)
    if packed is None:
        packed = [entry for entry in entries
                  if entry.rel.split("/", 1)[0].casefold() not in excluded]
    return [packed, entries] if excluded else [packed]


def _scan_package(root: Path, root_dir: int, max_depth: int | None = None,
                  skip_top: frozenset[str] = frozenset(),
                  output: Path | None = None,
                  progress: Progress | None = None) -> list[Entry]:
    entries: list[Entry] = []
    dir_ids: dict[Path, int] = {root: root_dir}
    next_dir_id = root_dir + 1

    def scan(directory: Path, relative: Path, depth: int = 1) -> None:
        nonlocal next_dir_id
        try:
            with os.scandir(directory) as found:
                children = sorted(found, key=lambda item: item.name.encode("utf-8"))
        except OSError as exc:
            raise NupError(f"Cannot read package folder {directory}: {exc}") from exc
        holds_output = output is not None and directory == output.parent
        for child in children:
            # Large dumps take a while to list, so this must be cancellable at every entry.
            _progress(progress, 0, f"Scanning {child.name}")
            if child.name.casefold() == ".listing" or child.is_symlink():
                continue
            if directory == root and child.name.casefold() in skip_top:
                continue
            is_dir = child.is_dir()
            if not is_dir and not child.is_file():
                continue
            path = directory / child.name
            if holds_output and not is_dir and _is_previous_output(path, output):
                continue
            rel = relative / child.name
            entry = Entry(child.name, dir_ids[directory], is_dir, rel.as_posix(),
                          source=None if is_dir else path,
                          dir_id=next_dir_id if is_dir else -1)
            if not is_dir:
                try:
                    # Not child.stat(): Windows can cache an outdated size for hard links there.
                    status = path.stat()
                    entry.size, entry.modified = status.st_size, status.st_mtime_ns
                except OSError as exc:
                    raise NupError(f"Cannot inspect file {path}: {exc}") from exc
            entries.append(entry)
            if is_dir:
                dir_ids[path] = next_dir_id
                next_dir_id += 1
                if max_depth is None or depth < max_depth:
                    scan(path, rel, depth + 1)

    scan(root, Path())
    return entries


def _make_build_packages(
    source: Path,
    title_id: str = "",
    title: str = "",
    publisher: str = "",
    display_version: str = "",
    icon_path: str = "",
    base_version: str = "",
    update_version: str = "",
    output: Path | None = None,
    progress: Progress | None = None,
) -> list[Package]:
    scanned_entries: dict[Path, list[Entry]] = {}
    roots = _find_packages(source, scanned_entries=scanned_entries, output=output,
                           progress=progress)
    kinds = [_classify_package(root)[0] for root in roots]
    if base_version and 0 not in kinds:
        raise NupError("The base version cannot be set: there is no base package to pack.")
    if update_version and kinds.count(1) != 1 and kinds != [2]:
        raise NupError(
            "The update version can only be set when packing exactly one update or a single DLC. "
            f"This folder has {kinds.count(1)} updates; rename the version folders instead."
        )
    layout = resolve_layout(source)
    packages: list[Package] = []
    base_title_id = 0
    for index, root in enumerate(roots):
        kind, dlc_id, version = _classify_package(root)
        entries = scanned_entries[root]
        for entry in entries:
            entry.parent += index
            if entry.is_dir:
                entry.dir_id += index
        detected_id = dlc_id or _npdm_title_id(entries, kind)
        if (layout and layout.kind in ("native", "legacy_update")
                and root == (layout.native_root.parent if layout.native_root else layout.exefs.parent)):
            nacp, selected_nacp, selected_icon = _layout_metadata(layout)
        else:
            nacp, selected_nacp, selected_icon = _collect_metadata(_metadata_groups(root, entries))
        if title_id and kind != 2:
            detected_id = _parse_uint(title_id, base=16, limit=0xFFFFFFFFFFFFFFFF)
        override_version = base_version if kind == 0 else update_version
        if override_version and (kind != 2 or len(roots) == 1):
            version = _parse_uint(override_version, base=0)
        if kind == 0:
            base_title_id = detected_id
        metadata = _make_metadata(
            title=title or nacp.get("title") or None,
            publisher=publisher or nacp.get("publisher") or None,
            version=display_version or nacp.get("version") or None,
            icon_path=_full_path(icon_path) if icon_path else (
                selected_icon.source if selected_icon else None
            ),
            source_name=root.name,
            dump_files=entries,
            selected_nacp=selected_nacp,
            package_kind=kind,
        )
        packages.append(Package(detected_id, version, kind, 0, entries, metadata, index))
    if not any(package.kind == 0 for package in packages):
        for package in packages:
            if package.kind == 1:
                package.flags |= 1
    for package in packages:
        if package.kind == 1 and not package.title_id:
            package.title_id = base_title_id
    _check_distinct(packages, packages)
    return packages


def inspect_folder(source: str | Path) -> dict[str, str]:
    source_path = _full_path(source)
    roots = _find_packages(source_path, require_packable_files=False)
    base_root = next(
        (candidate for candidate in roots if _classify_package(candidate)[0] == 0),
        None,
    )
    root = base_root or roots[0]
    kind, dlc_id, version = _classify_package(root)
    entries = _metadata_entries(root)
    detected_id = dlc_id or _npdm_title_id(entries, kind)
    layout = resolve_layout(source_path)
    metadata_roots = ([base_root] if base_root else []) + [
        candidate for candidate in roots
        if candidate != base_root and _classify_package(candidate)[0] != 2
    ]
    if not metadata_roots:
        metadata_roots = roots
    nacp, _, icon = _collect_metadata(
        group for candidate in metadata_roots for group in _metadata_groups(candidate)
    )
    # A root or base layout is the package inspected above, which already chose its boot program.
    if layout and layout.kind in ("native", "legacy_update"):
        npdm = layout.exefs / "main.npdm"
        if npdm.is_file():
            detected_id = _npdm_title_id(
                [Entry("main.npdm", 0, False, "exefs/main.npdm", source=npdm)]
            ) or detected_id
        nacp, _, icon = _layout_metadata(layout)
    update_versions = [
        _classify_package(candidate)[2]
        for candidate in roots
        if _classify_package(candidate)[0] == 1
    ]
    result = {
        "title_id": f"{detected_id:016X}" if detected_id else "",
        "title": "",
        "publisher": "",
        "display_version": "",
        "package_count": str(len(roots)),
        "package_kinds": ",".join(str(_classify_package(candidate)[0]) for candidate in roots),
        "base_version": str(version) if kind == 0 else "",
        "update_version": (
            str(max(update_versions)) if update_versions
            else str(version) if kind == 1 else ""
        ),
    }
    result["title"] = nacp.get("title", "")
    result["publisher"] = nacp.get("publisher", "")
    result["display_version"] = nacp.get("version", "")
    result["icon_file"] = _shown(icon.source) if icon and icon.source else ""
    return result


def _nested_addon_romfs(package: Package) -> int | None:
    """Local directory id of an add-on's RomFS kept in a nested extracted layout.

    Switch 2 Edition upgrade packs are dumped as <version>/base/program/0/romfs with patches in
    <version>/updates/<patch>/program/0/romfs. Each patch holds the full patched RomFS, so the
    newest numbered one wins over the base. Folders without files, such as those left by an
    incomplete dump, are skipped. Returns None when no RomFS remains.
    """
    children: dict[tuple[int, str], int] = {}
    parents: dict[int, int] = {}
    for entry in package.entries:
        if entry.is_dir:
            children[(entry.parent, entry.name.casefold())] = entry.dir_id
            parents[entry.dir_id] = entry.parent
    populated: set[int] = set()
    for entry in package.entries:
        current = None if entry.is_dir else entry.parent
        while current is not None and current not in populated:
            populated.add(current)
            current = parents.get(current)

    def child(parent: int | None, name: str) -> int | None:
        return None if parent is None else children.get((parent, name))

    def program_romfs(folder: int | None) -> int | None:
        direct = child(folder, "romfs")
        if direct in populated:
            return direct
        nested = child(child(child(folder, "program"), "0"), "romfs")
        return nested if nested in populated else None

    updates = child(package.root_dir, "updates")
    if updates is not None:
        patches = sorted(
            ((int(entry.name), entry.dir_id) for entry in package.entries
             if entry.is_dir and entry.parent == updates and entry.name.isdecimal()),
            reverse=True,
        )
        for _, patch in patches:
            found = program_romfs(patch)
            if found is not None:
                return found
    return program_romfs(child(package.root_dir, "base"))


def _infer_pointers(package: Package) -> tuple[int | None, int | None]:
    """Choose the local exefs and romfs directory ids of a package built from a folder."""
    top: dict[str, int] = {}
    for entry in package.entries:
        if entry.is_dir and entry.parent == package.root_dir:
            top[entry.name.casefold()] = entry.dir_id
    exefs, romfs = top.get("exefs"), top.get("romfs")
    native: dict[str, int] = {}
    if "program1" in top:
        for entry in package.entries:
            if entry.is_dir and entry.parent == top["program1"]:
                native[entry.name.casefold()] = entry.dir_id
    # Without recording program1/exefs the loader would boot the legacy program of a consolidated
    # cross-generation update instead. A packed legacy exefs/ next to it is the Switch 1 program
    # (program index 0), found by loaders from the folder structure.
    if _boot_program(package.entries, package.kind) == "program1/exefs":
        exefs = native.get("exefs")
        if romfs is None:
            romfs = native.get("romfs")
    elif exefs is None and romfs is None:
        romfs = native.get("romfs")
    if package.kind == 2 and romfs is None:
        romfs = _nested_addon_romfs(package)
    return exefs, romfs


def _build_toc(packages: list[Package]) -> bytes:
    package_count = len(packages)
    dir_records: list[dict[str, int | bytes]] = [
        {"name": b"", "parent": -1} for _ in range(package_count)
    ]
    file_entries: list[tuple[Package, Entry]] = []
    local_to_global: list[dict[int, int]] = []
    global_dir_entry: dict[int, Entry] = {}
    file_indices: dict[int, int] = {}
    for package_index, package in enumerate(packages):
        local_ids = {package.root_dir: package_index}
        local_to_global.append(local_ids)
        for entry in package.entries:
            parent_id = local_ids.get(entry.parent)
            if parent_id is None:
                raise NupError(f"Invalid parent directory for {entry.rel}.")
            if entry.is_dir:
                new_id = len(dir_records)
                if entry.dir_id < 0 or entry.dir_id in local_ids:
                    raise NupError(f"Invalid directory index for {entry.rel}.")
                local_ids[entry.dir_id] = new_id
                dir_records.append({"name": entry.name.encode("utf-8"), "parent": parent_id})
                global_dir_entry[new_id] = entry
            else:
                file_indices[id(entry)] = len(file_entries)
                file_entries.append((package, entry))

    dir_children: list[list[tuple[bytes, int]]] = [[] for _ in dir_records]
    file_children: list[list[tuple[bytes, int]]] = [[] for _ in dir_records]
    for package_index, package in enumerate(packages):
        local_ids = local_to_global[package_index]
        for entry in package.entries:
            parent_id = local_ids.get(entry.parent)
            if parent_id is None:
                raise NupError(f"Invalid directory tree at {entry.rel}.")
            if entry.is_dir:
                child_id = local_ids.get(entry.dir_id)
                if child_id is None:
                    raise NupError(f"Invalid directory tree at {entry.rel}.")
                dir_children[parent_id].append((entry.name.encode("utf-8"), child_id))
            else:
                file_children[parent_id].append(
                    (entry.name.encode("utf-8"), len(dir_records) + file_indices[id(entry)])
                )

    all_dirs = len(dir_records)
    child_offsets: list[int] = []
    child_ids: list[int] = []
    for directory_id in range(all_dirs):
        children = sorted(dir_children[directory_id] + file_children[directory_id],
                          key=lambda item: item[0])
        child_offsets.append(len(child_ids))
        child_ids.extend(child_id for _, child_id in children)

    package_offset = 48
    dir_offset = package_offset + package_count * PACKAGE_SIZE
    file_offset = dir_offset + all_dirs * DIRECTORY_SIZE
    children_offset = file_offset + len(file_entries) * FILE_SIZE
    strings_offset = children_offset + len(child_ids) * 4
    if (all_dirs > 0xFFFFFFFF or len(file_entries) > 0xFFFFFFFF
            or len(child_ids) > 0xFFFFFFFF or strings_offset > 0xFFFFFFFF):
        raise NupError("Package tables exceed the NUP format limits.")
    string_pool = bytearray()
    name_ranges: dict[int, tuple[int, int]] = {}
    for package_index, package in enumerate(packages):
        for entry in package.entries:
            name = entry.name.encode("utf-8")
            if len(name) > 65535:
                raise NupError(f"Package entry name is too long: {entry.rel}")
            name_ranges[id(entry)] = (len(string_pool), len(name))
            string_pool.extend(name)
    if len(string_pool) > 0xFFFFFFFF - strings_offset:
        raise NupError("Package name table exceeds the NUP format limits.")
    toc = bytearray(strings_offset + len(string_pool))
    toc[:4] = b"TOC\x01"
    struct.pack_into("<IQQQQQ", toc, 4, package_count, all_dirs, len(file_entries),
                     strings_offset, len(string_pool), 0)
    for index, package in enumerate(packages):
        offset = package_offset + index * PACKAGE_SIZE
        # A rewritten container keeps its own pointers; only a new package has them inferred.
        global_ids = {None: 0xFFFFFFFF, **local_to_global[index]}
        exefs, romfs = (global_ids.get(pointer)
                        for pointer in package.pointers or _infer_pointers(package))
        if exefs is None or romfs is None:
            raise NupError("A package's exefs or romfs pointer is outside its own folder tree.")
        struct.pack_into("<QIIIIBB", toc, offset, package.title_id, index, exefs, romfs,
                         package.version, package.kind, package.flags)
        struct.pack_into("<Q I", toc, offset + 32, package.meta_offset, len(package.metadata))

    for directory_id, record in enumerate(dir_records):
        offset = dir_offset + directory_id * DIRECTORY_SIZE
        first = child_offsets[directory_id]
        count = len(dir_children[directory_id]) + len(file_children[directory_id])
        if directory_id < package_count:
            struct.pack_into("<II", toc, offset + 8, first, count)
        else:
            name_off, name_len = name_ranges[id(global_dir_entry[directory_id])]
            struct.pack_into("<IIII", toc, offset, name_off, name_len, first, count)

    for index, (package, entry) in enumerate(file_entries):
        name_off, name_len = name_ranges[id(entry)]
        offset = file_offset + index * FILE_SIZE
        struct.pack_into("<IIQQQ", toc, offset, name_off, name_len, entry.size,
                         entry.offset if entry.size else 0, entry.stored)
        toc[offset + 32 : offset + 64] = entry.digest
        toc[offset + 64] = entry.codec

    for index, child_id in enumerate(child_ids):
        struct.pack_into("<I", toc, children_offset + index * 4, child_id)
    toc[strings_offset:] = string_pool
    return bytes(toc)


def _place_metadata(packages: list[Package], data_size: int = 0) -> int:
    """Assign metadata offsets and return where file data starts.

    The size of the table depends on names and counts only, so this works before any file is read.
    Large containers, judged by ``data_size``, get spare room for later metadata edits.
    """
    if not packages:
        raise NupError("No packages are available to write.")
    if len(packages) > 100_000:
        raise NupError("The container has too many packages.")
    position = _align(HEADER_SIZE + len(_build_toc(packages)), 8)
    for package in packages:
        package.meta_offset = position if package.metadata else 0
        position = _align(position + len(package.metadata), 8)
    if data_size >= RESERVE_THRESHOLD:
        position += METADATA_RESERVE
    return _align(position, 16)


def _write_tables(destination, packages: list[Package], blob_offset: int, file_size: int) -> None:
    """Write everything that precedes the file data."""
    toc = _build_toc(packages)
    header = bytearray(HEADER_SIZE)
    header[:4] = b"NUP\x01"
    struct.pack_into("<HHQQ", header, 4, HEADER_SIZE, 1, HEADER_SIZE, len(toc))
    header[24:56] = hashlib.sha256(toc).digest()
    struct.pack_into("<QQII", header, 56, blob_offset, file_size, len(packages), 0)
    uuid_data = b"".join(
        struct.pack("<QI B", package.title_id, package.version, package.kind)
        for package in packages
    )
    header[80:96] = hashlib.sha256(uuid_data).digest()[:16]
    destination.seek(0)
    destination.write(header)
    destination.write(toc)
    for package in packages:
        if package.metadata:
            destination.seek(package.meta_offset)
            destination.write(package.metadata)


def _replace_output(output: Path, write: Callable) -> None:
    """Run ``write`` on a temporary file that replaces the output only on success."""
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = _temporary_output(output)
    try:
        with temporary.open("wb", buffering=COPY_CHUNK_SIZE) as destination:
            write(destination)
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _rewrite_container(packages: list[Package], output: Path, source_archive: Path,
                       progress: Progress | None = None) -> None:
    """Write new tables for an existing container, copying its stored file data unchanged."""
    data_size = sum({entry.source_offset: entry.stored for package in packages
                     for entry in package.entries if not entry.is_dir}.values())
    blob_offset = _place_metadata(packages, data_size)
    file_pos = blob_offset
    extents: dict[tuple[int, bytes, int, int], int] = {}
    copies: list[Entry] = []
    for package in packages:
        for entry in package.entries:
            if entry.is_dir:
                continue
            if not entry.size:
                entry.offset = 0
                continue
            key = (entry.size, entry.digest, entry.stored, entry.codec)
            if key in extents:
                entry.offset = extents[key]
            else:
                entry.offset = _align(file_pos, 16)
                file_pos = entry.offset + entry.stored
                extents[key] = entry.offset
                copies.append(entry)
    total = max(sum(entry.stored for entry in copies), 1)

    def write(destination) -> None:
        completed = 0
        with source_archive.open("rb") as archive:
            destination.seek(blob_offset)
            position = blob_offset
            for entry in copies:
                destination.write(bytes(entry.offset - position))
                archive.seek(entry.source_offset)
                _copy_exact(archive, destination, entry.stored, lambda copied: _progress(
                    progress, (completed + copied) * 100 // total, "Writing NUP container"
                ))
                completed += entry.stored
                position = entry.offset + entry.stored
        _write_tables(destination, packages, blob_offset, file_pos)
        destination.truncate(file_pos)

    _replace_output(output, write)


def _sync(file) -> None:
    file.flush()
    if sys.platform == "darwin":
        try:  # fsync alone leaves data in the drive's cache on macOS
            fcntl.fcntl(file.fileno(), fcntl.F_FULLFSYNC)
            return
        except OSError:
            pass  # not supported by every file system
    os.fsync(file.fileno())


def _sync_folder(folder: Path) -> None:
    """Make sure that files just created or renamed in a folder survive a power failure."""
    if os.name == "nt":
        return  # Windows cannot sync folders; NTFS journals these changes itself
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class _Overlapped(ctypes.Structure):
    _fields_ = [("internal", ctypes.c_void_p), ("internal_high", ctypes.c_void_p),
                ("offset", ctypes.c_uint32), ("offset_high", ctypes.c_uint32),
                ("event", ctypes.c_void_p)]


@contextmanager
def _edit_lock(archive) -> Iterator[bool]:
    """Hold the only edit lock of an open archive, across threads and programs.

    Raises NupError if it is taken, and gives False if the file system has no locks. The system
    releases it if the program ends, so a lock that can be taken means that no edit is running.
    """
    busy = NupError("The metadata of this NUP is being saved. Try again when that has finished.")
    if os.name != "nt":
        try:
            fcntl.flock(archive.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise busy from None
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(archive.fileno(), fcntl.LOCK_UN)
        return
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(archive.fileno()))
    # Windows locks block reading, so lock one byte far beyond the end of any file.
    place = _Overlapped(offset_high=0x40000000)
    if not kernel32.LockFileEx(handle, 3, 0, 1, 0, ctypes.byref(place)):  # exclusive, no waiting
        error = ctypes.get_last_error()
        if error == 33:  # ERROR_LOCK_VIOLATION
            raise busy
        yield False
        return
    try:
        yield True
    finally:
        kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(place))


def _write_head(archive, head: bytes) -> None:
    """Replace the start of a container so that its magic is valid only once all of it is stored."""
    for offset, data in ((0, bytes(4)), (4, head[4:]), (0, head[:4])):
        archive.seek(offset)
        archive.write(data)
        _sync(archive)


def _edit_in_place(container: Container, progress: Progress | None = None) -> bool:
    """Rewrite only the tables and metadata of a container, if that is possible and safe.

    They must fit before the file data. Returns False if the container has to be copied instead.
    """
    if _place_metadata(container.packages) > container.blob_offset:
        return False
    buffer = io.BytesIO()
    _write_tables(buffer, container.packages, container.blob_offset, container.file_size)
    head = buffer.getvalue().ljust(container.blob_offset, b"\0")
    _progress(progress, 0, "Saving metadata")
    try:
        archive = container.path.open("r+b")
    except PermissionError:
        if os.name == "nt":
            raise  # replacing the file would fail as well
        return False  # a read-only file can still be replaced
    with archive:
        if os.fstat(archive.fileno()).st_nlink > 1:
            return False  # writing to it would change its other hard links too
        with _edit_lock(archive) as locked:
            # Without locks, others could mistake this edit for an interrupted one.
            return locked and _replace_head(container, archive, head)


def _replace_head(container: Container, archive, head: bytes) -> bool:
    """Store the new start of a locked container.

    The previous one is kept in a journal until then, so that an interrupted edit is undone the
    next time the container is read.
    """
    previous = archive.read(container.blob_offset)
    if len(previous) != container.blob_offset or previous[:HEADER_SIZE] != container.header:
        raise NupError("The NUP file changed while its metadata was being saved.")
    journal = _edit_journal(container.path)
    partial = _partial_journal(container.path)
    try:
        saved = partial.open("wb")
    except OSError:
        return False  # for example, its name would be too long
    try:
        with saved:
            saved.write(b"NUPJ" + struct.pack("<Q", container.file_size)
                        + hashlib.sha256(previous).digest() + previous)
            _sync(saved)
        os.replace(partial, journal)
    except OSError:
        _discard(partial)
        raise
    try:
        _sync_folder(journal.parent)
    except OSError:
        _discard(journal)
        return False  # the journal might not survive a power failure
    try:
        _write_head(archive, head)
    except OSError:
        _write_head(archive, previous)  # if this fails too, the journal remains
        _discard(journal)
        raise
    _discard(journal)
    return True


def _recover_interrupted_edit(path: Path) -> None:
    """Undo an in-place edit that was cut off, for example by a power failure, and clean up."""
    journal, partial = _edit_journal(path), _partial_journal(path)
    # Not Path.is_file, which can raise an error for names that are too long.
    if not os.path.isfile(journal) and not os.path.isfile(partial):
        return
    with path.open("rb") as archive:
        interrupted = archive.read(4) == bytes(4)
    if not interrupted:
        # The edit had finished or not begun, so these are leftovers, unless it is running now.
        try:
            with path.open("r+b") as archive, _edit_lock(archive) as locked:
                if locked and archive.read(4) == b"NUP\x01":
                    _discard(journal, partial)
        except (NupError, OSError):
            pass
        return
    with path.open("r+b") as archive, _edit_lock(archive) as locked:
        # An edit that was still running a moment ago may have finished by now.
        if not locked or archive.read(4) != bytes(4) or not os.path.isfile(journal):
            return
        data = journal.read_bytes()
        previous = data[44:]
        if (data[:4] != b"NUPJ" or data[12:44] != hashlib.sha256(previous).digest()
                or data[4:12] != struct.pack("<Q", path.stat().st_size)):
            return
        _write_head(archive, previous)
        _discard(journal, partial)


def _copy_exact(source, destination, size: int,
                progress: Callable[[int], None] | None = None) -> None:
    remaining = size
    copied = 0
    while remaining:
        chunk = source.read(min(COPY_CHUNK_SIZE, remaining))
        if not chunk:
            raise NupError("Unexpected end of package data.")
        destination.write(chunk)
        remaining -= len(chunk)
        copied += len(chunk)
        if progress:
            progress(copied)


@dataclass
class _LoadedFile:
    size: int
    digest: bytes
    codec: int = 0
    data: bytes | None = None  # None: a duplicate, or too large to hold and stored raw


class _PackWriter:
    """Writes file data in one pass, reading, hashing, and compressing ahead on worker threads.

    Results are written in entry order, so the output does not depend on thread timing.
    """

    def __init__(self, packages: list[Package], level: int, progress: Progress | None):
        self.packages = packages
        self.level = level
        self.progress = progress
        self.files = [entry for package in packages for entry in package.entries
                      if not entry.is_dir]
        self.sizes = Counter(entry.size for entry in self.files)
        self.total = max(sum(entry.size * self.passes(entry) for entry in self.files), 1)
        self.counted: Counter[int] = Counter()  # progress of each file, by its id
        self.seen: dict[tuple[int, bytes], Entry] = {}
        self.processed = 0
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.local = threading.local()

    def report(self) -> None:
        _progress(self.progress, min(99, self.processed * 100 // self.total),
                  "Writing NUP container")

    def passes(self, entry: Entry) -> int:
        """How often a file is read at most; reads that turn out unnecessary count as done."""
        if entry.size <= SMALL_FILE_SIZE:
            return 1
        return 1 + self.compresses(entry) + (self.sizes[entry.size] > 1)

    def finish(self, entry: Entry) -> None:
        self.advance(entry.size * self.passes(entry) - self.counted.pop(id(entry), 0), entry)
        del self.counted[id(entry)]

    def advance(self, size: int, entry: Entry | None = None) -> None:
        with self.lock:
            self.processed += size
            if entry is not None:
                self.counted[id(entry)] += size
        if self.stopped.is_set():
            raise OperationCancelled("The operation was cancelled.")

    def compresses(self, entry: Entry) -> bool:
        return bool(self.level) and 0 < entry.size < MAX_ZSTD_FILE_SIZE

    def compress(self, chunks: Iterable[bytes], size: int) -> bytes:
        if not hasattr(self.local, "compressor"):  # compressors must not be shared by threads
            self.local.compressor = zstandard.ZstdCompressor(level=self.level)
        output = io.BytesIO()
        writer = self.local.compressor.stream_writer(output, size=size, closefd=False)
        for chunk in chunks:
            self.advance(0)
            writer.write(chunk)
        writer.close()
        return output.getvalue()

    @staticmethod
    def check_unchanged(entry: Entry, size: int) -> None:
        """Compare a file, after reading ``size`` bytes of it, with what the scan found."""
        if size == entry.size:
            status = entry.source.stat()
            if status.st_size == size and entry.modified in (None, status.st_mtime_ns):
                return
        raise NupError(f"Source file changed while packaging: {entry.rel}")

    def load(self, entry: Entry) -> _LoadedFile:
        """Worker thread: read, hash, and compress a file that is small or compressible."""
        if entry.size <= SMALL_FILE_SIZE:
            data = entry.source.read_bytes()
            self.check_unchanged(entry, len(data))
            self.advance(entry.size, entry)
            loaded = _LoadedFile(len(data), hashlib.sha256(data).digest(), 0, data)
            if self.compresses(entry) and (loaded.size, loaded.digest) not in self.seen:
                compressed = self.compress(
                    (data[at:at + COMPRESS_STEP] for at in range(0, len(data), COMPRESS_STEP)),
                    loaded.size,
                )
                if len(compressed) < loaded.size:
                    loaded.codec, loaded.data = 1, compressed
            return loaded

        if self.sizes[entry.size] > 1:  # possibly a duplicate, which need not be compressed
            with entry.source.open("rb") as source:
                digest = hashlib.sha256()
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    self.advance(len(chunk), entry)
            if (entry.size, digest.digest()) in self.seen:
                self.check_unchanged(entry, entry.size)
                return _LoadedFile(entry.size, digest.digest())
        digest = hashlib.sha256()
        size = 0

        def chunks() -> Iterable[bytes]:
            nonlocal size
            while chunk := source.read(COMPRESS_STEP):
                size += len(chunk)
                if size > entry.size:
                    self.check_unchanged(entry, size)
                digest.update(chunk)
                self.advance(len(chunk), entry)
                yield chunk

        with entry.source.open("rb") as source:
            compressed = self.compress(chunks(), entry.size)
        self.check_unchanged(entry, size)
        if len(compressed) < size:
            return _LoadedFile(size, digest.digest(), 1, compressed)
        return _LoadedFile(size, digest.digest())

    def stream(self, entry: Entry, helpers: ThreadPoolExecutor, destination=None) -> _LoadedFile:
        """Hash a file, and copy it unless there is no destination, reading one chunk ahead."""
        digest = hashlib.sha256()
        size = 0
        with entry.source.open("rb", buffering=0) as source:
            chunk = source.read(COPY_CHUNK_SIZE)
            while chunk:
                following = helpers.submit(source.read, COPY_CHUNK_SIZE)
                hashing = helpers.submit(digest.update, chunk)
                try:
                    if destination is not None:
                        destination.write(chunk)
                finally:
                    wait((following, hashing))
                hashing.result()
                size += len(chunk)
                self.advance(len(chunk), entry)
                self.report()
                chunk = following.result()
        self.check_unchanged(entry, size)
        return _LoadedFile(size, digest.digest())

    def write(self, destination, position: int) -> int:
        """Write the data of all files from ``position`` on and return where it ends."""
        workers = min(8, max(2, (os.cpu_count() or 2) - 1))
        pool = ThreadPoolExecutor(workers, "nup-pack")
        helpers = ThreadPoolExecutor(2, "nup-stream")
        queue: deque[tuple[Entry, Future | None]] = deque()
        queued_bytes = 0
        upcoming = iter(self.files)
        following = next(upcoming, None)
        destination.seek(position)
        try:
            while queue or following is not None:
                while following is not None and len(queue) < workers * 8 and (
                        not queue or queued_bytes + following.size <= MAX_QUEUED_BYTES):
                    ahead = following.size <= SMALL_FILE_SIZE or self.compresses(following)
                    queue.append((following, pool.submit(self.load, following) if ahead else None))
                    queued_bytes += following.size if ahead else 0
                    following = next(upcoming, None)
                entry, future = queue.popleft()
                self.report()
                if future is not None:
                    while not future.done():
                        wait((future,), timeout=0.05)
                        self.report()
                    queued_bytes -= entry.size
                position = self.store(entry, future.result() if future else None,
                                      destination, position, helpers)
                self.finish(entry)
        finally:
            self.stopped.set()
            pool.shutdown(wait=True, cancel_futures=True)
            helpers.shutdown(wait=True)
        return position

    def store(self, entry: Entry, loaded: _LoadedFile | None, destination, position: int,
              helpers: ThreadPoolExecutor) -> int:
        """Write one file at the next aligned position unless its content is already stored."""
        start = _align(position, 16)
        written = False
        if loaded is None and self.sizes[entry.size] > 1:
            loaded = self.stream(entry, helpers)
        if loaded is None:
            destination.write(bytes(start - position))
            loaded = self.stream(entry, helpers, destination)
            written = True
        entry.size, entry.digest, entry.codec = loaded.size, loaded.digest, loaded.codec
        if not entry.size:
            entry.stored = entry.offset = entry.codec = 0
            if written:
                destination.seek(position)
            return position
        duplicate = self.seen.get((entry.size, entry.digest))
        if duplicate:
            entry.codec, entry.stored = duplicate.codec, duplicate.stored
            entry.offset = duplicate.offset
            if written:
                destination.seek(position)
            return position
        if not written:
            destination.write(bytes(start - position))
            if loaded.data is not None:
                destination.write(loaded.data)
            else:
                copied = self.stream(entry, helpers, destination)
                if (copied.size, copied.digest) != (entry.size, entry.digest):
                    raise NupError(f"Source file changed while packaging: {entry.rel}")
        entry.stored = entry.size if loaded.data is None else len(loaded.data)
        entry.offset = start
        self.seen[(entry.size, entry.digest)] = entry
        return start + entry.stored


def _pack_container(packages: list[Package], output: Path, level: int = 0,
                    progress: Progress | None = None) -> None:
    """Write a new container from source files."""
    writer = _PackWriter(packages, level, progress)
    for entry in writer.files:
        if entry.source is None:
            raise NupError("A package file has no source path.")
        entry.digest = bytes(32)  # placeholder with the right size until the file is read
    blob_offset = _place_metadata(packages, sum(entry.size for entry in writer.files))

    def write(destination) -> None:
        file_size = writer.write(destination, blob_offset)
        _write_tables(destination, packages, blob_offset, file_size)
        destination.truncate(file_size)

    _replace_output(output, write)


def pack_folder(
    source: str | Path,
    output: str | Path,
    *,
    title_id: str = "",
    title: str = "",
    publisher: str = "",
    display_version: str = "",
    icon_path: str = "",
    base_version: str = "",
    update_version: str = "",
    compression_level: int = 0,
    progress: Progress | None = None,
) -> None:
    if compression_level not in (0, 1, 3, 5, 10, 19):
        raise NupError("Choose raw or one of the supported Zstandard levels.")
    source_path, output_path = _full_path(source), _full_path(output)
    packages = _make_build_packages(source_path, title_id, title, publisher,
                                    display_version, icon_path, base_version,
                                    update_version, output_path, progress)
    try:
        ensure_no_legacy_overwrite(packages)
    except LayoutError as exc:
        raise NupError(str(exc)) from exc
    _pack_container(packages, output_path, compression_level, progress)
    _progress(progress, 100, "Package complete")


def _read_container(path: str | Path) -> Container:
    archive_path = _full_path(path)
    try:
        _recover_interrupted_edit(archive_path)
        size = archive_path.stat().st_size
        with archive_path.open("rb") as archive:
            header = archive.read(HEADER_SIZE)
            if len(header) != HEADER_SIZE or header[:4] != b"NUP\x01":
                raise NupError("Invalid NUP header.")
            header_size, version = struct.unpack_from("<HH", header, 4)
            toc_offset, toc_size = struct.unpack_from("<QQ", header, 8)
            blob_offset, declared_size, package_count, reserved = struct.unpack_from(
                "<QQII", header, 56
            )
            if (header_size < HEADER_SIZE or version < 1 or toc_offset != header_size
                    or toc_size > 512 * 1024 * 1024 or declared_size != size
                    or reserved or any(header[96:128]) or not package_count
                    or package_count > 100_000 or toc_offset > size
                    or toc_size > size - toc_offset or blob_offset % 16
                    or blob_offset < toc_offset + toc_size or blob_offset > size):
                raise NupError("NUP size fields or reserved bytes are inconsistent.")
            archive.seek(toc_offset)
            toc = archive.read(toc_size)
            if len(toc) < 48:
                raise NupError("The NUP table is truncated.")
            if hashlib.sha256(toc).digest() != header[24:56] or toc[:4] != b"TOC\x01":
                raise NupError("TOC signature or SHA-256 is invalid.")
            toc_packages, dir_count, file_count, strings_offset, strings_size, toc_reserved = (
                struct.unpack_from("<IQQQQQ", toc, 4)
            )
            if (toc_packages != package_count or toc_reserved or not dir_count
                    or dir_count > 1_000_000 or file_count > 10_000_000):
                raise NupError("Malformed package and node tables.")
            package_offset = 48
            dir_offset = package_offset + package_count * PACKAGE_SIZE
            file_offset = dir_offset + dir_count * DIRECTORY_SIZE
            child_offset = file_offset + file_count * FILE_SIZE
            if (child_offset > strings_offset or strings_offset > len(toc)
                    or strings_size > len(toc) - strings_offset):
                raise NupError("TOC table boundaries are invalid.")
            child_count, _child_padding_size = divmod(strings_offset - child_offset, 4)
            if (any(toc[child_offset + child_count * 4:strings_offset])
                    or any(toc[strings_offset + strings_size:])):
                raise NupError("TOC table boundaries contain unsupported non-zero padding.")
            packages: list[Package] = []
            package_uuid = bytearray()
            metadata_ranges: list[tuple[int, int]] = []
            raw_pointers: list[tuple[int, int]] = []
            base_count = update_count = 0
            for index in range(package_count):
                offset = package_offset + index * PACKAGE_SIZE
                title_id, root_dir, exefs, romfs, package_version = struct.unpack_from(
                    "<QIIII", toc, offset
                )
                kind, flags = toc[offset + 24], toc[offset + 25]
                meta_offset, meta_size = struct.unpack_from("<QI", toc, offset + 32)
                if (kind > 2 or flags & ~1 or any(toc[offset + 26:offset + 32])
                        or any(toc[offset + 44:offset + PACKAGE_SIZE])
                        or root_dir >= dir_count or (exefs != 0xFFFFFFFF and exefs >= dir_count)
                        or (romfs != 0xFFFFFFFF and romfs >= dir_count)):
                    raise NupError("Package table contains invalid or reserved fields.")
                if meta_size > 64 * 1024 * 1024 or (not meta_size and meta_offset) or (meta_size and (
                        not meta_offset or meta_offset < toc_offset + toc_size
                        or meta_offset > size or meta_size > size - meta_offset)):
                    raise NupError("Package metadata range is invalid.")
                if meta_size:
                    metadata_ranges.append((meta_offset, meta_offset + meta_size))
                    archive.seek(meta_offset)
                    metadata = archive.read(meta_size)
                    if len(metadata) != meta_size:
                        raise NupError("Cannot read package metadata.")
                    _parse_metadata(metadata)
                else:
                    metadata = b""
                packages.append(Package(title_id, package_version, kind, flags,
                                         metadata=metadata, root_dir=root_dir))
                raw_pointers.append((exefs, romfs))
                package_uuid.extend(struct.pack("<QI B", title_id, package_version, kind))
                if kind == 0:
                    base_count += 1
                if kind == 1:
                    update_count += 1
            if base_count > 1 or hashlib.sha256(package_uuid).digest()[:16] != header[80:96]:
                raise NupError("NUP package count or UUID is invalid.")
            if any(
                packages[index].kind == 1
                and bool(packages[index].flags & 1) != (base_count == 0 and update_count > 0)
                for index in range(package_count)
            ):
                raise NupError("Update standalone flags do not match the container contents.")

            dirs = []
            for index in range(dir_count):
                offset = dir_offset + index * DIRECTORY_SIZE
                name_offset, name_size, first, count = struct.unpack_from("<IIII", toc, offset)
                if (any(toc[offset + 16:offset + DIRECTORY_SIZE]) or first > child_count
                        or count > child_count - first):
                    raise NupError("Directory table contains an invalid child range.")
                dirs.append((name_offset, name_size, first, count))
            child_ranges = sorted((first, count) for _, _, first, count in dirs)
            if sum(count for _, count in child_ranges) != child_count:
                raise NupError("Directory child ranges do not cover the child table.")
            cursor = 0
            for first, count in child_ranges:
                if first < cursor:
                    raise NupError("Directory child ranges overlap.")
                cursor = first + count

            files = []
            for index in range(file_count):
                offset = file_offset + index * FILE_SIZE
                name_offset, name_size, file_size, extent, stored = struct.unpack_from(
                    "<IIQQQ", toc, offset
                )
                digest = toc[offset + 32:offset + 64]
                codec = toc[offset + 64]
                if any(toc[offset + 65:offset + FILE_SIZE]) or codec > 1:
                    raise NupError("File table contains unsupported codec or reserved fields.")
                if ((codec == 0 and stored != file_size)
                        or (codec == 1 and (not file_size or not stored))
                        or ((file_size or stored) and (extent < blob_offset
                            or extent > size or stored > size - extent))
                        or (not file_size and (extent or digest != hashlib.sha256(b"").digest()))):
                    raise NupError("File extent size or range is invalid.")
                if (file_size or stored) and extent % 16:
                    raise NupError("File extent is not 16-byte aligned.")
                files.append((name_offset, name_size, file_size, extent, stored, digest, codec))

            def decode_name(offset: int, length: int) -> tuple[str, bytes]:
                if not length or length > 65535 or offset > strings_size or length > strings_size - offset:
                    raise NupError("Node name range is invalid.")
                data = toc[strings_offset + offset:strings_offset + offset + length]
                if (b"\0" in data or b"/" in data or b"\\" in data or b":" in data
                        or data in (b".", b"..")):
                    raise NupError("Package tree contains an unsafe path name.")
                try:
                    return data.decode("utf-8"), data
                except UnicodeDecodeError as exc:
                    raise NupError("Package tree contains an invalid UTF-8 name.") from exc

            children = [struct.unpack_from("<I", toc, child_offset + i * 4)[0]
                        for i in range(child_count)]
            dir_refs = [0] * dir_count
            file_refs = [0] * file_count
            dir_names: list[str | None] = [None] * dir_count
            file_names: list[str | None] = [None] * file_count
            for dir_id, (_, _, first, count) in enumerate(dirs):
                previous = None
                for child in children[first:first + count]:
                    if child >= dir_count + file_count:
                        raise NupError("Child table references a missing node.")
                    is_dir = child < dir_count
                    item_index = child if is_dir else child - dir_count
                    item = dirs[item_index] if is_dir else files[item_index]
                    name, raw_name = decode_name(item[0], item[1])
                    if previous is not None and raw_name <= previous:
                        raise NupError("Child names are duplicated or unsorted.")
                    previous = raw_name
                    if is_dir:
                        dir_names[item_index] = name
                        dir_refs[item_index] += 1
                    else:
                        file_names[item_index] = name
                        file_refs[item_index] += 1

            roots = {package.root_dir for package in packages}
            if len(roots) != package_count or any(dir_refs[root] for root in roots):
                raise NupError("Package roots are duplicated or referenced as child nodes.")
            for root in roots:
                root_name_offset, root_name_size, _, _ = dirs[root]
                if root_name_size:
                    dir_names[root], _ = decode_name(root_name_offset, root_name_size)
                elif root_name_offset:
                    raise NupError("Unnamed package roots must have a zero name offset.")
            if any(ref != 1 for index, ref in enumerate(dir_refs) if index not in roots):
                raise NupError("A directory node is missing or referenced more than once.")
            if any(ref != 1 for ref in file_refs):
                raise NupError("A file node is missing or referenced more than once.")

            all_extents: list[tuple[int, int, int, int, bytes]] = []
            all_visited_dirs: set[int] = set()
            for package, raw_pointer in zip(packages, raw_pointers):
                next_local_id = package.root_dir + 1
                local_ids = {package.root_dir: package.root_dir}
                stack = [(package.root_dir, "", package.root_dir)]
                while stack:
                    dir_id, prefix, local_parent = stack.pop()
                    if dir_id in all_visited_dirs:
                        raise NupError("Package trees share a directory or contain a cycle.")
                    all_visited_dirs.add(dir_id)
                    _, _, first, count = dirs[dir_id]
                    directory_children = []
                    for child in children[first:first + count]:
                        is_dir = child < dir_count
                        item_index = child if is_dir else child - dir_count
                        item = dirs[item_index] if is_dir else files[item_index]
                        name = dir_names[item_index] if is_dir else file_names[item_index]
                        if name is None:
                            raise NupError("Package tree references a node without a name.")
                        relative = f"{prefix}/{name}" if prefix else name
                        if is_dir:
                            local_id = next_local_id
                            next_local_id += 1
                            local_ids[item_index] = local_id
                            package.entries.append(Entry(
                                name, local_parent, True, relative,
                                dir_id=local_id,
                            ))
                            directory_children.append((item_index, relative, local_id))
                        else:
                            _, _, file_size, extent, stored, digest, codec = item
                            package.entries.append(Entry(
                                name, local_parent, False, relative, None,
                                file_size, stored, extent, digest, codec,
                                source_offset=extent,
                            ))
                            if stored:
                                all_extents.append((extent, extent + stored, file_size, codec, digest))
                    stack.extend(reversed(directory_children))
                exefs, romfs = (None if pointer == 0xFFFFFFFF else local_ids.get(pointer, -1)
                                for pointer in raw_pointer)
                package.pointers = (exefs, romfs)
            if len(all_visited_dirs) != dir_count:
                raise NupError("Package trees contain unreachable directories.")
            metadata_ranges.sort()
            for previous, current in zip(metadata_ranges, metadata_ranges[1:]):
                if current[0] < previous[1]:
                    raise NupError("Package metadata ranges overlap.")
            sorted_extents = sorted(all_extents)
            unique_extents: list[tuple[int, int]] = []
            previous_extent = None
            for start, end, file_size, codec, digest in sorted_extents:
                extent = (start, end)
                if previous_extent and start < previous_extent[1]:
                    previous_record = previous_extent[2]
                    if (start, end, file_size, codec, digest) != previous_record:
                        raise NupError("File extents overlap inconsistently.")
                    continue
                unique_extents.append(extent)
                previous_extent = (start, end, (start, end, file_size, codec, digest))
            meta_index = 0
            for first, second in unique_extents:
                while meta_index < len(metadata_ranges) and metadata_ranges[meta_index][1] <= first:
                    meta_index += 1
                if meta_index < len(metadata_ranges):
                    meta_start, meta_end = metadata_ranges[meta_index]
                    if first < meta_end and second > meta_start:
                        raise NupError("File extent overlaps package metadata.")
            return Container(archive_path, packages, size, blob_offset, header)
    except struct.error as exc:
        raise NupError("NUP file contains a malformed binary structure.") from exc
    except OSError as exc:
        raise NupError(f"Cannot read NUP file: {exc}") from exc


def inspect_nup(path: str | Path) -> dict:
    container = _read_container(path)
    summaries = []
    for package in container.packages:
        files = [entry for entry in package.entries if not entry.is_dir]
        metadata = _metadata_values(package.metadata)
        metadata_fields = _parse_metadata(package.metadata)
        summaries.append({
            "title_id": f"{package.title_id:016X}",
            "version": package.version,
            "kind": package.kind,
            "metadata": metadata,
            "icon_data": metadata_fields.get(3, b""),
            "raw_files": sum(entry.codec == 0 for entry in files),
            "zstd_files": sum(entry.codec == 1 for entry in files),
            "original_bytes": sum(entry.size for entry in files),
            "stored_bytes": sum(entry.stored for entry in files),
        })
    return {"path": _shown(container.path), "packages": summaries}


def _output_root(output: Path, package: Package) -> Path:
    if package.kind == 0:
        return output / "base"
    if package.kind == 1:
        return output / "updates" / str(package.version)
    if package.kind == 2:
        return output / "dlc" / f"{package.title_id:016X}" / str(package.version)
    raise NupError(f"Unsupported package kind: {package.kind}.")


def _check_distinct(packages: list[Package], changed: Iterable[Package]) -> None:
    """Refuse packages that would be extracted into the folder of another one."""
    labels = Counter(_package_label(package) for package in packages)
    for package in changed:
        if labels[_package_label(package)] > 1:
            raise NupError(
                "Two packages would have the same type, title ID, and version: "
                f"{_package_label(package)}. Give each one its own version."
            )


def _case_conflict(entries: list[Entry]) -> tuple[str, str] | None:
    """Return two names that would become one where upper and lower case are the same."""
    seen: dict[str, Entry] = {}
    for entry in entries:
        other = seen.setdefault(entry.rel.casefold(), entry)
        if other is not entry and not (other.is_dir and entry.is_dir):
            return other.rel, entry.rel
    return None


def _ignores_case(folder: Path) -> bool:
    """Whether the drive of an existing folder treats upper and lower case as the same."""
    with tempfile.NamedTemporaryFile(prefix=".nupstudio-case-", dir=folder) as probe:
        path = Path(probe.name)
        return path.with_name(path.name.upper()).exists()


def _entry_chunks(archive, entry: Entry) -> Iterable[bytes]:
    """Yield the decoded content of a stored file."""
    archive.seek(entry.offset)
    reader = _LimitedReader(archive, entry.stored)
    if entry.codec == 0:
        while chunk := reader.read(1024 * 1024):
            yield chunk
        return
    written = 0
    try:
        with zstandard.ZstdDecompressor().stream_reader(reader) as decoded:
            while chunk := decoded.read(min(1024 * 1024, entry.size - written + 1)):
                written += len(chunk)
                if written > entry.size:
                    raise NupError(f"Decompressed file exceeds its declared size: {entry.rel}")
                yield chunk
    except zstandard.ZstdError as exc:
        raise NupError(f"Cannot decompress {entry.rel}: {exc}") from exc


def _package_label(package: Package) -> str:
    return _output_root(Path(), package).as_posix()


def verify_nup(path: str | Path, progress: Progress | None = None) -> dict[str, int]:
    """Check the structure of a container and the SHA-256 of every file without extracting it.

    Raises NupError listing the damaged files; returns package, file, and byte counts otherwise.
    """
    container = _read_container(path)
    # Identical files share storage, so each stored extent is read once.
    extents: dict[tuple, list[tuple[Package, Entry]]] = {}
    for package in container.packages:
        for entry in package.entries:
            if not entry.is_dir:
                key = (entry.offset, entry.stored, entry.codec, entry.size, entry.digest)
                extents.setdefault(key, []).append((package, entry))
    total = sum(max(entries[0][1].size, 1) for entries in extents.values())
    completed = 0
    damaged: list[str] = []
    try:
        with container.path.open("rb") as archive:
            for entries in extents.values():
                entry = entries[0][1]
                digest = hashlib.sha256()
                size = 0
                try:
                    for chunk in _entry_chunks(archive, entry):
                        digest.update(chunk)
                        size += len(chunk)
                        _progress(progress, (completed + size) * 100 // total,
                                  f"Verifying {entry.rel}")
                except OperationCancelled:
                    raise
                except NupError:
                    size = -1
                if size != entry.size or digest.digest() != entry.digest:
                    damaged.extend(f"{_package_label(package)}/{item.rel}"
                                   for package, item in entries)
                completed += max(entry.size, 1)
                _progress(progress, completed * 100 // total, f"Verifying {entry.rel}")
    except OSError as exc:
        raise NupError(f"Cannot read NUP file: {exc}") from exc
    if damaged:
        listed = "\n  • ".join(damaged[:20])
        more = f"\n  …and {len(damaged) - 20} more" if len(damaged) > 20 else ""
        raise NupError(f"{len(damaged)} damaged file(s) found:\n  • {listed}{more}")
    _progress(progress, 100, "Verification complete")
    return {
        "packages": len(container.packages),
        "files": sum(len(entries) for entries in extents.values()),
        "bytes": sum(entry.size for entries in extents.values() for _, entry in entries),
    }


def _subtree_entries(package: Package, subtree: str) -> list[Entry]:
    """Entries in the exefs or romfs folders of a package, in any program or patch layer."""
    pointer = (package.pointers or (None, None))[("exefs", "romfs").index(subtree)]
    recorded = next((entry.rel + "/" for entry in package.entries
                     if entry.is_dir and entry.dir_id == pointer), None)

    def wanted(entry: Entry) -> bool:
        folders = entry.rel.casefold().split("/")
        if not entry.is_dir:
            folders.pop()
        content = next((name for name in folders if name in ("exefs", "romfs")), None)
        return content == subtree or (
            recorded is not None and (entry.rel + "/").startswith(recorded)
        )

    return [entry for entry in package.entries if wanted(entry)]


class _ExtractionLog:
    """Files and folders an extraction created, so that cancelling can remove them again."""

    def __init__(self) -> None:
        self.files: list[Path] = []
        self.folders: list[Path] = []

    def make_folder(self, folder: Path) -> None:
        missing = []
        current = folder
        while not current.exists() and current != current.parent:
            missing.append(current)
            current = current.parent
        folder.mkdir(parents=True, exist_ok=True)
        self.folders.extend(reversed(missing))

    def undo(self) -> None:
        for file in self.files:
            try:
                file.unlink(missing_ok=True)
            except OSError:
                pass
        for folder in reversed(self.folders):
            try:
                folder.rmdir()
            except OSError:
                pass  # not empty: something else was put there meanwhile


def extract_nup(path: str | Path, output: str | Path,
                progress: Progress | None = None, *,
                packages: Iterable[int] | None = None, subtree: str = "") -> None:
    """Extract all packages, or those at the given indices, optionally only exefs or romfs.

    Files are put in place only once verified. Cancelling removes what this call created; files
    that it had already replaced keep their new content.
    """
    if subtree not in ("", "exefs", "romfs"):
        raise NupError(f"Unknown package content: {subtree}.")
    container = _read_container(path)
    indices = range(len(container.packages)) if packages is None else sorted(set(packages))
    if not indices:
        raise NupError("Select at least one package to extract.")
    if any(not 0 <= index < len(container.packages) for index in indices):
        raise NupError("A selected package is outside the container.")
    selection = [
        (package, _subtree_entries(package, subtree) if subtree else package.entries)
        for package in (container.packages[index] for index in indices)
    ]
    if subtree:
        selection = [(package, entries) for package, entries in selection if entries]
        if not selection:
            raise NupError(f"The selected packages have no {subtree} folder.")
    if len({_package_label(package) for package, _ in selection}) < len(selection):
        raise NupError(
            "Several selected packages have the same type, title ID, and version, so they would "
            "overwrite each other. Extract them one at a time, into different folders."
        )
    destination = _full_path(output)
    log = _ExtractionLog()
    total = sum(max(entry.size, 1) for _, entries in selection
                for entry in entries if not entry.is_dir)
    completed = 0
    try:
        with container.path.open("rb") as archive:
            for package, entries in selection:
                root = _output_root(destination, package)
                log.make_folder(root)
                root = root.resolve()
                conflict = _case_conflict(entries)
                if conflict and _ignores_case(root):
                    log.undo()
                    raise NupError(
                        "This NUP has names that differ only in upper and lower case, which the "
                        f"output drive cannot keep apart: {conflict[0]} and {conflict[1]}."
                    )
                partial = root / ".nupstudio-extract.tmp"
                try:
                    for entry in entries:
                        target = (root / Path(entry.rel)).resolve()
                        if not target.is_relative_to(root):
                            raise NupError("Archive contains an unsafe extraction path.")
                        if entry.is_dir:
                            log.make_folder(target)
                            continue
                        log.make_folder(target.parent)
                        digest = hashlib.sha256()
                        written = 0
                        with partial.open("wb") as extracted:
                            for chunk in _entry_chunks(archive, entry):
                                extracted.write(chunk)
                                digest.update(chunk)
                                written += len(chunk)
                                _progress(progress,
                                          (completed + min(written, entry.size)) * 100 // total,
                                          f"Extracting {entry.rel}")
                        if written != entry.size or digest.digest() != entry.digest:
                            raise NupError(
                                f"Extracted file failed SHA-256 verification: {entry.rel}"
                            )
                        existed = target.exists()
                        os.replace(partial, target)
                        if not existed:
                            log.files.append(target)
                        completed += max(entry.size, 1)
                        _progress(progress, completed * 100 // total, f"Extracting {entry.rel}")
                finally:
                    partial.unlink(missing_ok=True)
    except OperationCancelled:
        log.undo()
        raise
    except OSError as exc:
        raise NupError(f"Cannot extract package: {exc}") from exc
    _progress(progress, 100, "Extraction complete")


class _LimitedReader:
    def __init__(self, source, length: int):
        self.source = source
        self.remaining = length

    def read(self, size: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        size = self.remaining if size < 0 else min(size, self.remaining)
        chunk = self.source.read(size)
        self.remaining -= len(chunk)
        return chunk

    def readable(self) -> bool:
        return True


def _update_metadata(old: bytes, *, title: str, publisher: str, version: str,
                     icon_path: str) -> bytes:
    values = _parse_metadata(old)
    icon = _full_path(icon_path) if icon_path.strip() else None
    additions = {
        5: title.encode("utf-8") if title else None,
        6: publisher.encode("utf-8") if publisher else None,
        4: version.encode("utf-8") if version else None,
        3: icon.read_bytes() if icon else values.get(3),
    }
    nacp = values.get(2)
    if nacp and (not title or not publisher or not version):
        edited_nacp = bytearray(nacp)
        if not title:
            for index in range(16):
                start = index * 0x300
                if start + 0x200 <= len(edited_nacp):
                    edited_nacp[start : start + 0x200] = bytes(0x200)
        if not publisher:
            for index in range(16):
                start = index * 0x300 + 0x200
                if start + 0x100 <= len(edited_nacp):
                    edited_nacp[start : start + 0x100] = bytes(0x100)
        if not version and len(edited_nacp) >= 0x3070:
            edited_nacp[0x3060:0x3070] = bytes(0x10)
        additions[2] = bytes(edited_nacp)
    if icon and len(additions[3] or b"") > 64 * 1024 * 1024:
        raise NupError("Icon files larger than 64 MiB are not supported.")
    output = []
    seen = set()
    offset = 0
    while offset < len(old):
        kind, reserved, size = struct.unpack_from("<HHI", old, offset)
        end = offset + 8 + size
        if reserved or end > len(old):
            raise NupError("Package metadata contains an invalid field.")
        if kind not in additions:
            output.append(old[offset:end])
        elif kind not in seen and additions[kind] is not None:
            output.append(_tlv(kind, additions[kind]))
            seen.add(kind)
        offset = end
    for kind, value in additions.items():
        if kind not in seen and value is not None:
            output.append(_tlv(kind, value))
    return b"".join(output)


def edit_metadata(path: str | Path, output: str | Path | None = None, *,
                  title_id: str = "", title: str = "", publisher: str = "",
                  base_version: str = "", update_version: str = "",
                  display_version: str = "", icon_path: str = "",
                  package_index: int = 0,
                  progress: Progress | None = None) -> None:
    edit_packages(path, output, {package_index: {
        "title_id": title_id, "title": title, "publisher": publisher,
        "base_version": base_version, "update_version": update_version,
        "display_version": display_version, "icon_path": icon_path,
    }}, progress=progress)


def edit_packages(path: str | Path, output: str | Path | None,
                  edits: dict[int, dict[str, str]], *,
                  progress: Progress | None = None) -> None:
    """Apply metadata edits, keyed by package index, in a single rewrite of the container."""
    container = _read_container(path)
    labels = [_package_label(package) for package in container.packages]
    for package_index, values in edits.items():
        _edit_package(container, package_index, **values)
    _check_distinct(container.packages, [
        package for package, label in zip(container.packages, labels)
        if _package_label(package) != label
    ])
    destination = _full_path(output) if output else container.path
    if destination == container.path and _edit_in_place(container, progress):
        _progress(progress, 100, "Metadata saved")
        return
    for existing_package in container.packages:
        for entry in existing_package.entries:
            if entry.is_dir:
                continue
            entry.source_offset = entry.offset
    _rewrite_container(container.packages, destination, container.path, progress)
    _progress(progress, 100, "Metadata saved")


def _edit_package(container: Container, package_index: int, *, title_id: str, title: str,
                  publisher: str, base_version: str, update_version: str,
                  display_version: str, icon_path: str) -> None:
    if (not isinstance(package_index, int) or isinstance(package_index, bool)
            or not 0 <= package_index < len(container.packages)):
        raise NupError(f"Package index is outside the container: {package_index}.")
    package = container.packages[package_index]
    if title_id and package.kind != 2:
        package.title_id = _parse_uint(title_id, base=16, limit=0xFFFFFFFFFFFFFFFF)
    version_text = base_version if package.kind == 0 else update_version
    if version_text:
        package.version = _parse_uint(version_text, base=0)
    package.metadata = _update_metadata(
        package.metadata, title=title, publisher=publisher,
        version=display_version, icon_path=icon_path,
    )
