# NupStudio

A cross-platform Python/PySide6 app for creating, inspecting, editing, and extracting NUP v1 containers.

## Features

- Pack a single package folder, or a dump containing `base/`, `updates/<version>/`, and `dlc/<title-id>/<index>/`.
- Fill in title IDs, names, versions, and icons from the dump.
- Edit the metadata of one or more packages without repacking their files.
- Extract all packages or only some, in full or just `exefs` or `romfs`, with SHA-256 verification.
- Verify a container without extracting it.
- Cancel a running operation; unfinished output is removed.
- Look up release details and cover art on NS2DB.

## Install and run

Requires Python 3.10 or newer.

```sh
python -m venv .venv
source .venv/bin/activate    # Windows: .\.venv\Scripts\Activate.ps1
python -m pip install -e .
nupstudio
```

On Ubuntu, install `libegl1` if `libEGL.so.1` is missing.

## Usage notes

- **Packing:** detected details are a preview, and each package keeps its own. Details you change apply to every package they fit.
- **Metadata:** clearing a text field removes that value. A blank icon path keeps the current icon.
- **Compression:** files of 256 MiB or more are stored raw, because NUP v1 has no chunked Zstandard.
- **Limits:** a container holds at most one base package.

## NS2DB lookup

Loading a folder or package with a valid title ID automatically sends that ID to [NS2DB](https://ns2db.ddnsfree.com/) over HTTPS. You can also search by title ID or game name. Nothing is applied until you review and select it. Cover art is downloaded only if you choose it, and may come from another host.

## Build

```sh
python -m pip install -e ".[build]"
python -m PyInstaller --clean --noconfirm --distpath build/dist --workpath build nupstudio.spec
```

Build on each target system; the result is written to `build/dist/`. macOS builds are not signed or notarized.

## References

[NUP format specification](https://github.com/a55uka/nup/blob/meow/SPEC.md) · [NUPPacker folder layout](https://github.com/PastaLaPate/NUPPacker)
