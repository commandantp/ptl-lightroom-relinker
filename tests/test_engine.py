"""End-to-end tests on a small synthetic catalog and fake drives.

Run: python3 -m unittest discover -s tests   (from the project folder)
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lrc_relink import applier, catalog as catmod, planner  # noqa: E402
from lrc_relink.catalog import Catalog, CatalogError  # noqa: E402

SCHEMA = """
CREATE TABLE Adobe_variablesTable (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, name, type NOT NULL DEFAULT '', value NOT NULL DEFAULT '');
CREATE TABLE AgLibraryRootFolder (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, absolutePath UNIQUE NOT NULL DEFAULT '', name NOT NULL DEFAULT '', relativePathFromCatalog);
CREATE TABLE AgLibraryFolder (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, parentId INTEGER, pathFromRoot NOT NULL DEFAULT '', rootFolder INTEGER NOT NULL DEFAULT 0, visibility INTEGER);
CREATE UNIQUE INDEX index_AgLibraryFolder_rootFolderAndPath ON AgLibraryFolder( rootFolder, pathFromRoot );
CREATE TABLE AgLibraryFile (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, baseName NOT NULL DEFAULT '', extension NOT NULL DEFAULT '', folder INTEGER NOT NULL DEFAULT 0, lc_idx_filename NOT NULL DEFAULT '');
CREATE TABLE Adobe_images (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, masterImage INTEGER, rootFile INTEGER NOT NULL DEFAULT 0);
"""


class Fixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lrc-relink-test-"))
        self.vol = str(self.tmp / "Volumes") + "/"
        catmod.VOLUMES_DIR = self.vol
        self.next_id = 100

        def mk(rel, files=()):
            d = Path(self.vol) / rel
            d.mkdir(parents=True, exist_ok=True)
            for f in files:
                (d / f).write_text("x")

        mk("SSD/Chicago", ["c1.ARW"])
        mk("SSD/Tokyo", ["t1.ARW"])
        mk("Archive/Paris/Photos/RAW", ["p1.ARW", "p2.ARW"])
        mk("Archive/London", ["l1.ARW"])          # l2 missing -> partial
        mk("Archive/Rome", ["r1.ARW"])
        mk("Archive/Dup", ["d1.ARW"])
        mk("Archive2/Rome", ["r1.ARW"])           # Rome on two drives -> ambiguous
        mk("Archive2/Oslo", ["o1.ARW"])           # only on a drive not yet in the catalog

        self.cat_path = self.tmp / "Catalogs" / "Test.lrcat"
        self.cat_path.parent.mkdir()
        con = sqlite3.connect(self.cat_path)
        con.executescript(SCHEMA)
        con.execute("PRAGMA journal_mode=WAL")
        self.roots = {}
        for name in ("SSD", "Archive", "Offline"):
            rid = self.id()
            con.execute("INSERT INTO AgLibraryRootFolder VALUES (?,?,?,?,NULL)", (rid, f"R{rid}", f"{self.vol}{name}/", name))
            self.roots[name] = rid
            con.execute("INSERT INTO AgLibraryFolder (id_local,id_global,pathFromRoot,rootFolder) VALUES (?,?,?,?)", (self.id(), f"F{self.next_id}", "", rid))
        self.folders = {}

        def folder(root, path, files=()):
            fid = self.id()
            con.execute("INSERT INTO AgLibraryFolder (id_local,id_global,pathFromRoot,rootFolder) VALUES (?,?,?,?)", (fid, f"F{fid}", path, self.roots[root]))
            self.folders[(root, path)] = fid
            for f in files:
                b, e = f.rsplit(".", 1)
                file_id = self.id()
                con.execute("INSERT INTO AgLibraryFile (id_local,id_global,baseName,extension,folder,lc_idx_filename) VALUES (?,?,?,?,?,?)", (file_id, f"FI{file_id}", b, e, fid, f.lower()))
                con.execute("INSERT INTO Adobe_images VALUES (?,?,NULL,?)", (self.id(), f"I{file_id}", file_id))

        folder("SSD", "Chicago/", ["c1.ARW"])
        folder("SSD", "Tokyo/", ["t1.ARW"])
        folder("SSD", "Paris/")
        folder("SSD", "Paris/Photos/")
        folder("SSD", "Paris/Photos/RAW/", ["p1.ARW", "p2.ARW"])
        folder("SSD", "London/", ["l1.ARW", "l2.ARW"])
        folder("SSD", "Rome/", ["r1.ARW"])
        folder("SSD", "Oslo/", ["o1.ARW"])
        folder("SSD", "Berlin/", ["b1.ARW"])
        folder("SSD", "Dup/", ["d1.ARW"])
        folder("Archive", "Dup/")
        folder("Offline", "Old/", ["x1.ARW"])
        con.execute("INSERT INTO Adobe_variablesTable VALUES (1,'V1','Adobe_entityIDCounter','',?)", (float(self.next_id),))
        con.execute("INSERT INTO Adobe_variablesTable VALUES (2,'V2','Adobe_DBVersion','','1504001')")
        con.commit()
        con.close()
        self.catalog = Catalog(self.cat_path)

    def id(self):
        self.next_id += 1
        return self.next_id

    def folder_table(self):
        con = sqlite3.connect(self.cat_path)
        rows = con.execute("SELECT id_local, rootFolder, pathFromRoot FROM AgLibraryFolder ORDER BY id_local").fetchall()
        roots = con.execute("SELECT id_local, absolutePath FROM AgLibraryRootFolder ORDER BY id_local").fetchall()
        con.close()
        return rows, roots

    def cleanup(self):
        shutil.rmtree(self.tmp)
        catmod.VOLUMES_DIR = "/Volumes/"


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.src = [f"{self.fx.vol}SSD/"]
        self.dst = [f"{self.fx.vol}Archive/", f"{self.fx.vol}Archive2/"]

    def tearDown(self):
        self.fx.cleanup()

    def scan(self):
        return planner.scan(self.fx.catalog, self.src, self.dst)

    def approvals(self, res, picks):
        out = []
        for label, dest in picks.items():
            it = next(i for i in res.items if i.label == label)
            opt = it.option(dest)
            out.append({"key": it.key, "destination": opt.destination, "status": opt.status})
        return out

    def test_scan_statuses(self):
        res = self.scan()
        st = {i.label: i.status for i in res.items}
        self.assertEqual(st, {"Paris": "ready", "London": "partial", "Rome": "ambiguous", "Oslo": "ready",
                              "Berlin": "not_found", "Dup": "conflict"})
        paris = res.item(f"{self.fx.vol}SSD/Paris/")
        self.assertEqual((paris.folders, paris.files, paris.options[0].verified), (3, 2, 2))
        london = next(i for i in res.items if i.label == "London").options[0]
        self.assertEqual(london.missing_files, ["l2.ARW"])
        self.assertEqual([o["root"] for o in res.offline], [f"{self.fx.vol}Offline/"])
        oslo = next(i for i in res.items if i.label == "Oslo").options[0]
        self.assertIsNone(oslo.moves[0].new_root_id)

    def test_apply_and_undo(self):
        original = self.fx.folder_table()
        res = self.scan()
        appr = self.approvals(res, {"Paris": None, "London": None, "Oslo": None, "Rome": f"{self.fx.vol}Archive2/Rome/"})
        out = applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size)
        self.assertEqual(out["integrity"], "ok")
        self.assertEqual(len(out["applied"]), 4)
        self.assertEqual(out["files_found_after"], out["files_expected_after"])
        self.assertEqual(out["files_expected_after"], 2 + 1 + 1 + 1)
        wal = Path(str(self.fx.cat_path) + "-wal")  # macOS's own SQLite keeps an empty one
        self.assertTrue(not wal.exists() or wal.stat().st_size == 0)

        snap = self.fx.catalog.snapshot()
        path = {fid: f.full_path for fid, f in snap.folders.items()}
        F = self.fx.folders
        self.assertEqual(path[F[("SSD", "Paris/Photos/RAW/")]], f"{self.fx.vol}Archive/Paris/Photos/RAW/")
        self.assertEqual(snap.folders[F[("SSD", "Paris/")]].root_id, self.fx.roots["Archive"])
        self.assertEqual(path[F[("SSD", "London/")]], f"{self.fx.vol}Archive/London/")
        self.assertEqual(path[F[("SSD", "Oslo/")]], f"{self.fx.vol}Archive2/Oslo/")
        self.assertEqual(path[F[("SSD", "Rome/")]], f"{self.fx.vol}Archive2/Rome/")
        # untouched
        self.assertEqual(path[F[("SSD", "Chicago/")]], f"{self.fx.vol}SSD/Chicago/")
        self.assertEqual(path[F[("SSD", "Berlin/")]], f"{self.fx.vol}SSD/Berlin/")
        self.assertEqual(path[F[("Offline", "Old/")]], f"{self.fx.vol}Offline/Old/")
        # exactly one new root (Archive2) with its own folder row, ids from the counter
        new_roots = [r for r in snap.roots.values() if r.path == f"{self.fx.vol}Archive2/"]
        self.assertEqual(len(new_roots), 1)
        con = sqlite3.connect(self.fx.cat_path)
        counter = con.execute("SELECT value FROM Adobe_variablesTable WHERE name='Adobe_entityIDCounter'").fetchone()[0]
        con.close()
        self.assertGreater(counter, new_roots[0].id)
        self.assertTrue(Path(out["backup"]).exists())
        self.assertTrue(Path(out["log"]["csv"]).exists())

        # undo puts everything back and removes the added drive folder
        logs = applier.list_logs(self.fx.catalog)
        self.assertEqual(len(logs), 1)
        u = applier.undo(self.fx.catalog, logs[0]["path"])
        self.assertEqual(u["integrity"], "ok")
        self.assertEqual(u["reverted"], len(json.loads(Path(logs[0]["path"]).read_text())["folder_moves"]))
        self.assertEqual(self.fx.folder_table(), original)
        self.assertTrue(applier.list_logs(self.fx.catalog)[0]["undone"])

    def test_revalidation_skips_changed_items(self):
        res = self.scan()
        appr = self.approvals(res, {"Paris": None, "Oslo": None})
        os.remove(f"{self.fx.vol}Archive/Paris/Photos/RAW/p2.ARW")   # disappears after the preview
        out = applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size)
        self.assertEqual([p["project"] for p in out["applied"]], ["Oslo"])
        self.assertEqual(len(out["skipped"]), 1)
        self.assertIn("no longer on the destination", out["skipped"][0]["reason"])

    def test_source_back_on_ssd_is_skipped(self):
        res = self.scan()
        appr = self.approvals(res, {"Paris": None})
        (Path(self.fx.vol) / "SSD/Paris").mkdir()
        out = applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size)
        self.assertEqual(out["applied"], [])
        self.assertIn("No longer missing", out["skipped"][0]["reason"])

    def test_refuses_when_catalog_changed_or_locked(self):
        res = self.scan()
        appr = self.approvals(res, {"Paris": None})
        before = self.fx.folder_table()
        time.sleep(0.01)
        os.utime(self.fx.cat_path)
        with self.assertRaises(CatalogError):
            applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size)
        res = self.scan()
        Path(str(self.fx.cat_path) + ".lock").write_text("")
        with self.assertRaises(CatalogError):
            applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size)
        self.assertEqual(self.fx.folder_table(), before)

    def test_untested_catalog_version_needs_consent(self):
        con = sqlite3.connect(self.fx.cat_path)
        con.execute("UPDATE Adobe_variablesTable SET value='1300025' WHERE name='Adobe_DBVersion'")
        con.commit()
        con.close()
        self.assertEqual((self.fx.catalog.version(), self.fx.catalog.version_tested()), ("1300025", False))
        res = self.scan()
        appr = self.approvals(res, {"Paris": None})
        before = self.fx.folder_table()
        with self.assertRaises(CatalogError) as e:
            applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size)
        self.assertIn("1300025", str(e.exception))
        self.assertEqual(self.fx.folder_table(), before)
        out = applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size, allow_untested=True)
        self.assertEqual(len(out["applied"]), 1)

    def test_catalog_without_known_columns_is_refused(self):
        con = sqlite3.connect(self.fx.cat_path)
        con.execute("ALTER TABLE AgLibraryFolder RENAME COLUMN pathFromRoot TO somethingElse")
        con.commit()
        con.close()
        with self.assertRaises(CatalogError):
            self.fx.catalog.validate()

    def test_conflict_and_ambiguous_without_pick_are_refused(self):
        res = self.scan()
        dup = next(i for i in res.items if i.label == "Dup")
        rome = next(i for i in res.items if i.label == "Rome")
        appr = [{"key": dup.key, "destination": dup.options[0].destination, "status": "conflict"},
                {"key": rome.key, "destination": None, "status": "ambiguous"}]
        before = self.fx.folder_table()
        out = applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size)
        self.assertEqual(out["applied"], [])
        self.assertEqual(len(out["skipped"]), 2)
        self.assertEqual(self.fx.folder_table(), before)


if __name__ == "__main__":
    unittest.main()


class DecomposedNamesTest(unittest.TestCase):
    """Catalogs written on macOS can store accented names decomposed (NFD), e.g. 'GāzeLV' as 'Ga' + U+0304 + 'zeLV'."""

    def test_relink_folder_stored_decomposed(self):
        import unicodedata
        fx = Fixture()
        try:
            nfc_name, nfd_name = "GāzeLV", unicodedata.normalize("NFD", "GāzeLV")
            self.assertNotEqual(nfc_name, nfd_name)
            # on disk (archive): composed name; in the catalog (SSD, missing): decomposed name
            d = Path(fx.vol) / "Archive" / nfc_name
            d.mkdir(parents=True)
            (d / "g1.ARW").write_text("x")
            con = sqlite3.connect(fx.cat_path)
            fid = fx.id()
            con.execute("INSERT INTO AgLibraryFolder (id_local,id_global,pathFromRoot,rootFolder) VALUES (?,?,?,?)",
                        (fid, f"F{fid}", nfd_name + "/", fx.roots["SSD"]))
            file_id = fx.id()
            con.execute("INSERT INTO AgLibraryFile (id_local,id_global,baseName,extension,folder,lc_idx_filename) VALUES (?,?,?,?,?,?)",
                        (file_id, f"FI{file_id}", "g1", "ARW", fid, "g1.arw"))
            con.execute("INSERT INTO Adobe_images VALUES (?,?,NULL,?)", (fx.id(), f"I{file_id}", file_id))
            con.execute("UPDATE Adobe_variablesTable SET value=? WHERE name='Adobe_entityIDCounter'", (float(fx.next_id),))
            con.commit(); con.close()

            src, dst = [f"{fx.vol}SSD/"], [f"{fx.vol}Archive/"]
            res = planner.scan(fx.catalog, src, dst)
            it = next(i for i in res.items if unicodedata.normalize("NFC", i.label) == nfc_name)
            self.assertEqual(it.status, "ready")
            opt = it.option(None)
            out = applier.apply(fx.catalog, [{"key": it.key, "destination": opt.destination, "status": opt.status}],
                                src, dst, res.mtime, res.size)
            self.assertEqual(out["integrity"], "ok")
            self.assertEqual(out["files_found_after"], out["files_expected_after"])
            snap = fx.catalog.snapshot()
            self.assertEqual(snap.folders[fid].full_path, f"{fx.vol}Archive/{nfc_name}/")

            u = applier.undo(fx.catalog, applier.list_logs(fx.catalog)[0]["path"])
            self.assertEqual(u["integrity"], "ok")
            snap = fx.catalog.snapshot()
            self.assertEqual(snap.folders[fid].full_path, f"{fx.vol}SSD/{nfc_name}/")
        finally:
            fx.cleanup()
