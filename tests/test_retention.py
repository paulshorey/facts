import json
import sqlite3
import subprocess
import sys

import pytest

from facts import handoff
from facts.artifact_store import DirectoryStore
from facts.core import Store
from facts.errors import ProjectError
from facts.retention import prune
from facts.runtime import writer_lock


def export(root, topic, name, exported_at, body="rows"):
    folder = root / "exports" / topic / "organized-v1" / name
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"snapshot": name, "exported_at": exported_at}))
    (folder / "observations.jsonl").write_text(body)
    return folder


def point(root, topic, name):
    (root / "exports" / topic / "organized-v1" / "latest.json").write_text(json.dumps({"snapshot": name}))


def tree(folder):
    return sorted((p.relative_to(folder).as_posix(), p.stat().st_size) for p in folder.rglob("*") if p.is_file())


@pytest.fixture
def history(tmp_path):
    """Four snapshots: delivered, PostgreSQL-linked, unprotected and newest."""
    root = tmp_path / "root"
    store = Store(root)
    store.db.execute("INSERT INTO topics VALUES ('topic','{}')")
    store.db.commit()
    store.db.close()
    bundle = root / "storage/handoffs"
    snapshots = []
    for index in range(4):
        (root / "storage" / f"packet-{index}.txt").write_text(f"packet {index} " * (index + 1))
        (root / "storage" / "changing.txt").write_text(f"version {index}")
        with sqlite3.connect(root / "storage/catalog.sqlite") as db:
            db.execute("INSERT INTO topics VALUES (?,'{}')", (f"topic-{index}",))
        db.close()
        if index == 2:
            export(root, "topic", "snapshot_aa", "2026-11-01T00:00:00Z", "old rows")
            export(root, "topic", "snapshot_bb", "2026-11-02T00:00:00Z", "new rows")
            point(root, "topic", "snapshot_bb")
        snapshots.append(handoff.backup(root, bundle)["snapshot"])
    handoff.deliver(bundle, snapshots[0], DirectoryStore(tmp_path / "mirror"))
    handoff.journal(root / "storage/deliveries/postgres/target/receipt.json", {"artifact_manifest": snapshots[1]})
    handoff.journal(root / "storage/deliveries/postgres/target/unlinked.json", {"artifact_manifest": None})
    return root, bundle, snapshots


def test_dry_run_reports_bytes_and_changes_nothing(history):
    root, bundle, snapshots = history
    (bundle / "objects" / "ff").mkdir(exist_ok=True)
    (bundle / "objects" / "ff" / "interrupted").write_bytes(b"x" * 7)
    locks = bundle / "storage/locks/collector.lock"
    locks.unlink()
    before = tree(root)
    report = prune(root)
    assert tree(root) == before and not locks.exists()
    actions = {row["snapshot"]: (row["action"], row["kept_because"]) for row in report["handoff"]["snapshots"]}
    assert actions[snapshots[0]] == ("keep", ["delivery receipt"])
    assert actions[snapshots[1]] == ("keep", ["linked by a PostgreSQL import receipt"])
    assert actions[snapshots[2]] == ("prune", [])
    assert actions[snapshots[3]] == ("keep", ["newest 1", "named by latest.json"])
    reclaim = report["handoff"]["reclaimable"]
    manifest = DirectoryStore(bundle).path(handoff.manifest_key(snapshots[2]))
    # Only the catalog copy and changing.txt are unique to the pruned snapshot.
    files = {f["path"]: f for f in handoff.load_manifest(bundle, snapshots[2])["files"]}
    unique = files["storage/catalog.sqlite"]["size"] + files["storage/changing.txt"]["size"]
    assert reclaim["manifests"] == {"count": 1, "bytes": manifest.stat().st_size}
    assert reclaim["objects_only_in_pruned_snapshots"] == {"count": 2, "bytes": unique}
    assert reclaim["objects_in_no_manifest"] == {"count": 1, "bytes": 7}
    [topic] = report["organized_exports"]["topics"]
    assert [(r["snapshot"], r["action"]) for r in topic["snapshots"]] == [
        ("snapshot_aa", "prune"),
        ("snapshot_bb", "keep"),
    ]
    assert report["reclaimable_bytes"] == report["handoff"]["reclaimable_bytes"] + topic["reclaimable_bytes"] > 0
    assert report["mode"] == "dry-run" and report["legacy_backups"]["action"].startswith("report only")


