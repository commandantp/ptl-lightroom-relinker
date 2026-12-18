"""Apply approved relinks to the catalog, and undo them.

Order of operations for apply:
 1. Lightroom must be closed and the catalog unlocked.
 2. Revalidate: rescan the catalog and the drives; anything that changed since
    the preview is skipped. If the catalog file itself changed, nothing happens.
 3. Back up the catalog (an instant clone on APFS).
 4. One transaction: point the approved folder rows at the archive drive, then
    point each approved moved photo at the folder it was found in (adding that
    folder to the catalog if Lightroom does not know it yet).
 5. Check inside the transaction (counts unchanged, every moved folder and photo
    resolves to its new path); any problem rolls everything back.
 6. Commit, then SQLite's quick_check; if that fails the backup is restored.
 7. Write a change log (JSON with undo data, plus a CSV).

Photo files are never touched: the only filesystem writes are the backup and
the logs, both next to the catalog.
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
from pathlib import Path

from . import planner
from .catalog import Catalog, CatalogError, mount_point, new_global_id, new_ids, nfc, timestamp

COUNTS = {
    "photos": "SELECT COUNT(*) FROM Adobe_images",
    "virtual copies": "SELECT COUNT(*) FROM Adobe_images WHERE masterImage IS NOT NULL",
    "files": "SELECT COUNT(*) FROM AgLibraryFile",
    "develop settings": "SELECT COUNT(*) FROM Adobe_imageDevelopSettings",
    "collection memberships": "SELECT COUNT(*) FROM AgLibraryCollectionImage",
    "keywords on photos": "SELECT COUNT(*) FROM AgLibraryKeywordImage",
    "orphan folders": "SELECT COUNT(*) FROM AgLibraryFolder f LEFT JOIN AgLibraryRootFolder r ON r.id_local=f.rootFolder WHERE r.id_local IS NULL",
    "orphan files": "SELECT COUNT(*) FROM AgLibraryFile fi LEFT JOIN AgLibraryFolder f ON f.id_local=fi.folder WHERE f.id_local IS NULL",
}


def _counts(con: sqlite3.Connection) -> dict[str, int]:
    out = {}
    for name, sql in COUNTS.items():
        try:
            out[name] = con.execute(sql).fetchone()[0]
        except sqlite3.OperationalError:
            pass  # table not in this catalog version
    return out


def _relative_from_catalog(catalog: Catalog, root_path: str) -> str | None:
    """Lightroom stores a relative path for roots on the catalog's own drive."""
    if mount_point(root_path) != mount_point(str(catalog.path)):
        return None
    return os.path.relpath(root_path, catalog.path.parent).rstrip("/") + "/"


def _resolve(con: sqlite3.Connection, folder_id: int) -> str | None:
    row = con.execute(
        "SELECT r.absolutePath, f.pathFromRoot FROM AgLibraryFolder f JOIN AgLibraryRootFolder r ON r.id_local=f.rootFolder WHERE f.id_local=?",
        (folder_id,),
    ).fetchone()
    return None if row is None else row[0] + row[1]


def _create_root(con: sqlite3.Connection, catalog: Catalog, path: str, log: dict) -> int:
    root_id, row_id = new_ids(con, 2)
    name = os.path.basename(path.rstrip("/")) or path
    con.execute(
        "INSERT INTO AgLibraryRootFolder (id_local, id_global, absolutePath, name, relativePathFromCatalog) VALUES (?,?,?,?,?)",
        (root_id, new_global_id(), path, name, _relative_from_catalog(catalog, path)),
    )
    con.execute(
        "INSERT INTO AgLibraryFolder (id_local, id_global, pathFromRoot, rootFolder) VALUES (?,?,?,?)",
        (row_id, new_global_id(), "", root_id),
    )
    log["roots_created"].append({"id": root_id, "folder_row_id": row_id, "path": path, "name": name})
    return root_id


def _folder_row(con: sqlite3.Connection, root_id: int, path: str, log: dict) -> int:
    """The catalog folder for (root, path), adding it and any missing parent folders like Lightroom does."""
    row = con.execute("SELECT id_local FROM AgLibraryFolder WHERE rootFolder=? AND NFC(pathFromRoot)=?", (root_id, nfc(path))).fetchone()
    if row:
        return row[0]
    parent = os.path.dirname(path.rstrip("/"))
    if parent:
        _folder_row(con, root_id, parent + "/", log)
    (fid,) = new_ids(con, 1)
    con.execute("INSERT INTO AgLibraryFolder (id_local, id_global, pathFromRoot, rootFolder) VALUES (?,?,?,?)",
                (fid, new_global_id(), path, root_id))
    root_path = con.execute("SELECT absolutePath FROM AgLibraryRootFolder WHERE id_local=?", (root_id,)).fetchone()[0]
    log["folders_created"].append({"id": fid, "root_id": root_id, "path": path, "full": root_path + path})
    return fid


