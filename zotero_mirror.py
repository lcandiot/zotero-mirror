#!/usr/bin/env python3
"""Mirror PDFs from Zotero's local storage into a collection-shaped tree.

Reads Zotero's SQLite database (read-only, via a consistent snapshot so it is
safe while Zotero is running) and copies each stored PDF in My Library into
<dest>/<CollectionName>/<filename>.pdf.  PDFs in no collection go to _Unfiled/.

Additive only: nothing is ever deleted by a normal run.  Use --prune to review
stale files, and --prune --yes to actually remove them.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

UNFILED = "_Unfiled"
LABEL = "zotero-mirror"
PROFILES = Path.home() / "Library" / "Application Support" / "Zotero" / "Profiles"

# Zotero linkMode: 0 = imported_file, 1 = imported_url. 2 = linked_file (no
# copy in storage/), 3 = linked_url (not a file at all). We only mirror stored.
STORED_LINK_MODES = (0, 1)


def snapshot_db(live_db: Path, into: Path) -> Path:
    """Copy the live DB (and its journal) to `into` and return the copy.

    Zotero holds an EXCLUSIVE lock on zotero.sqlite while it runs, so neither a
    read-only connection nor sqlite3's backup API can touch it -- both fail with
    "database is locked". Copying the bytes is therefore the only option that
    works with Zotero open.

    The journal must come too: without it, a copy taken mid-transaction is
    missing the information SQLite needs to roll back. We then open the copy
    read-write so that recovery runs against the throwaway file. The live
    database is only ever read, never opened by sqlite here.
    """
    dest = into / "zotero-snapshot.sqlite"
    shutil.copy2(live_db, dest)
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = live_db.with_name(live_db.name + suffix)
        if sidecar.exists():
            shutil.copy2(sidecar, dest.with_name(dest.name + suffix))

    # Opening read-write lets SQLite replay/roll back the journal on the copy.
    con = sqlite3.connect(dest)
    try:
        status = con.execute("PRAGMA quick_check").fetchone()[0]
        if status != "ok":
            sys.exit(f"error: snapshot failed integrity check: {status}")
    finally:
        con.close()
    return dest


def user_library_id(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT libraryID FROM libraries WHERE type='user'").fetchone()
    if row is None:
        sys.exit("error: no user library found in Zotero database")
    return row[0]


def sanitize(name: str) -> str:
    """Make a Zotero name safe as a single path component."""
    cleaned = name.replace("/", "-").replace(":", "-").strip()
    return cleaned or "Untitled"


def fetch_pdfs(con: sqlite3.Connection, lib: int) -> list[tuple[str, str, int]]:
    """Return (attachment_key, filename, owner_item_id) for live stored PDFs.

    `owner` is the parent item when there is one, else the attachment itself --
    a top-level PDF carries its own collection membership.
    """
    rows = con.execute(
        """
        SELECT i.key, ia.path, COALESCE(ia.parentItemID, ia.itemID) AS owner
        FROM itemAttachments ia
        JOIN items i ON i.itemID = ia.itemID
        WHERE ia.contentType = 'application/pdf'
          AND ia.linkMode IN (?, ?)
          AND i.libraryID = ?
          AND ia.itemID NOT IN (SELECT itemID FROM deletedItems)
          AND COALESCE(ia.parentItemID, ia.itemID)
              NOT IN (SELECT itemID FROM deletedItems)
        """,
        (*STORED_LINK_MODES, lib),
    ).fetchall()

    out = []
    for key, path, owner in rows:
        if not path or not path.startswith("storage:"):
            continue  # defensive: stored attachments always carry this prefix
        out.append((key, path[len("storage:") :], owner))
    return out


def fetch_collections(con: sqlite3.Connection, lib: int) -> dict[int, list[str]]:
    """Map item id -> names of the live collections containing it."""
    rows = con.execute(
        """
        SELECT ci.itemID, c.collectionName
        FROM collectionItems ci
        JOIN collections c ON c.collectionID = ci.collectionID
        WHERE c.libraryID = ?
          AND c.collectionID NOT IN (SELECT collectionID FROM deletedCollections)
        """,
        (lib,),
    ).fetchall()

    by_item: dict[int, list[str]] = defaultdict(list)
    for item_id, name in rows:
        by_item[item_id].append(sanitize(name))
    return by_item


def plan(pdfs, collections, dest: Path, storage: Path) -> dict[Path, tuple[Path, str]]:
    """Build destination -> (source, key). Disambiguates filename collisions."""
    mapping: dict[Path, tuple[Path, str]] = {}

    for key, filename, owner in pdfs:
        src = storage / key / filename
        folders = collections.get(owner) or [UNFILED]
        for folder in folders:
            target = dest / folder / sanitize(filename)
            if target in mapping and mapping[target][1] != key:
                # Two different attachments share a filename in one collection.
                stem, suffix = target.stem, target.suffix
                target = target.with_name(f"{stem} [{key}]{suffix}")
            mapping[target] = (src, key)
    return mapping


def same_file(src: Path, dst: Path) -> bool:
    if not dst.exists():
        return False
    a, b = src.stat(), dst.stat()
    return a.st_size == b.st_size and abs(a.st_mtime - b.st_mtime) < 2


def copy(src: Path, dst: Path) -> None:
    """Clone on APFS (instant, no extra disk) and fall back to a real copy."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["cp", "-c", "-p", str(src), str(dst)],
            check=True,
            capture_output=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        shutil.copy2(src, dst)