def test_apply_deletes_only_the_plan_and_kept_snapshots_still_restore(history, tmp_path):
    root, bundle, snapshots = history
    (root / "storage/backups").mkdir()
    (root / "storage/backups" / "early.sqlite").write_text("early copy")
    planned = prune(root)
    result = prune(root, apply=True)
    assert result["mode"] == "applied" and result["reclaimable_bytes"] == planned["reclaimable_bytes"]
    assert [p.stem for p in (bundle / "manifests").iterdir()] and snapshots[2] not in {
        p.stem for p in (bundle / "manifests").iterdir()
    }
    for kept in [snapshots[0], snapshots[1], snapshots[3]]:
        handoff.verify(bundle, kept)
    handoff.restore(bundle, snapshots[0], tmp_path / "restored")
    assert (tmp_path / "restored/storage/changing.txt").read_text() == "version 0"
    organized = root / "exports/topic/organized-v1"
    assert sorted(p.name for p in organized.iterdir()) == ["latest.json", "snapshot_bb"]
    assert (root / "storage/backups/early.sqlite").exists()
    assert len(list((bundle / "prunes").glob("*.json"))) == 1
    # Nothing further to free, and a later backup still works.
    assert prune(root)["reclaimable_bytes"] == 0
    handoff.verify(bundle, handoff.backup(root, bundle)["snapshot"])


def test_policy_options_pin_and_widen_retention(history):
    root, bundle, snapshots = history
    assert prune(root, pinned=[snapshots[2]])["handoff"]["prunable_snapshots"] == 0
    assert prune(root, keep_last=2)["handoff"]["prunable_snapshots"] == 0
    assert prune(root, keep_exports=2)["organized_exports"]["reclaimable_bytes"] == 0
    with pytest.raises(ProjectError, match="at least one"):
        prune(root, keep_last=0)
    with pytest.raises(ProjectError, match="no manifest"):
        prune(root, pinned=["f" * 64])


def test_exports_are_kept_unless_a_kept_snapshot_can_restore_them(history):
    root, bundle, snapshots = history
    # Created after the last backup: no snapshot holds it, so it is not prunable.
    export(root, "topic", "snapshot_cc", "2026-10-01T00:00:00Z")
    rows = {r["snapshot"]: r for r in prune(root)["organized_exports"]["topics"][0]["snapshots"]}
    assert rows["snapshot_cc"]["action"] == "keep" and "back up first" in rows["snapshot_cc"]["kept_because"][0]
    assert rows["snapshot_aa"]["action"] == "prune"
    # A changed file no longer matches what the kept snapshot recorded, even at the same size.
    for edited in ["edited after backup", "new rows"]:
        (root / "exports/topic/organized-v1/snapshot_aa/observations.jsonl").write_text(edited)
        rows = {r["snapshot"]: r for r in prune(root)["organized_exports"]["topics"][0]["snapshots"]}
        assert rows["snapshot_aa"]["action"] == "keep" and not rows["snapshot_aa"]["restorable_from_kept_handoff"]
    # A broken pointer protects every export of that topic.
    (root / "exports/topic/organized-v1/latest.json").write_text('{"snapshot": "snapshot_gone"}')
    assert prune(root)["organized_exports"]["reclaimable_bytes"] == 0