def _file_path(con: sqlite3.Connection, file_id: int) -> str | None:
    row = con.execute(
        """SELECT r.absolutePath, f.pathFromRoot, fi.baseName, fi.extension FROM AgLibraryFile fi
           JOIN AgLibraryFolder f ON f.id_local=fi.folder JOIN AgLibraryRootFolder r ON r.id_local=f.rootFolder
           WHERE fi.id_local=?""", (file_id,)).fetchone()
    if row is None:
        return None
    return row[0] + row[1] + (f"{row[2]}.{row[3]}" if row[3] else row[2])


def _approved_file_moves(opt: planner.Option, renamed: bool) -> list:
    return [fm for fm in opt.file_moves if renamed or not fm.renamed]


def apply(
    catalog: Catalog,
    approvals: list[dict],
    sources: list[str] | None,
    destinations: list[str],
    expected_mtime: float,
    expected_size: int,
    whole_drive: bool = False,
    allow_untested: bool = False,
) -> dict:
    """approvals: [{"key": project path, "destination": chosen destination, "status": status shown,
                    "moved": number of moved photos shown, "renamed": include photos found under their camera name}]"""
    blockers = catalog.write_blockers()
    if blockers:
        raise CatalogError(" ".join(blockers))
    if not allow_untested and not catalog.version_tested():
        raise CatalogError(
            f"This catalog comes from a Lightroom Classic version this tool hasn't been tested with "
            f"(catalog version {catalog.version() or 'unknown'}). Tick “Relink anyway” to go ahead.")

    st = catalog.path.stat()
    if abs(st.st_mtime - expected_mtime) > 0.001 or st.st_size != expected_size:
        raise CatalogError("The catalog changed since the preview. Scan again before relinking.")

    # 2. revalidate against a fresh scan
    fresh = planner.scan(catalog, sources, destinations, whole_drive=whole_drive)
    chosen: list[tuple[planner.Item, planner.Option, bool]] = []
    skipped = []
    for a in approvals:
        item = fresh.item(a["key"])
        label = a["key"]
        if item is None:
            skipped.append({"project": label, "reason": "No longer missing (it is back on the source drive, or gone from the catalog)."})
            continue
        opt = item.option(a.get("destination"))
        if opt is None:
            skipped.append({"project": item.label, "reason": "The destination folder is no longer there."})
            continue
        if opt.status not in (planner.READY, planner.PARTIAL, planner.MOVED):
            skipped.append({"project": item.label, "reason": f"Cannot be relinked ({opt.status}). {opt.note}".strip()})
            continue
        if a.get("status") == planner.READY and opt.status != planner.READY:
            skipped.append({"project": item.label, "reason": "Some files are no longer on the destination. Scan again and review."})
            continue
        renamed = bool(a.get("renamed"))
        if int(a.get("moved") or 0) != opt.moved_found + (opt.moved_renamed if renamed else 0):
            skipped.append({"project": item.label, "reason": "The moved photos found for it changed since the preview. Scan again and review."})
            continue
        if not opt.moves and not opt.root_updates and not _approved_file_moves(opt, renamed):
            skipped.append({"project": item.label, "reason": "Nothing to relink with the options chosen."})
            continue
        chosen.append((item, opt, renamed))

    if not chosen:
        return {"ok": True, "applied": [], "skipped": skipped, "message": "Nothing to relink."}

    stamp = timestamp()
    backup = catalog.backup(stamp)

    con = catalog.open_readwrite()
    log: dict = {
        "catalog": str(catalog.path), "time": stamp, "backup": str(backup),
        "projects": [], "folder_moves": [], "root_updates": [], "roots_created": [],
        "folders_created": [], "file_moves": [], "skipped": skipped,
    }
    try:
        con.execute("BEGIN IMMEDIATE")
        before = _counts(con)

        # roots to create, one per destination base not yet in the catalog
        bases = sorted({m.new_root_path for _, o, _ in chosen for m in o.moves if m.new_root_id is None}
                       | {fm.new_root_path for _, o, r in chosen for fm in _approved_file_moves(o, r) if fm.new_root_id is None})
        new_root_ids = {base: _create_root(con, catalog, base, log) for base in bases}

        for item, opt, renamed in chosen:
            for ru in opt.root_updates:
                name = os.path.basename(ru.new_path.rstrip("/"))
                old = con.execute("SELECT name, relativePathFromCatalog FROM AgLibraryRootFolder WHERE id_local=?", (ru.root_id,)).fetchone()
                con.execute(
                    "UPDATE AgLibraryRootFolder SET absolutePath=?, name=?, relativePathFromCatalog=? WHERE id_local=? AND NFC(absolutePath)=?",
                    (ru.new_path, name, _relative_from_catalog(catalog, ru.new_path), ru.root_id, ru.old_path),
                )
                log["root_updates"].append({"id": ru.root_id, "old_path": ru.old_path, "new_path": ru.new_path,
                                            "old_name": old[0], "old_relative": old[1]})
            for m in opt.moves:
                root_id = m.new_root_id if m.new_root_id is not None else new_root_ids[m.new_root_path]
                cur = con.execute(
                    "UPDATE AgLibraryFolder SET rootFolder=?, pathFromRoot=? WHERE id_local=? AND rootFolder=? AND NFC(pathFromRoot)=?",
                    (root_id, m.new_path, m.folder_id, m.old_root_id, m.old_path),
                )
                if cur.rowcount != 1:
                    raise CatalogError(f"Folder {m.old_full} changed during the update; nothing was written.")
                log["folder_moves"].append({
                    "project": item.label, "folder_id": m.folder_id,
                    "old_root_id": m.old_root_id, "old_path": m.old_path, "old_full": m.old_full,
                    "new_root_id": root_id, "new_path": m.new_path, "new_full": m.new_full,
                })
            log["projects"].append({"project": item.label, "from": item.key, "to": opt.destination,
                                    "status": opt.status, "folders": item.folders, "files": opt.total,
                                    "files_on_archive": opt.verified + opt.moved_folder_files,
                                    "photos_moved": len(_approved_file_moves(opt, renamed))})

        # every relinked folder needs its parent folders in the catalog, as Lightroom keeps them
        for mv in log["folder_moves"]:
            parent = os.path.dirname(mv["new_path"].rstrip("/"))
            if parent:
                _folder_row(con, mv["new_root_id"], parent + "/", log)

        # moved photos, after all folders are in place
        for item, opt, renamed in chosen:
            for fm in _approved_file_moves(opt, renamed):
                root_id = fm.new_root_id if fm.new_root_id is not None else new_root_ids[fm.new_root_path]
                root_path = con.execute("SELECT absolutePath FROM AgLibraryRootFolder WHERE id_local=?", (root_id,)).fetchone()[0]
                folder_id = _folder_row(con, root_id, fm.new_dir[len(root_path):], log)
                old = con.execute("SELECT idx_filename, lc_idx_filename, lc_idx_filenameExtension FROM AgLibraryFile WHERE id_local=?",
                                  (fm.file_id,)).fetchone()
                try:
                    if fm.renamed:
                        name = f"{fm.new_base}.{fm.new_ext}" if fm.new_ext else fm.new_base
                        cur = con.execute(
                            """UPDATE AgLibraryFile SET folder=?, baseName=?, extension=?, idx_filename=?, lc_idx_filename=?,
                               lc_idx_filenameExtension=? WHERE id_local=? AND folder=? AND NFC(baseName)=? AND NFC(extension)=?""",
                            (folder_id, fm.new_base, fm.new_ext, name, name.lower(), fm.new_ext.lower(),
                             fm.file_id, fm.folder_id, fm.old_base, fm.old_ext))
                    else:
                        cur = con.execute("UPDATE AgLibraryFile SET folder=? WHERE id_local=? AND folder=? AND NFC(baseName)=? AND NFC(extension)=?",
                                          (folder_id, fm.file_id, fm.folder_id, fm.old_base, fm.old_ext))
                except sqlite3.IntegrityError:
                    raise CatalogError(f"The catalog already has a photo at {fm.new_full}; nothing was written.") from None
                if cur.rowcount != 1:
                    raise CatalogError(f"Photo {fm.old_full} changed during the update; nothing was written.")
                log["file_moves"].append({
                    "project": item.label, "file_id": fm.file_id, "old_folder_id": fm.folder_id, "new_folder_id": folder_id,
                    "old_base": fm.old_base, "old_ext": fm.old_ext, "new_base": fm.new_base, "new_ext": fm.new_ext,
                    "old_idx": list(old) if old else None, "renamed": fm.renamed,
                    "old_full": fm.old_full, "new_full": fm.new_full,
                })

        # 5. checks before commit
        after = _counts(con)
        if after != before:
            changed = {k: (before.get(k), after.get(k)) for k in set(before) | set(after) if before.get(k) != after.get(k)}
            raise CatalogError(f"Unexpected change in catalog counts {changed}; nothing was written.")
        for mv in log["folder_moves"]:
            if nfc(_resolve(con, mv["folder_id"]) or "") != nfc(mv["new_full"]):
                raise CatalogError(f"{mv['old_full']} would not resolve to {mv['new_full']}; nothing was written.")
        for fm in log["file_moves"]:
            if nfc(_file_path(con, fm["file_id"]) or "") != nfc(fm["new_full"]):
                raise CatalogError(f"{fm['old_full']} would not resolve to {fm['new_full']}; nothing was written.")
        con.execute("COMMIT")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        con.close()
        raise
    Catalog.close_writer(con)
    log["counts"] = after

    # 6. integrity
    check = catalog.quick_check()
    log["integrity"] = check
    if check != "ok":
        catalog.restore(backup)
        log["restored_from_backup"] = True
        _write_log(catalog, log, stamp)
        raise CatalogError(f"SQLite integrity check failed after the change ({check}). The catalog was restored from the backup.")

    # disk check through the updated catalog: every file counted as found in the preview is found again
    found = 0
    ro = catalog.open_readonly()
    try:
        ids = {r[0] for mv in log["folder_moves"]
               for r in ro.execute("SELECT id_local FROM AgLibraryFile WHERE folder=?", (mv["folder_id"],))}
        ids |= {fm["file_id"] for fm in log["file_moves"]}
        for file_id in ids:
            p = _file_path(ro, file_id)
            if p and os.path.exists(p):
                found += 1
    finally:
        ro.close()
    expected = sum(p["files_on_archive"] + p["photos_moved"] for p in log["projects"])
    log["files_found_after"] = found
    log["files_expected_after"] = expected

    paths = _write_log(catalog, log, stamp)
    return {
        "ok": True,
        "applied": log["projects"],
        "skipped": skipped,
        "backup": str(backup),
        "log": paths,
        "integrity": check,
        "files_found_after": found,
        "files_expected_after": expected,
        "roots_created": log["roots_created"],
        "photos_moved": len(log["file_moves"]),
        "folders_created": len(log["folders_created"]),
    }


