#!/usr/bin/env python3
"""Copy mod/*.lua into the checked-out Codex mod folder.

Codex's file watcher only notices in-place writes (it misses rename-replace,
which is what most editors do), so we truncate-and-write the existing file.
Note: Codex only loads files listed in the mod's cloud record; a new .lua file
must also be added in the in-app Code Mods editor.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREFIX = Path(os.path.expanduser("~/.steam/steam/steamapps/compatdata/2902740/pfx"))
DEST = Path(os.environ.get(
    "MAPWRIGHT_MOD_DIR",
    PREFIX / "drive_c/users/steamuser/AppData/LocalLow/MCDM/Codex/mods/Mapwright_f068",
))


def main():
    if not DEST.is_dir():
        sys.exit(f"mod folder not found: {DEST}")
    for src in sorted((HERE / "mod").glob("*.lua")):
        dst = DEST / src.name
        data = src.read_bytes()
        if dst.exists() and dst.read_bytes() == data:
            print(f"unchanged  {src.name}")
            continue
        mode = "r+b" if dst.exists() else "wb"
        with open(dst, mode) as f:  # in place: keeps the inode the watcher follows
            f.seek(0)
            f.write(data)
            f.truncate()
        print(f"deployed   {src.name} -> {dst}")


if __name__ == "__main__":
    main()