def test_catalog_referenced_export_is_kept(history):
    root, bundle, snapshots = history
    store = Store(root)
    store.db.execute(
        "INSERT INTO followups(topic,query,origin) VALUES ('topic','q',?)",
        ("exports/topic/organized-v1/snapshot_aa/observations.jsonl",),
    )
    store.db.commit()
    store.db.close()
    rows = {r["snapshot"]: r for r in prune(root)["organized_exports"]["topics"][0]["snapshots"]}
    assert rows["snapshot_aa"]["kept_because"] == ["referenced by the catalog"]


def test_unreadable_manifest_or_missing_kept_object_stops_pruning(history):
    root, bundle, snapshots = history
    store = DirectoryStore(bundle)
    catalog = next(
        f for f in handoff.load_manifest(bundle, snapshots[0])["files"] if f["path"] == "storage/catalog.sqlite"
    )
    held = store.path(handoff.object_key(catalog["sha256"]))
    saved = held.read_bytes()
    held.unlink()
    assert prune(root)["handoff"]["kept_objects_missing_from_pool"] == 1
    before = tree(bundle)
    with pytest.raises(ProjectError, match="missing from the pool"):
        prune(root, apply=True)
    assert [row for row in tree(bundle) if "locks" not in row[0]] == [row for row in before if "locks" not in row[0]]
    held.write_bytes(saved)
    store.path(handoff.manifest_key(snapshots[2])).write_text("{}")
    with pytest.raises(ValueError, match="manifest identity"):
        prune(root, apply=True)
    assert store.path(handoff.manifest_key(snapshots[2])).exists()


def test_apply_takes_the_backup_writer_locks(history):
    root, bundle, _ = history
    script = "from facts.retention import prune; import sys; prune(sys.argv[1], apply=True)"
    for target in [root, bundle]:
        with writer_lock(target):
            result = subprocess.run([sys.executable, "-c", script, str(root)], capture_output=True, text=True)
        assert result.returncode != 0 and "Another collector/backup writer" in result.stderr
    assert prune(root)["handoff"]["prunable_snapshots"] == 1


def test_cli_reports_by_default_and_requires_apply_to_delete(history, monkeypatch, capsys):
    root, bundle, snapshots = history
    monkeypatch.setattr("sys.argv", ["facts-handoff", "prune", "--root", str(root)])
    handoff.main()
    assert json.loads(capsys.readouterr().out)["mode"] == "dry-run"
    assert DirectoryStore(bundle).path(handoff.manifest_key(snapshots[2])).exists()
    monkeypatch.setattr(
        "sys.argv", ["facts-handoff", "verify", "--root", str(root), "--snapshot", snapshots[0], "--apply"]
    )
    with pytest.raises(SystemExit) as error:
        handoff.main()
    assert error.value.code == 2
    monkeypatch.setattr("sys.argv", ["facts-handoff", "prune", "--root", str(root), "--apply"])
    handoff.main()
    assert json.loads(capsys.readouterr().out)["mode"] == "applied"
    assert not DirectoryStore(bundle).path(handoff.manifest_key(snapshots[2])).exists()


def test_symlinks_and_damaged_recovery_copies_stop_deletion(history, tmp_path):
    root, bundle, snapshots = history
    organized = root / "exports/topic/organized-v1"
    # The pool copy that would restore the prunable export is damaged at the same size.
    store = DirectoryStore(bundle)
    rows = next(
        f
        for f in handoff.load_manifest(bundle, snapshots[3])["files"]
        if f["path"].endswith("snapshot_aa/observations.jsonl")
    )
    held = store.path(handoff.object_key(rows["sha256"]))
    saved = held.read_bytes()
    held.write_bytes(b"x" * len(saved))
    before = tree(bundle)
    with pytest.raises(ProjectError, match="do not match"):
        prune(root, apply=True)
    assert [row for row in tree(bundle) if "locks" not in row[0]] == [row for row in before if "locks" not in row[0]]
    assert (organized / "snapshot_aa").is_dir()
    held.write_bytes(saved)
    # An export holding a symlink, or reached through one, is never deleted.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (organized / "snapshot_aa" / "link").symlink_to(outside)
    rows = {r["snapshot"]: r for r in prune(root)["organized_exports"]["topics"][0]["snapshots"]}
    assert "symlink" in rows["snapshot_aa"]["kept_because"][0]
    (organized / "snapshot_aa" / "link").unlink()
    # A pool redirected outside the bundle stops everything, in both modes.
    pool = bundle / "objects"
    moved = tmp_path / "pool"
    pool.rename(moved)
    pool.symlink_to(moved)
    (moved / "zz").mkdir()
    (moved / "zz" / "stray").write_text("stray")
    for apply in [False, True]:
        with pytest.raises(ProjectError, match="escapes"):
            prune(root, apply=apply)
    assert (
        (moved / "zz" / "stray").exists() and (outside / "keep.txt").exists() and (organized / "snapshot_aa").is_dir()
    )