def _write_log(catalog: Catalog, log: dict, stamp: str, kind: str = "relink") -> dict:
    d = catalog.backup_dir()
    d.mkdir(exist_ok=True)
    base = d / f"{catalog.path.stem} {stamp} {kind}"
    jp = base.with_suffix(".json")
    jp.write_text(json.dumps(log, indent=2, ensure_ascii=False))
    cp = base.with_suffix(".csv")
    with cp.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["project", "folder id", "old path", "new path"])
        for m in log.get("folder_moves", []):
            w.writerow([m["project"], m["folder_id"], m["old_full"], m["new_full"]])
        for r in log.get("root_updates", []):
            w.writerow(["(root folder)", r["id"], r["old_path"], r["new_path"]])
        for fm in log.get("file_moves", []):
            w.writerow([fm["project"], f"photo {fm['file_id']}", fm["old_full"], fm["new_full"]])
        for fc in log.get("folders_created", []):
            w.writerow(["(folder added)", fc["id"], "", fc["full"]])
    return {"json": str(jp), "csv": str(cp)}


def list_logs(catalog: Catalog) -> list[dict]:
    d = catalog.backup_dir()
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob(f"{catalog.path.stem} * relink.json"), reverse=True):
        try:
            data = json.loads(p.read_text())
        except Exception:
            continue
        undone = p.with_name(p.name.replace(" relink.json", " undo.json")).exists()
        out.append({"path": str(p), "time": data.get("time"), "projects": len(data.get("projects", [])),
                    "folders": len(data.get("folder_moves", [])), "photos": len(data.get("file_moves", [])),
                    "undone": undone})
    return out


