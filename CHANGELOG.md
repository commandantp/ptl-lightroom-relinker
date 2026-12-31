# Changelog

## 1.0.1

- Relinking now works when the catalog holds accented names in decomposed form (such as "ā" stored as "a" plus an accent). It stopped with "changed during the update; nothing was written". Found and fixed by @aaizikovich in #1, thank you!

## 1.0.0

First public release.

- Relinks missing project folders moved from one drive to another, after a preview, in one go.
- Finds photos that changed folder inside a project (a renamed or flattened subfolder), by name and date, or by the camera's file name, date and size.
- Handles a drive that died or was replaced: pick the old drive even though it isn't connected.
- Optional search of the whole archive drives for projects that aren't found by name.
- Backup before every change, checks before and after writing, change log, and Undo.
- Warns before relinking a catalog from a Lightroom Classic version it wasn't tested with.
