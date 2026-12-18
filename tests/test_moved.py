"""Moved photos: tests on a synthetic catalog with the real AgLibraryFile columns and fake drives.

Run: python3 -m unittest discover -s tests   (from the project folder)
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lrc_relink import applier, catalog as catmod, planner  # noqa: E402
from lrc_relink.catalog import Catalog  # noqa: E402
from lrc_relink.moved import EPOCH  # noqa: E402

SCHEMA = """
CREATE TABLE Adobe_variablesTable (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, name, type NOT NULL DEFAULT '', value NOT NULL DEFAULT '');
CREATE TABLE AgLibraryRootFolder (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, absolutePath UNIQUE NOT NULL DEFAULT '', name NOT NULL DEFAULT '', relativePathFromCatalog);
CREATE TABLE AgLibraryFolder (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, parentId INTEGER, pathFromRoot NOT NULL DEFAULT '', rootFolder INTEGER NOT NULL DEFAULT 0, visibility INTEGER);
CREATE UNIQUE INDEX index_AgLibraryFolder_rootFolderAndPath ON AgLibraryFolder( rootFolder, pathFromRoot );
CREATE TABLE AgLibraryFile (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, baseName NOT NULL DEFAULT '', errorMessage, errorTime,
    extension NOT NULL DEFAULT '', externalModTime, folder INTEGER NOT NULL DEFAULT 0, idx_filename NOT NULL DEFAULT '', importHash,
    lc_idx_filename NOT NULL DEFAULT '', lc_idx_filenameExtension NOT NULL DEFAULT '', md5, modTime, originalFilename NOT NULL DEFAULT '', sidecarExtensions);
CREATE UNIQUE INDEX index_AgLibraryFile_nameAndFolder ON AgLibraryFile( lc_idx_filename, folder );
CREATE TABLE Adobe_images (id_local INTEGER PRIMARY KEY, id_global UNIQUE NOT NULL, masterImage INTEGER, rootFile INTEGER NOT NULL DEFAULT 0);
CREATE TABLE AgLibraryFolderStackImage (id_local INTEGER PRIMARY KEY, collapsed INTEGER NOT NULL DEFAULT 0, image INTEGER NOT NULL DEFAULT 0, position NOT NULL DEFAULT '', stack INTEGER NOT NULL DEFAULT 0);
"""

T0 = 1_700_000_000  # modification time of every test photo unless a test says otherwise


class Fixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lrc-moved-test-"))
        self.vol = str(self.tmp / "Volumes") + "/"
        catmod.VOLUMES_DIR = self.vol
        self.next_id = 100
        self.cat_path = self.tmp / "Catalogs" / "Test.lrcat"
        self.cat_path.parent.mkdir()
        self.con = sqlite3.connect(self.cat_path)
        self.con.executescript(SCHEMA)
        self.roots, self.folders, self.files, self.images = {}, {}, {}, {}
        for name in ("SSD", "Archive"):
            (Path(self.vol) / name).mkdir(parents=True)
            rid = self.id()
            self.con.execute("INSERT INTO AgLibraryRootFolder VALUES (?,?,?,?,NULL)", (rid, f"R{rid}", f"{self.vol}{name}/", name))
            self.roots[name] = rid
            self.con.execute("INSERT INTO AgLibraryFolder (id_local,id_global,pathFromRoot,rootFolder) VALUES (?,?,?,?)",
                             (self.id(), f"F{self.next_id}", "", rid))
        (Path(self.vol) / "Archive2").mkdir()

    def id(self):
        self.next_id += 1
        return self.next_id

    def disk(self, rel, files, mtime=T0):
        d = Path(self.vol) / rel
        d.mkdir(parents=True, exist_ok=True)
        for f in files:
            (d / f).write_text("x")
            os.utime(d / f, (mtime, mtime))

    def folder(self, root, path, files=(), camera=None, mtime=T0):
        """Catalog a folder and all its parents; files are catalogued as imported at mtime, 1 byte."""
        parts = [p for p in path.split("/") if p]
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i]) + "/"
            if (root, sub) not in self.folders:
                fid = self.id()
                self.con.execute("INSERT INTO AgLibraryFolder (id_local,id_global,pathFromRoot,rootFolder) VALUES (?,?,?,?)",
                                 (fid, f"F{fid}", sub, self.roots[root]))
                self.folders[(root, sub)] = fid
        fid = self.folders[(root, path)]
        for f in files:
            b, e = f.rsplit(".", 1)
            file_id = self.id()
            cam = (camera or {}).get(f, f)
            self.con.execute(
                """INSERT INTO AgLibraryFile (id_local,id_global,baseName,extension,folder,idx_filename,importHash,lc_idx_filename,
                   lc_idx_filenameExtension,modTime,originalFilename) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (file_id, f"FI{file_id}", b, e, fid, f, f"{mtime - EPOCH}:{cam}:1", f.lower(), e.lower(), float(mtime - EPOCH), cam))
            img = self.id()
            self.con.execute("INSERT INTO Adobe_images VALUES (?,?,NULL,?)", (img, f"I{img}", file_id))
            self.files[(root, path, f)] = file_id
            self.images[(root, path, f)] = img

    def stack(self, members):
        sid = self.id()
        for pos, m in enumerate(members, 1):
            self.con.execute("INSERT INTO AgLibraryFolderStackImage (id_local, image, position, stack) VALUES (?,?,?,?)",
                             (self.id(), self.images[m], pos, sid))

    def done(self):
        self.con.execute("INSERT INTO Adobe_variablesTable VALUES (1,'V1','Adobe_entityIDCounter','',?)", (float(self.next_id + 1),))
        self.con.execute("INSERT INTO Adobe_variablesTable VALUES (2,'V2','Adobe_DBVersion','','1504001')")
        self.con.commit()
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.close()
        self.catalog = Catalog(self.cat_path)
        return self

    def tables(self):
        con = sqlite3.connect(self.cat_path)
        out = (con.execute("SELECT * FROM AgLibraryRootFolder ORDER BY id_local").fetchall(),
               con.execute("SELECT * FROM AgLibraryFolder ORDER BY id_local").fetchall(),
               con.execute("SELECT * FROM AgLibraryFile ORDER BY id_local").fetchall())
        con.close()
        return out

    def file_path(self, file_id):
        con = sqlite3.connect(self.cat_path)
        p = applier._file_path(con, file_id)
        con.close()
        return p

    def cleanup(self):
        shutil.rmtree(self.tmp)
        catmod.VOLUMES_DIR = "/Volumes/"