def undo(catalog: Catalog, log_path: str) -> dict:
    """Put the folders and photos of one relink back where they were."""
    blockers = catalog.write_blockers()
    if blockers:
        raise CatalogError(" ".join(blockers))
    log = json.loads(Path(log_path).read_text())
    if Path(log["catalog"]).resolve() != catalog.path:
        raise CatalogError("That change log belongs to another catalog.")

    stamp = timestamp()
    backup = catalog.backup(stamp)
    con = catalog.open_readwrite()
    reverted, skipped = 0, []
    try:
        con.execute("BEGIN IMMEDIATE")
        before = _counts(con)
        for fm in reversed(log.get("file_moves", [])):
            if fm["renamed"] and fm.get("old_idx"):
                idx, lc_idx, lc_ext = fm["old_idx"]
                cur = con.execute(
                    """UPDATE AgLibraryFile SET folder=?, baseName=?, extension=?, idx_filename=?, lc_idx_filename=?,
                       lc_idx_filenameExtension=? WHERE id_local=? AND folder=? AND NFC(baseName)=? AND NFC(extension)=?""",
                    (fm["old_folder_id"], fm["old_base"], fm["old_ext"], idx, lc_idx, lc_ext,
                     fm["file_id"], fm["new_folder_id"], fm["new_base"], fm["new_ext"]))
            else:
                cur = con.execute("UPDATE AgLibraryFile SET folder=? WHERE id_local=? AND folder=? AND NFC(baseName)=? AND NFC(extension)=?",
                                  (fm["old_folder_id"], fm["file_id"], fm["new_folder_id"], fm["new_base"], fm["new_ext"]))
            if cur.rowcount == 1:
                reverted += 1
            else:
                skipped.append(f"Photo {fm['new_full']} was changed in Lightroom since; left as it is.")
        for m in log["folder_moves"]:
            cur = con.execute(
                "UPDATE AgLibraryFolder SET rootFolder=?, pathFromRoot=? WHERE id_local=? AND rootFolder=? AND NFC(pathFromRoot)=?",
                (m["old_root_id"], m["old_path"], m["folder_id"], m["new_root_id"], m["new_path"]),
            )
            if cur.rowcount == 1:
                reverted += 1
            else:
                skipped.append(f"{m['new_full']} was changed in Lightroom since; left as it is.")
        for r in log["root_updates"]:
            con.execute(
                "UPDATE AgLibraryRootFolder SET absolutePath=?, name=?, relativePathFromCatalog=? WHERE id_local=? AND NFC(absolutePath)=?",
                (r["old_path"], r["old_name"], r["old_relative"], r["id"], r["new_path"]),
            )
        # folders this relink added, deepest first, unless Lightroom has put something in them since
        for fc in sorted(log.get("folders_created", []), key=lambda x: -len(x["path"])):
            files = con.execute("SELECT COUNT(*) FROM AgLibraryFile WHERE folder=?", (fc["id"],)).fetchone()[0]
            below = con.execute("SELECT COUNT(*) FROM AgLibraryFolder WHERE rootFolder=? AND id_local<>? AND substr(NFC(pathFromRoot), 1, ?)=?",
                                (fc["root_id"], fc["id"], len(fc["path"]), fc["path"])).fetchone()[0]
            if files == 0 and below == 0:
                con.execute("DELETE FROM AgLibraryFolder WHERE id_local=?", (fc["id"],))
            else:
                skipped.append(f"Kept folder {fc['full']}: Lightroom has added photos or folders to it since.")
        for rc in log["roots_created"]:
            used = con.execute("SELECT COUNT(*) FROM AgLibraryFolder WHERE rootFolder=? AND id_local<>?",
                               (rc["id"], rc["folder_row_id"])).fetchone()[0]
            files = con.execute("SELECT COUNT(*) FROM AgLibraryFile WHERE folder=?", (rc["folder_row_id"],)).fetchone()[0]
            if used == 0 and files == 0:
                con.execute("DELETE FROM AgLibraryFolder WHERE id_local=?", (rc["folder_row_id"],))
                con.execute("DELETE FROM AgLibraryRootFolder WHERE id_local=?", (rc["id"],))
            else:
                skipped.append(f"Kept drive folder {rc['path']}: Lightroom has added folders to it since.")
        if _counts(con) != before:
            raise CatalogError("Unexpected change in catalog counts; nothing was written.")
        con.execute("COMMIT")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        con.close()
        raise
    Catalog.close_writer(con)
    check = catalog.quick_check()
    if check != "ok":
        catalog.restore(backup)
        raise CatalogError(f"SQLite integrity check failed after undo ({check}). The catalog was restored from the backup.")
    result = {"ok": True, "reverted": reverted, "skipped": skipped, "backup": str(backup), "integrity": check, "of": log_path}
    Path(log_path.replace(" relink.json", " undo.json")).write_text(json.dumps(result, indent=2, ensure_ascii=False))
    return result
