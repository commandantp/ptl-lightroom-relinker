"""Reading a Lightroom Classic catalog safely, and the guards around writing to it.

A .lrcat file is a SQLite database. Lightroom keeps it in write-ahead-log mode,
so read-only access uses SQLite's immutable flag (no -shm file is needed) and
writes are only allowed while Lightroom is closed.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

LIGHTROOM_PROCESS = "Adobe Lightroom Classic.app/Contents/MacOS/Adobe Lightroom Classic"
BACKUP_DIR_NAME = "Relink Backups"


class CatalogError(Exception):
    """Something about the catalog or its state prevents the operation."""


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


# A demo folder made by tools/make_demo.py stands in for /Volumes, the settings and the catalogs folder.
DEMO_DIR = os.environ.get("LRC_RELINK_DEMO") or ""

# Where macOS mounts drives. Tests and the demo point this at a temporary folder.
VOLUMES_DIR = os.path.join(DEMO_DIR, "Volumes", "") if DEMO_DIR else "/Volumes/"

# Catalog versions (Adobe_DBVersion) this tool was tested with. Other versions get a warning first.
TESTED_VERSIONS = {"1504001": "Lightroom Classic 16"}   # the catalog version Lightroom Classic 16.0 reads and writes

# The columns the tool reads or writes. A catalog without them is refused.
REQUIRED_COLUMNS = {
    "AgLibraryRootFolder": {"id_local", "id_global", "absolutePath", "name", "relativePathFromCatalog"},
    "AgLibraryFolder": {"id_local", "id_global", "pathFromRoot", "rootFolder"},
    "AgLibraryFile": {"id_local", "folder", "baseName", "extension"},
    "Adobe_variablesTable": {"name", "value"},
}


def mount_point(path: str) -> str:
    """The drive a path lives on: /Volumes/<name>/ or / for the startup disk."""
    if path.startswith(VOLUMES_DIR):
        name = path[len(VOLUMES_DIR):].split("/")[0]
        if name:
            return f"{VOLUMES_DIR}{name}/"
    return "/"


def with_slash(path: str) -> str:
    return path if path.endswith("/") else path + "/"


@dataclass
class Root:
    id: int
    path: str  # absolutePath, always ends with /
    name: str


@dataclass
class Folder:
    id: int
    root_id: int
    path_from_root: str  # '' for the root's own row, else ends with /
    full_path: str = ""
    files: list[str] = field(default_factory=list)  # catalogued file names


@dataclass
class CatalogSnapshot:
    roots: dict[int, Root]
    folders: dict[int, Folder]
    mtime: float
    size: int


def lightroom_running() -> bool:
    try:
        out = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return False
    return any(LIGHTROOM_PROCESS in line for line in out.splitlines())


class Catalog:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path).expanduser().resolve()

    # ---- checks -------------------------------------------------------
    def validate(self) -> None:
        if not self.path.is_file():
            raise CatalogError(f"Catalog not found: {self.path}")
        if self.path.suffix.lower() != ".lrcat":
            raise CatalogError(f"Not a Lightroom catalog (.lrcat): {self.path}")
        con = self.open_readonly()
        try:
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not set(REQUIRED_COLUMNS) <= names:
                raise CatalogError("This file does not look like a Lightroom Classic catalog.")
            for table, cols in REQUIRED_COLUMNS.items():
                have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
                if not cols <= have:
                    raise CatalogError(
                        f"This catalog's structure is not the one this tool knows ({table} has no "
                        f"{', '.join(sorted(cols - have))}). Nothing was changed.")
        except sqlite3.DatabaseError as e:
            raise CatalogError(f"This file can't be read as a Lightroom Classic catalog ({e}).")
        finally:
            con.close()

    def version(self) -> str | None:
        """Lightroom's catalog version (Adobe_DBVersion), such as 1504001."""
        con = self.open_readonly()
        try:
            row = con.execute("SELECT value FROM Adobe_variablesTable WHERE name='Adobe_DBVersion'").fetchone()
        finally:
            con.close()
        if row is None or row[0] in (None, ""):
            return None
        v = row[0]
        return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)

    def version_tested(self) -> bool:
        return self.version() in TESTED_VERSIONS

    def lock_path(self) -> Path:
        return Path(str(self.path) + ".lock")

    def wal_path(self) -> Path:
        return Path(str(self.path) + "-wal")

    def write_blockers(self) -> list[str]:
        """Reasons the catalog must not be written right now (empty list = safe)."""
        reasons = []
        if lightroom_running():
            reasons.append("Lightroom Classic is running. Quit it first.")
        if self.lock_path().exists():
            reasons.append(f"The catalog is locked ({self.lock_path().name} exists). Quit Lightroom, or delete the lock file if Lightroom crashed.")
        wal = self.wal_path()
        if wal.exists() and wal.stat().st_size > 0:
            reasons.append("The catalog has unsaved changes in its -wal file. Open and quit Lightroom once, then try again.")
        return reasons

    # ---- reading ------------------------------------------------------
    def open_readonly(self) -> sqlite3.Connection:
        uri = "file:" + quote(str(self.path)) + "?immutable=1"
        return sqlite3.connect(uri, uri=True)

    def snapshot(self) -> CatalogSnapshot:
        st = self.path.stat()
        con = self.open_readonly()
        try:
            roots = {
                rid: Root(rid, with_slash(nfc(p)), nfc(n or ""))
                for rid, p, n in con.execute("SELECT id_local, absolutePath, name FROM AgLibraryRootFolder")
            }
            folders: dict[int, Folder] = {}
            for fid, rid, p in con.execute("SELECT id_local, rootFolder, pathFromRoot FROM AgLibraryFolder"):
                root = roots.get(rid)
                if root is None:
                    continue  # orphan row: not ours to touch
                p = nfc(p or "")
                folders[fid] = Folder(fid, rid, p, root.path + p)
            for folder_id, base, ext in con.execute("SELECT folder, baseName, extension FROM AgLibraryFile"):
                f = folders.get(folder_id)
                if f is not None:
                    f.files.append(nfc(f"{base}.{ext}" if ext else base))
        finally:
            con.close()
        return CatalogSnapshot(roots, folders, st.st_mtime, st.st_size)

    # ---- writing ------------------------------------------------------
    def backup_dir(self) -> Path:
        return self.path.parent / BACKUP_DIR_NAME

    def backup(self, stamp: str) -> Path:
        """Full copy of the catalog file. On APFS this is an instant clone."""
        d = self.backup_dir()
        d.mkdir(exist_ok=True)
        dest = d / f"{self.path.stem} {stamp}.lrcat"
        r = subprocess.run(["cp", "-c", str(self.path), str(dest)], capture_output=True)
        if r.returncode != 0:
            shutil.copy2(self.path, dest)
        if dest.stat().st_size != self.path.stat().st_size:
            raise CatalogError(f"Backup looks incomplete: {dest}")
        return dest

    def open_readwrite(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.path), isolation_level=None, timeout=5)
        con.execute("PRAGMA foreign_keys=OFF")
        # Names are compared in NFC form everywhere in this tool, but the catalog may hold them
        # decomposed (NFD), as macOS often writes accented letters. NFC() lets SQL compare the same way.
        con.create_function("NFC", 1, lambda v: nfc(v) if isinstance(v, str) else v, deterministic=True)
        return con

    @staticmethod
    def close_writer(con: sqlite3.Connection) -> None:
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()

    def quick_check(self) -> str:
        con = sqlite3.connect(str(self.path))
        try:
            rows = con.execute("PRAGMA quick_check").fetchall()
        finally:
            con.close()
        return "ok" if rows == [("ok",)] else "; ".join(r[0] for r in rows[:5])

    def restore(self, backup: Path) -> None:
        for p in (self.wal_path(), Path(str(self.path) + "-shm")):
            if p.exists():
                p.unlink()
        r = subprocess.run(["cp", "-c", str(backup), str(self.path)], capture_output=True)
        if r.returncode != 0:
            shutil.copy2(backup, self.path)


def new_ids(con: sqlite3.Connection, count: int) -> list[int]:
    """Take ids from Lightroom's catalog-wide counter (it holds the next free id)."""
    row = con.execute("SELECT value FROM Adobe_variablesTable WHERE name='Adobe_entityIDCounter'").fetchone()
    if row is None:
        raise CatalogError("Lightroom's id counter (Adobe_entityIDCounter) is missing from this catalog.")
    start = int(float(row[0]))
    for t in ("AgLibraryRootFolder", "AgLibraryFolder"):
        mx = con.execute(f"SELECT MAX(id_local) FROM {t}").fetchone()[0] or 0
        start = max(start, mx + 1)
    con.execute("UPDATE Adobe_variablesTable SET value=? WHERE name='Adobe_entityIDCounter'", (float(start + count),))
    return list(range(start, start + count))


def new_global_id() -> str:
    return str(uuid.uuid4()).upper()


def timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H%M%S")