class MovedTest(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.v = self.fx.vol
        self.src = [f"{self.v}SSD/"]
        self.dst = [f"{self.v}Archive/", f"{self.v}Archive2/"]

    def tearDown(self):
        self.fx.cleanup()

    def scan(self, whole_drive=False):
        return planner.scan(self.fx.catalog, self.src, self.dst, whole_drive=whole_drive)

    def item(self, res, label):
        return next(i for i in res.items if i.label == label)

    def apply(self, res, picks, whole_drive=False):
        appr = []
        for label, renamed in picks.items():
            it = self.item(res, label)
            o = it.option(None)
            appr.append({"key": it.key, "destination": o.destination, "status": o.status, "renamed": renamed,
                         "moved": o.moved_found + (o.moved_renamed if renamed else 0)})
        return applier.apply(self.fx.catalog, appr, self.src, self.dst, res.mtime, res.size, whole_drive=whole_drive)

    def undo_last(self):
        return applier.undo(self.fx.catalog, applier.list_logs(self.fx.catalog)[0]["path"])

    def test_doubled_folder_found_inside_project(self):
        """Photos catalogued in Syn/Photos/RAW/Syn/Photos/RAW/ (a folder copied into itself), on the archive in Syn/Photos/RAW/."""
        fx = self.fx
        fx.folder("SSD", "Syn/Photos/RAW/", ["s3.jpg"])
        fx.folder("SSD", "Syn/Photos/RAW/Syn/Photos/RAW/", ["s1.ARW", "s2.ARW"])
        fx.disk("Archive/Syn/Photos/RAW", ["s1.ARW", "s2.ARW", "s1.xmp"])
        fx.done()
        before = fx.tables()
        res = self.scan()
        it = self.item(res, "Syn")
        o = it.option(None)
        self.assertEqual((it.status, o.verified, o.total, o.moved_found, o.moved_not_found), ("partial", 0, 3, 2, 1))
        self.assertEqual(o.missing_files, ["Photos/RAW/s3.jpg"])
        self.assertEqual(o.moved[0], {"from": "Photos/RAW/Syn/Photos/RAW/s1.ARW", "to": "Photos/RAW/s1.ARW", "renamed": False})

        out = self.apply(res, {"Syn": False})
        self.assertEqual((out["integrity"], out["photos_moved"], out["files_found_after"], out["files_expected_after"]), ("ok", 2, 2, 2))
        raw = fx.folders[("SSD", "Syn/Photos/RAW/")]
        con = sqlite3.connect(fx.cat_path)
        self.assertEqual(sorted(r[0] for r in con.execute("SELECT baseName FROM AgLibraryFile WHERE folder=?", (raw,))), ["s1", "s2", "s3"])
        con.close()
        self.assertEqual(fx.file_path(fx.files[("SSD", "Syn/Photos/RAW/Syn/Photos/RAW/", "s1.ARW")]), f"{self.v}Archive/Syn/Photos/RAW/s1.ARW")
        self.assertEqual(out["folders_created"], 0)

        u = self.undo_last()
        self.assertEqual(u["integrity"], "ok")
        self.assertEqual(fx.tables()[1:], before[1:])

    def test_renamed_subfolder_after_relink_moves_the_folder(self):
        """A project already on the archive: Xperia/2022_11_05 renamed to Xperia/2022-11-05 in the Finder."""
        fx = self.fx
        fx.folder("Archive", "Pol/Photos/Xperia/2022_11_05/", ["x1.JPG", "x2.JPG"])
        fx.folder("Archive", "Pol/Photos/", ["p1.ARW"])
        fx.disk("Archive/Pol/Photos", ["p1.ARW"])
        fx.disk("Archive/Pol/Photos/Xperia/2022-11-05", ["x1.JPG"])
        fx.disk("Archive/Pol/Photos/Xperia/2022-11-05", ["x2.JPG"], mtime=T0 + 3600)  # metadata written: newer, same size
        fx.done()
        res = self.scan()
        it = self.item(res, "Pol")
        o = it.option(None)
        self.assertEqual((it.status, o.moved_found, o.moved_folder_files, len(o.moves), len(o.file_moves)), ("moved", 2, 2, 1, 0))
        out = self.apply(res, {"Pol": False})
        self.assertEqual((out["files_found_after"], out["files_expected_after"], out["folders_created"]), (2, 2, 0))
        snap = fx.catalog.snapshot()
        self.assertEqual(snap.folders[fx.folders[("Archive", "Pol/Photos/Xperia/2022_11_05/")]].full_path,
                         f"{self.v}Archive/Pol/Photos/Xperia/2022-11-05/")

    def test_camera_name_copies_only_when_ticked(self):
        """Catalogued as 20240720-D1.ARW (renamed at import); only a copy under the camera's name D1.ARW is left, in To Select/."""
        fx = self.fx
        fx.folder("Archive", "Moo/RAW/", ["20240720-D1.ARW", "20240720-D2.ARW", "keep.ARW"])
        fx.disk("Archive/Moo/RAW", ["keep.ARW"])
        fx.disk("Archive/Moo/To Select/RX1", ["D1.ARW"])
        fx.disk("Archive/Moo/To Select/RX1", ["D2.ARW"], mtime=T0 + 1)  # a burst neighbour: same size, other second... still within 2 s
        fx.done()
        before = fx.tables()
        res = self.scan()
        o = self.item(res, "Moo").option(None)
        self.assertEqual((o.moved_found, o.moved_renamed), (0, 2))
        out = self.apply(res, {"Moo": False})
        self.assertEqual(out["applied"], [])
        self.assertIn("Nothing to relink", out["skipped"][0]["reason"])

        res = self.scan()
        out = self.apply(res, {"Moo": True})
        self.assertEqual((out["photos_moved"], out["folders_created"], out["files_found_after"]), (2, 2, 2))
        fid = fx.files[("Archive", "Moo/RAW/", "20240720-D1.ARW")]
        self.assertEqual(fx.file_path(fid), f"{self.v}Archive/Moo/To Select/RX1/D1.ARW")
        con = sqlite3.connect(fx.cat_path)
        row = con.execute("SELECT baseName, idx_filename, lc_idx_filename, originalFilename FROM AgLibraryFile WHERE id_local=?", (fid,)).fetchone()
        con.close()
        self.assertEqual(row, ("D1", "D1.ARW", "d1.arw", "20240720-D1.ARW"))
        self.undo_last()
        self.assertEqual(fx.tables()[1:], before[1:])

    def test_burst_neighbour_is_not_a_match(self):
        """Same size and same second, but another frame: never matched under a different name."""
        fx = self.fx
        fx.folder("Archive", "Dec/RAW/", ["20241029-AS300449.ARW"], camera={"20241029-AS300449.ARW": "AS300449.ARW"})
        fx.disk("Archive/Dec/RAW", ["20241029-AS300450.ARW"])
        fx.done()
        res = self.scan()
        self.assertFalse(any(i.label == "Dec" for i in res.items))

    def test_file_already_in_catalog_several_places_and_stacks(self):
        fx = self.fx
        # a copy that another catalog entry already uses
        fx.folder("Archive", "Z/a/", ["f1.ARW"])
        fx.folder("Archive", "Z/b/", ["f1.ARW"])
        fx.disk("Archive/Z/b", ["f1.ARW"])
        # two copies: never guessed
        fx.folder("Archive", "Q/RAW/", ["q1.ARW"])
        fx.disk("Archive/Q/x", ["q1.ARW"])
        fx.disk("Archive/Q/y", ["q1.ARW"])
        # a stack whose other photo stays where it is
        fx.folder("Archive", "S/RAW/", ["k1.ARW", "k2.ARW"])
        fx.disk("Archive/S/RAW", ["k2.ARW"])
        fx.disk("Archive/S/Other", ["k1.ARW"])
        fx.stack([("Archive", "S/RAW/", "k1.ARW"), ("Archive", "S/RAW/", "k2.ARW")])
        fx.done()
        res = self.scan()
        z, q, st = (self.item(res, n).option(None) for n in ("Z", "Q", "S"))
        self.assertEqual((z.moved_found, z.moved_skipped_count), (0, 1))
        self.assertIn("already in the catalog", z.moved_skipped[0])
        self.assertEqual((q.moved_found, q.moved_several_count), (0, 1))
        self.assertEqual((st.moved_found, st.moved_skipped_count), (0, 1))
        self.assertIn("stack", st.moved_skipped[0])

    def test_whole_drive_search_for_project_not_found(self):
        """A video project gone from the SSD, its folder now inside a library folder on another archive drive."""
        fx = self.fx
        fx.folder("SSD", "Vids/2019 SF/Thumbs/", ["t1.jpg", "t2.jpg"])
        fx.disk("Archive2/Libraries/2019 SF/Thumbs", ["t1.jpg", "t2.jpg"])
        fx.disk("Archive2/Libraries/other", ["t1.jpg"], mtime=T0 + 86400)  # same name, other day: not a match
        fx.done()
        before = fx.tables()
        res = self.scan()
        self.assertEqual(self.item(res, "Vids").status, "not_found")
        res = self.scan(whole_drive=True)
        it = self.item(res, "Vids")
        o = it.option(None)
        self.assertEqual((it.status, o.moved_found, o.moved_folder_files, len(o.moves)), ("moved", 2, 2, 1))
        out = self.apply(res, {"Vids": False}, whole_drive=True)
        self.assertEqual((out["integrity"], out["files_found_after"], out["files_expected_after"]), ("ok", 2, 2))
        self.assertEqual([r["path"] for r in out["roots_created"]], [f"{self.v}Archive2/"])
        self.assertEqual(out["folders_created"], 2)  # Libraries/ and Libraries/2019 SF/, as Lightroom keeps parents
        self.undo_last()
        self.assertEqual(fx.tables(), before)

    def test_one_file_never_relinked_for_two_photos(self):
        """The same photo catalogued in two projects: only the first row gets the file."""
        fx = self.fx
        fx.folder("SSD", "One/", ["dup.ARW"])
        fx.folder("SSD", "Two/", ["dup.ARW"])
        fx.disk("Archive/Library/x", ["dup.ARW"])
        fx.done()
        res = self.scan(whole_drive=True)
        one, two = self.item(res, "One").option(None), self.item(res, "Two").option(None)
        self.assertEqual((one.moved_found, two.moved_found, two.moved_skipped_count), (1, 0, 1))
        self.assertIn("another photo in this preview", two.moved_skipped[0])

    def test_drive_that_died_relinks_to_its_replacement(self):
        """The SSD is gone for good; its projects were restored from a backup onto Archive2, a drive with another name."""
        fx = self.fx
        fx.folder("SSD", "Proj/RAW/", ["a.ARW", "b.ARW"])
        fx.disk("Archive2/Proj/RAW", ["a.ARW", "b.ARW"])
        fx.done()
        os.rmdir(f"{self.v}SSD")
        before = fx.tables()
        self.assertEqual(planner.scan(fx.catalog, None, self.dst).items, [])  # not connected: left alone
        self.src = [f"{self.v}SSD/"]
        res = self.scan()
        it = self.item(res, "Proj")
        self.assertEqual((it.status, it.option(None).destination), ("ready", f"{self.v}Archive2/Proj/"))
        out = self.apply(res, {"Proj": False})
        self.assertEqual((out["integrity"], out["files_found_after"], out["files_expected_after"]), ("ok", 2, 2))
        self.assertEqual(fx.file_path(fx.files[("SSD", "Proj/RAW/", "a.ARW")]), f"{self.v}Archive2/Proj/RAW/a.ARW")
        self.undo_last()
        self.assertEqual(fx.tables(), before)

    def test_moved_photos_revalidated(self):
        fx = self.fx
        fx.folder("SSD", "Syn/Photos/RAW/Syn/", ["s1.ARW"])
        fx.folder("SSD", "Syn/Photos/RAW/", ["s2.ARW"])
        fx.disk("Archive/Syn/Photos/RAW", ["s1.ARW", "s2.ARW"])
        fx.done()
        res = self.scan()
        os.remove(f"{self.v}Archive/Syn/Photos/RAW/s1.ARW")
        before = fx.tables()
        out = self.apply(res, {"Syn": False})
        self.assertEqual(out["applied"], [])
        self.assertIn("changed since the preview", out["skipped"][0]["reason"])
        self.assertEqual(fx.tables(), before)


if __name__ == "__main__":
    unittest.main()


class DecomposedMovedTest(unittest.TestCase):
    setUp, tearDown, scan, undo_last = MovedTest.setUp, MovedTest.tearDown, MovedTest.scan, MovedTest.undo_last
    """Catalog names stored decomposed (NFD), disk names composed (NFC): folder and photo moves must still apply."""

    def test_moved_photos_with_decomposed_names(self):
        import unicodedata
        D = lambda s: unicodedata.normalize("NFD", s)
        fx = self.fx
        proj, f1, f2 = "GāzeLV", "Bērnu-1.dng", "Bērnu-2.dng"
        fx.folder("SSD", D(f"{proj}/Photos/RAW/"), [D("s3.jpg")])
        fx.folder("SSD", D(f"{proj}/Photos/RAW/{proj}/Photos/RAW/"), [D(f1), D(f2)])
        fx.disk(f"Archive/{proj}/Photos/RAW", [f1, f2])
        fx.done()
        res = self.scan()
        it = next(i for i in res.items if unicodedata.normalize("NFC", i.label) == proj)
        o = it.option(None)
        self.assertEqual(o.moved_found, 2)
        appr = [{"key": it.key, "destination": o.destination, "status": o.status, "renamed": False, "moved": o.moved_found}]
        out = applier.apply(fx.catalog, appr, self.src, self.dst, res.mtime, res.size)
        self.assertEqual((out["integrity"], out["photos_moved"], out["files_expected_after"]), ("ok", 2, 2))
        if sys.platform == "darwin":   # APFS/HFS+ treat NFC and NFD names as the same file; Linux file systems don't
            self.assertEqual(out["files_found_after"], 2)
        u = self.undo_last()
        self.assertEqual(u["integrity"], "ok")