def test_misplaced_copy_does_not_stand_in_for_a_kept_object(history):
    root, bundle, snapshots = history
    store = DirectoryStore(bundle)
    catalog = next(
        f for f in handoff.load_manifest(bundle, snapshots[0])["files"] if f["path"] == "storage/catalog.sqlite"
    )
    held = store.path(handoff.object_key(catalog["sha256"]))
    (bundle / "objects" / "zz").mkdir()
    held.rename(bundle / "objects" / "zz" / held.name)
    assert prune(root)["handoff"]["kept_objects_missing_from_pool"] == 1
    with pytest.raises(ProjectError, match="missing from the pool"):
        prune(root, apply=True)
    assert (bundle / "objects" / "zz" / held.name).exists()


def test_report_mode_failures_write_no_diagnostics_and_interrupted_folders_are_only_reported(
    history, monkeypatch, capsys
):
    root, bundle, snapshots = history
    organized = root / "exports/topic/organized-v1"
    (organized / ".prune-snapshot_old").mkdir()
    (organized / ".prune-snapshot_old" / "rows").write_text("half removed")
    assert prune(root)["organized_exports"]["interrupted_prune_folders"] == 1
    # A leftover that would collide with this run's staging name keeps that export.
    (organized / ".prune-snapshot_aa").mkdir()
    rows = {r["snapshot"]: r for r in prune(root)["organized_exports"]["topics"][0]["snapshots"]}
    assert "interrupted prune" in rows["snapshot_aa"]["kept_because"][0]
    (organized / ".prune-snapshot_aa").rmdir()
    assert prune(root, apply=True)["organized_exports"]["interrupted_prune_folders"] == 1
    assert sorted(p.name for p in organized.iterdir()) == [".prune-snapshot_old", "latest.json", "snapshot_bb"]
    (bundle / "latest.json").write_text("not json")
    monkeypatch.setattr("sys.argv", ["facts-handoff", "prune", "--root", str(root)])
    with pytest.raises(SystemExit) as error:
        handoff.main()
    assert "could not be read" in str(error.value.code) and not (root / "storage/diagnostics").exists()


def test_nested_files_in_the_pool_and_unreadable_receipts_are_not_pruned(history):
    root, bundle, snapshots = history
    nested = bundle / "objects" / "nested" / "manifests"
    nested.mkdir(parents=True)
    (nested / "other.json").write_text("{}")
    report = prune(root)
    assert (
        report["handoff"]["unrecognized_pool_files_left_alone"] == 1
        and report["handoff"]["reclaimable"]["objects_in_no_manifest"]["count"] == 0
    )
    prune(root, apply=True)
    assert (nested / "other.json").exists()
    # A receipts folder that cannot be listed must stop the run rather than read as empty.
    manifests = sorted(p.name for p in (bundle / "manifests").iterdir())
    for hidden in [bundle / "receipts", root / "storage/deliveries"]:
        hidden.chmod(0)
        try:
            with pytest.raises(ProjectError, match="could not be read"):
                prune(root, keep_last=1)
            with pytest.raises(PermissionError):
                prune(root, apply=True)
        finally:
            hidden.chmod(0o700)
    assert sorted(p.name for p in (bundle / "manifests").iterdir()) == manifests
