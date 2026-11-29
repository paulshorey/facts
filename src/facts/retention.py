"""Retention report and deliberate pruning for local handoff bundles and organized exports.

The default is a read-only report. Deleting needs apply=True and takes the same
writer locks as backup. Remote replicas are never examined or changed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat

from .artifact_store import DirectoryStore, digest_file, verify_object
from .core import ROOT, now
from .errors import FactsError, ProjectError
from .handoff import catalog_artifacts, journal, load_manifest, manifest_key, object_key
from .runtime import writer_lock

SNAPSHOT = re.compile(r"[0-9a-f]{64}")
POOLED = re.compile(r"objects/[0-9a-f]{2}/[^/]+")
EXPORT = re.compile(r"exports/([^/]+)/organized-v1/(snapshot_[0-9a-f]+)/(.+)")


def _size(paths):
    return sum(path.stat().st_size for path in paths)


def _tree(folder):
    return [path for path in folder.rglob("*") if path.is_file()]


def _children(folder):
    # Only a missing folder is empty: glob and is_dir would hide an unreadable one and so its receipts.
    try:
        return sorted(folder.iterdir())
    except FileNotFoundError:
        return []


def _folder(path):
    return stat.S_ISDIR(path.stat().st_mode)


def _reasons(root, bundle, snapshots, keep_last, pinned):
    """Why each snapshot is retained; an empty list means it may be pruned."""
    reasons = {snapshot: [] for snapshot in snapshots}

    def mark(snapshot, reason, source):
        if not isinstance(snapshot, str) or not SNAPSHOT.fullmatch(snapshot):
            raise FactsError(f"Unreadable snapshot reference in {source}; resolve it before pruning")
        if snapshot not in reasons:
            raise FactsError(f"{source} names snapshot {snapshot}, which has no manifest in this bundle")
        if reason not in reasons[snapshot]:
            reasons[snapshot].append(reason)

    for snapshot in pinned:
        mark(snapshot, "pinned with --keep", "--keep")
    newest = sorted(snapshots, key=lambda s: (snapshots[s].get("created_at") or "", s), reverse=True)
    for snapshot in newest[:keep_last]:
        mark(snapshot, f"newest {keep_last}", "the bundle")
    latest = bundle / "latest.json"
    # Only an absent pointer is optional; an unreadable or dangling one stops the run.
    if os.path.lexists(latest):
        mark(json.loads(latest.read_text()).get("snapshot"), "named by latest.json", "latest.json")
    for kind in ["receipts", "repairs"]:
        for folder in _children(bundle / kind):
            if _folder(folder) and any(folder.iterdir()):
                mark(
                    folder.name, "delivery receipt" if kind == "receipts" else "repair record", f"{kind}/{folder.name}"
                )
    for receipt in (
        path
        for target in _children(root / "storage/deliveries/postgres")
        if _folder(target)
        for path in _children(target)
        if path.suffix == ".json" and not path.name.startswith(".")
    ):
        linked = json.loads(receipt.read_text()).get("artifact_manifest")
        if linked is not None:
            mark(linked, "linked by a PostgreSQL import receipt", f"PostgreSQL receipt {receipt.name}")
    return reasons


def _handoff_plan(root, bundle, keep_last, pinned):
    store = DirectoryStore(bundle) if bundle.is_dir() else None
    folder = bundle / "manifests"
    if store is None or not folder.is_dir():
        return None
    snapshots = {}
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix != ".json" or not SNAPSHOT.fullmatch(path.stem):
            raise FactsError(f"Unexpected file in the manifest folder: {path.name}; resolve it before pruning")
        # Every manifest must load: an unreadable one could reference any pool object.
        snapshots[path.stem] = load_manifest(bundle, path.stem)
    if not snapshots:
        return None
    reasons = _reasons(root, bundle, snapshots, keep_last, pinned)
    kept = {s for s, why in reasons.items() if why}
    referenced = {s: {f["sha256"] for f in payload["files"]} for s, payload in snapshots.items()}
    kept_objects = {object_key(d) for s in kept for d in referenced[s]}
    any_objects = {object_key(d) for digests in referenced.values() for d in digests}
    # Keyed by the exact key verify and restore open; store.path refuses symlinks and escapes.
    pool = {key: store.path(key) for key in store.keys("objects")} if (bundle / "objects").exists() else {}
    missing = sorted(kept_objects - set(pool))
    released = [path for key, path in pool.items() if key not in kept_objects and key in any_objects]
    # Only files directly in a shard are swept; anything deeper is not this pool's to delete.
    unreferenced = [path for key, path in pool.items() if key not in any_objects and POOLED.fullmatch(key)]
    foreign = [path for key, path in pool.items() if not POOLED.fullmatch(key)]
    manifests = [store.path(manifest_key(s)) for s in sorted(snapshots) if s not in kept]
    # Export files a kept snapshot can restore, with the size it recorded for each.
    preserved = {}
    for snapshot in kept:
        for item in snapshots[snapshot]["files"]:
            if match := EXPORT.fullmatch(item["path"]):
                preserved.setdefault((match[1], match[2]), {}).setdefault(snapshot, {})[match[3]] = (
                    item["sha256"],
                    item["size"],
                )
    listing = [
        {
            "snapshot": s,
            "created_at": snapshots[s].get("created_at"),
            "files": len(snapshots[s]["files"]),
            "logical_bytes": sum(f["size"] for f in snapshots[s]["files"]),
            "action": "keep" if s in kept else "prune",
            "kept_because": reasons[s],
        }
        for s in sorted(snapshots, key=lambda s: (snapshots[s].get("created_at") or "", s))
    ]
    report = {
        "bundle": str(bundle),
        "snapshots": listing,
        "kept_snapshots": len(kept),
        "prunable_snapshots": len(snapshots) - len(kept),
        "pool": {"objects": len(pool), "bytes": _size(pool.values())},
        "kept_objects_missing_from_pool": len(missing),
        "unrecognized_pool_files_left_alone": len(foreign),
        "reclaimable": {
            "manifests": {"count": len(manifests), "bytes": _size(manifests)},
            "objects_only_in_pruned_snapshots": {"count": len(released), "bytes": _size(released)},
            "objects_in_no_manifest": {"count": len(unreferenced), "bytes": _size(unreferenced)},
        },
    }
    report["reclaimable_bytes"] = sum(part["bytes"] for part in report["reclaimable"].values())
    return {
        "report": report,
        "delete": [*manifests, *released, *unreferenced],
        "missing": missing,
        "preserved": preserved,
    }


def _export_plan(root, keep_exports, preserved):
    catalog = root / "storage/catalog.sqlite"
    parents = sorted(path for path in (root / "exports").glob("*/organized-v1") if path.is_dir())
    if not parents:
        return {"report": {"topics": [], "reclaimable_bytes": 0}, "delete": [], "stale": [], "recovery": set()}
    cited = set()
    if catalog.is_file():
        with sqlite3.connect(f"file:{catalog}?mode=ro", uri=True) as database:
            for path in catalog_artifacts(database):
                if match := EXPORT.fullmatch(path):
                    cited.add((match[1], match[2]))
        database.close()
    topics, delete, stale, recovery = [], [], [], set()
    for parent in parents:
        topic = parent.parent.name
        linked = any(path.is_symlink() for path in [root / "exports", parent.parent, parent])
        if not linked:
            stale += [path for path in parent.glob(".prune-snapshot_*") if path.is_dir() and not path.is_symlink()]
        folders = sorted(path for path in parent.iterdir() if path.is_dir() and path.name.startswith("snapshot_"))
        exported, reasons = {}, {folder.name: [] for folder in folders}
        for folder in folders:
            try:
                exported[folder.name] = json.loads((folder / "manifest.json").read_text()).get("exported_at") or ""
            except OSError, ValueError:
                exported[folder.name] = ""
                reasons[folder.name].append("unreadable export manifest")
        try:
            current = json.loads((parent / "latest.json").read_text()).get("snapshot")
        except OSError, ValueError:
            current = None
        if current not in reasons:
            # Without a trustworthy pointer nothing here is provably superseded.
            for name in reasons:
                reasons[name].append("latest.json is missing or names no present snapshot")
        else:
            reasons[current].append("named by latest.json")
        for name in sorted(reasons, key=lambda n: (exported[n], n), reverse=True)[:keep_exports]:
            reasons[name].append(f"newest {keep_exports}")
        rows = []
        for folder in folders:
            name = folder.name
            files = _tree(folder)
            size = _size(files)
            if (topic, name) in cited:
                reasons[name].append("referenced by the catalog")
            if os.path.lexists(folder.with_name(".prune-" + name)):
                reasons[name].append("an interrupted prune left .prune-" + name + "; resolve it first")
            if (
                linked
                or folder.is_symlink()
                or any(path.is_symlink() or not (path.is_file() or path.is_dir()) for path in folder.rglob("*"))
            ):
                reasons[name].append("reached through or holding a symlink or special file")
            present = {path.relative_to(folder).as_posix(): path for path in files}
            sized = [
                members
                for members in preserved.get((topic, name), {}).values()
                if all(path in members and members[path][1] == item.stat().st_size for path, item in present.items())
            ]
            restorable = bool(sized)
            if not reasons[name] and sized:
                # Only a folder that would otherwise go is hashed; same-size edits must not pass.
                hashed = {path: digest_file(item) for path, item in present.items()}
                sized = [members for members in sized if all(members[path] == found for path, found in hashed.items())]
                restorable = bool(sized)
                if sized:
                    recovery.update(hashed.values())
            if not reasons[name] and not restorable:
                reasons[name].append("not restorable from a kept handoff snapshot; back up first")
            rows.append(
                {
                    "snapshot": name,
                    "exported_at": exported[name] or None,
                    "bytes": size,
                    "restorable_from_kept_handoff": restorable,
                    "action": "keep" if reasons[name] else "prune",
                    "kept_because": reasons[name],
                }
            )
            if not reasons[name]:
                delete.append(folder)
        topics.append(
            {
                "topic": topic,
                "snapshots": rows,
                "reclaimable_bytes": sum(row["bytes"] for row in rows if row["action"] == "prune"),
            }
        )
    return {
        "report": {
            "topics": topics,
            "interrupted_prune_folders": len(stale),
            "reclaimable_bytes": sum(t["reclaimable_bytes"] for t in topics),
        },
        "delete": delete,
        "stale": stale,
        "recovery": recovery,
    }


def _plan(root, bundle, keep_last, keep_exports, pinned):
    handoff = _handoff_plan(root, bundle, keep_last, pinned)
    exports = _export_plan(root, keep_exports, handoff["preserved"] if handoff else {})
    legacy = _tree(root / "storage/backups") if (root / "storage/backups").is_dir() else []
    report = {
        "policy": {
            "keep_last": keep_last,
            "keep_exports": keep_exports,
            "pinned": sorted(pinned),
            "always_kept": [
                "newest snapshots",
                "latest.json",
                "delivery receipts",
                "repair records",
                "PostgreSQL import receipts",
                "catalog-referenced exports",
                "exports no kept snapshot can restore",
            ],
        },
        "handoff": handoff["report"] if handoff else None,
        "organized_exports": exports["report"],
        "legacy_backups": {
            "path": "storage/backups",
            "files": len(legacy),
            "bytes": _size(legacy),
            "action": "report only; this command never deletes them",
        },
        "remote": "not examined; replica objects are never deleted by prune",
    }
    report["reclaimable_bytes"] = (handoff["report"]["reclaimable_bytes"] if handoff else 0) + exports["report"][
        "reclaimable_bytes"
    ]
    return report, handoff, exports


def prune(root=ROOT, bundle=None, *, keep_last=1, keep_exports=1, pinned=(), apply=False):
    root = Path(root).resolve()
    bundle = Path(bundle or root / "storage/handoffs").resolve()
    if keep_last < 1 or keep_exports < 1:
        raise FactsError("Keep at least one handoff snapshot and one organized export per topic")
    if root.is_relative_to(bundle) or (
        bundle.is_relative_to(root) and not bundle.is_relative_to(root / "storage/handoffs")
    ):
        raise FactsError("Use storage/handoffs inside the collector or a separate external bundle")
    pinned = set(pinned)
    if not apply:
        # No locks and no writes: a concurrent backup or export can make this report stale.
        try:
            report, _, _ = _plan(root, bundle, keep_last, keep_exports, pinned)
        except ProjectError:
            raise
        except Exception as error:
            # A project error keeps the CLI from saving a traceback file in report mode.
            raise FactsError(
                f"Retention state could not be read ({type(error).__name__}); nothing was deleted"
            ) from None
        return {
            "mode": "dry-run",
            **report,
            "note": "Nothing was deleted. Re-run with --apply while collection, export and backup are idle.",
        }
    with writer_lock(root), writer_lock(bundle):
        report, handoff, exports = _plan(root, bundle, keep_last, keep_exports, pinned)
        if handoff and handoff["missing"]:
            raise FactsError(
                f"{len(handoff['missing'])} objects of kept snapshots are missing from the pool; "
                "verify the kept snapshots before pruning"
            )
        targets = [*(handoff["delete"] if handoff else []), *exports["delete"]]
        if any(path.is_symlink() or path.resolve() != path for path in targets):
            raise FactsError("A path to delete is or passes through a symlink; nothing was deleted")
        # The pool copy of every export file about to go must still hash to what the manifest recorded.
        store = DirectoryStore(bundle)
        for digest, size in sorted(exports["recovery"]):
            verify_object(store, object_key(digest), digest, size)
        # Manifests go first, durably, so an interruption never leaves a manifest without its objects.
        manifests = [path for path in (handoff["delete"] if handoff else []) if path.parent == bundle / "manifests"]
        for path in manifests:
            path.unlink()
        if manifests:
            handle = os.open(bundle / "manifests", os.O_RDONLY)
            try:
                os.fsync(handle)
            finally:
                os.close(handle)
        for path in handoff["delete"] if handoff else []:
            if path not in manifests:
                path.unlink()
        for folder in exports["delete"]:
            # Rename first: a half-removed folder must not look like a complete export.
            doomed = folder.with_name(".prune-" + folder.name)
            folder.rename(doomed)
            shutil.rmtree(doomed)
        result = {"mode": "applied", **report, "applied_at": now()}
        journal(bundle / "prunes" / (re.sub(r"[^0-9A-Za-z]", "", result["applied_at"]) + ".json"), result)
        return result