def notify(msg: str) -> None:
    """Show a macOS notification; launchd runs are otherwise invisible."""
    if sys.platform != "darwin":
        return
    # Pass the text as argv so quotes in it can't break the AppleScript.
    subprocess.run(
        ["osascript", "-e", "on run argv", "-e",
         'display notification (item 1 of argv) with title "Zotero mirror"',
         "-e", "end run", msg],
        check=False,
        capture_output=True,
    )


def install(args) -> int:
    """Install a LaunchAgent that runs this script with the given locations."""
    if sys.platform != "darwin":
        sys.exit("error: --install needs macOS (launchd)")
    # The most recently used profile is the one Zotero touches on start/quit.
    profiles = sorted(PROFILES.glob("*/prefs.js"), key=lambda p: p.stat().st_mtime)
    if not profiles:
        sys.exit(f"error: no Zotero profile in {PROFILES}; start Zotero once first")
    agent = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    log = Path.home() / "Library" / "Logs" / "zotero-mirror.log"
    job = {
        "Label": LABEL,
        "ProgramArguments": [
            sys.executable,
            str(Path(__file__).resolve()),
            "--dest", str(args.dest.expanduser().resolve()),
            "--zotero-data", str(args.zotero_data.expanduser().resolve()),
        ],
        # 02:00 daily. If the Mac is asleep, launchd runs it on wake (cron skips).
        "StartCalendarInterval": {"Hour": 2, "Minute": 0},
        # Zotero touches .parentlock when it starts and when it quits; the quit
        # edge is the useful one, since new PDFs are settled on disk by then.
        "WatchPaths": [str(profiles[-1].parent / ".parentlock")],
        # kqueue reports one change several times; coalesce the bursts.
        "ThrottleInterval": 30,
        # Run once right away, so a fresh install gives feedback immediately.
        "RunAtLoad": True,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }
    agent.parent.mkdir(parents=True, exist_ok=True)
    with agent.open("wb") as f:
        plistlib.dump(job, f)
    domain = f"gui/{os.getuid()}"
    # Replace an earlier install; fails harmlessly when there is none.
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(agent)], check=True)
    print(f"installed {agent}\nmirroring to {job['ProgramArguments'][3]}; "
          f"log: {log}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--dest",
        type=Path,
        default=Path.home() / "Documents" / "Zotero PDFs",
    )
    ap.add_argument("--zotero-data", type=Path, default=Path.home() / "Zotero")
    ap.add_argument("--dry-run", action="store_true", help="show what would happen")
    ap.add_argument("--prune", action="store_true", help="report stale PDFs in dest")
    ap.add_argument("--yes", action="store_true", help="with --prune, delete them")
    ap.add_argument(
        "--install",
        action="store_true",
        help="run in the background with these --dest/--zotero-data (macOS)",
    )
    args = ap.parse_args()

    live_db = args.zotero_data / "zotero.sqlite"
    if not live_db.exists():
        sys.exit(f"error: no Zotero database at {live_db}")
    if args.install:
        return install(args)

    with tempfile.TemporaryDirectory() as tmp:
        snap = snapshot_db(live_db, Path(tmp))
        con = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
        try:
            lib = user_library_id(con)
            pdfs = fetch_pdfs(con, lib)
            collections = fetch_collections(con, lib)
        finally:
            con.close()

    mapping = plan(pdfs, collections, args.dest, args.zotero_data / "storage")

    copied = skipped = missing = 0
    for dst, (src, _key) in sorted(mapping.items()):
        if not src.exists():
            print(f"missing in storage: {src}", file=sys.stderr)
            missing += 1
            continue
        if same_file(src, dst):
            skipped += 1
            continue
        if args.dry_run:
            print(f"would copy: {dst.relative_to(args.dest)}")
        else:
            copy(src, dst)
        copied += 1

    print(
        f"\n{len(pdfs)} PDFs in My Library -> {len(mapping)} destinations\n"
        f"copied {copied}, up-to-date {skipped}, missing from storage {missing}"
    )
    if copied and not args.dry_run:  # quiet otherwise; missing PDFs persist run to run
        notify(f"Copied {copied} PDFs, {skipped} up to date, {missing} missing")

    if args.prune:
        expected = set(mapping)
        stale = [
            p
            for p in args.dest.rglob("*.pdf")
            if p.is_file() and p not in expected
        ]
        if not stale:
            print("no stale files")
        for p in stale:
            if args.yes:
                p.unlink()
                print(f"deleted: {p.relative_to(args.dest)}")
            else:
                print(f"stale (use --prune --yes to delete): "
                      f"{p.relative_to(args.dest)}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit as e:
        if isinstance(e.code, str):  # sys.exit("error: ...") paths
            notify(e.code)
        raise
    except Exception as e:
        notify(f"Failed: {e}")
        raise
