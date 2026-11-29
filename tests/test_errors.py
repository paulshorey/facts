import stat

import pytest

from facts import handoff, postgres_sync
from facts.artifact_store import S3Store
from facts.core import Store
from facts.errors import FactsError, ProjectError, failure_message

SECRET = "postgresql://collector:hunter2@db.invalid/facts"


@pytest.fixture
def saved(tmp_path):
    root = tmp_path / "source"
    store = Store(root)
    store.db.execute("INSERT INTO topics VALUES ('topic','{}')")
    store.db.commit()
    store.db.close()
    bundle = tmp_path / "bundle"
    snapshot = handoff.backup(root, bundle)["snapshot"]
    return root, bundle, snapshot


def test_handoff_cli_shows_project_messages(saved, tmp_path, monkeypatch):
    root, bundle, snapshot = saved
    monkeypatch.setattr(
        "sys.argv",
        [
            "facts-handoff",
            "restore",
            "--root",
            str(root),
            "--bundle",
            str(bundle),
            "--snapshot",
            snapshot,
            "--destination",
            str(tmp_path),
        ],
    )
    with pytest.raises(SystemExit, match="Handoff failed: Restore requires a new destination directory"):
        handoff.main()
    assert not (root / "storage/diagnostics").exists()


def test_handoff_cli_redacts_foreign_errors_into_an_owner_only_traceback(saved, monkeypatch):
    root, bundle, snapshot = saved

    def driver_failure(*args):
        raise RuntimeError("could not connect: " + SECRET)

    monkeypatch.setattr(handoff, "verify", driver_failure)
    monkeypatch.setattr(
        "sys.argv", ["facts-handoff", "verify", "--root", str(root), "--bundle", str(bundle), "--snapshot", snapshot]
    )
    with pytest.raises(SystemExit) as failure:
        handoff.main()
    message = str(failure.value)
    assert "RuntimeError" in message and "hunter2" not in message and "db.invalid" not in message
    [saved_trace] = (root / "storage/diagnostics").iterdir()
    assert str(saved_trace) in message and SECRET in saved_trace.read_text()
    assert stat.S_IMODE(saved_trace.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved_trace.parent.stat().st_mode) == 0o700 and saved_trace.name.startswith(".")
    # Private diagnostics never enter a portable snapshot.
    manifest = handoff.load_manifest(bundle, handoff.backup(root, bundle)["snapshot"])
    assert not [f for f in manifest["files"] if "diagnostics" in f["path"]]


def test_missing_root_gets_no_diagnostics_directory(tmp_path):
    message = failure_message("Handoff", OSError(SECRET), tmp_path / "absent", "handoff-verify")
    assert "OSError" in message and "hunter2" not in message and not (tmp_path / "absent").exists()


def test_postgres_sync_cli_shows_project_messages_and_redacts_driver_errors(saved, tmp_path, monkeypatch):
    _, bundle, snapshot = saved
    root = tmp_path / "restored"
    handoff.restore(bundle, snapshot, root)
    receipt = tmp_path / "receipt.json"
    handoff.journal(receipt, {"snapshot": "other"})
    for key, value in {
        "FACTS_S3_ENDPOINT": "https://fixture.invalid",
        "FACTS_S3_BUCKET": "evidence",
        "FACTS_S3_ACCESS_KEY_ID": "fixture",
        "FACTS_S3_SECRET_ACCESS_KEY": "fixture",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        "sys.argv",
        [
            "postgres_sync",
            "--apply",
            "--root",
            str(root),
            "--snapshot",
            snapshot,
            "--bundle",
            str(bundle),
            "--artifact-receipt",
            str(receipt),
        ],
    )
    with pytest.raises(SystemExit, match="PostgreSQL sync failed: Artifact delivery receipt does not match"):
        postgres_sync.main()

    def driver_failure(*args):
        raise OSError(SECRET)

    monkeypatch.setattr(S3Store, "__init__", driver_failure)
    with pytest.raises(SystemExit) as failure:
        postgres_sync.main()
    message = str(failure.value)
    assert "OSError" in message and "hunter2" not in message
    [saved_trace] = (root / "storage/diagnostics").iterdir()
    assert SECRET in saved_trace.read_text() and stat.S_IMODE(saved_trace.stat().st_mode) == 0o600


def test_redirected_diagnostics_are_refused_and_only_storage_diagnostics_is_skipped(saved, tmp_path):
    root, bundle, _ = saved
    (root / "storage/raw").mkdir()
    (root / "storage/diagnostics").symlink_to(root / "storage/raw")
    assert "No traceback file could be written" in failure_message("Handoff", OSError(SECRET), root, "handoff-verify")
    assert not list((root / "storage/raw").iterdir())
    (root / "storage/diagnostics").unlink()
    # A case-insensitive filesystem can spell the private folder differently.
    (root / "storage/Diagnostics").mkdir()
    (root / "storage/Diagnostics/trace.txt").write_text(SECRET)
    (root / "exports/diagnostics").mkdir(parents=True)
    (root / "exports/diagnostics/report.txt").write_text("evidence")
    manifest = handoff.load_manifest(bundle, handoff.backup(root, bundle)["snapshot"])
    paths = {f["path"] for f in manifest["files"]}
    assert "exports/diagnostics/report.txt" in paths and not [
        p for p in paths if p.lower().startswith("storage/diagnostics")
    ]


def test_postgres_migration_cli_uses_the_same_boundary(saved, monkeypatch):
    import psycopg

    root, _, _ = saved
    monkeypatch.setenv("FACTS_DATABASE_URL", SECRET)
    monkeypatch.setattr("sys.argv", ["postgres_sync", "--migration-status", "--root", str(root)])

    def refused(*args, **kwargs):
        raise psycopg.OperationalError("connection to " + SECRET + " failed")

    monkeypatch.setattr(psycopg, "connect", refused)
    with pytest.raises(SystemExit) as failure:
        postgres_sync.main()
    assert "PostgreSQL migration failed: OperationalError" in str(failure.value) and "hunter2" not in str(failure.value)
    [saved_trace] = (root / "storage/diagnostics").iterdir()
    assert SECRET in saved_trace.read_text()

    def changed(*args, **kwargs):
        raise FactsError("Applied migration 1 (base) differs from this code")

    monkeypatch.setattr(psycopg, "connect", changed)
    with pytest.raises(SystemExit, match="PostgreSQL migration failed: Applied migration 1"):
        postgres_sync.main()


def test_project_errors_keep_their_builtin_bases():
    with pytest.raises(ValueError):
        raise FactsError("x")
    assert issubclass(FactsError, ProjectError)
    assert not isinstance(ValueError("driver text"), ProjectError)


def test_handoff_cli_names_a_snapshot_the_bundle_does_not_hold(saved, monkeypatch):
    root, bundle, _ = saved
    monkeypatch.setattr(
        "sys.argv", ["facts-handoff", "verify", "--root", str(root), "--bundle", str(bundle), "--snapshot", "a" * 64]
    )
    with pytest.raises(SystemExit, match="Handoff failed: Artifact object is missing: manifests/a{64}.json"):
        handoff.main()
    assert not (root / "storage/diagnostics").exists()
    with pytest.raises(FileNotFoundError):
        handoff.load_manifest(bundle, "a" * 64)


def test_handoff_manifest_that_is_not_json_is_a_project_error(saved):
    import hashlib

    _, bundle, _ = saved
    raw = b"not json"
    snapshot = hashlib.sha256(raw).hexdigest()
    (bundle / "manifests" / f"{snapshot}.json").write_bytes(raw)
    with pytest.raises(FactsError, match="not a JSON object"):
        handoff.load_manifest(bundle, snapshot)


def test_postgres_sync_cli_names_a_missing_catalog_and_an_unreadable_receipt(saved, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr("sys.argv", ["postgres_sync", "--root", str(empty)])
    with pytest.raises(SystemExit, match="PostgreSQL sync failed: No catalog at storage/catalog.sqlite"):
        postgres_sync.main()
    assert list(empty.iterdir()) == []
    _, bundle, snapshot = saved
    root = tmp_path / "restored"
    handoff.restore(bundle, snapshot, root)
    for key, value in {
        "FACTS_S3_ENDPOINT": "https://fixture.invalid",
        "FACTS_S3_BUCKET": "evidence",
        "FACTS_S3_ACCESS_KEY_ID": "fixture",
        "FACTS_S3_SECRET_ACCESS_KEY": "fixture",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        "sys.argv",
        [
            "postgres_sync",
            "--apply",
            "--root",
            str(root),
            "--snapshot",
            snapshot,
            "--bundle",
            str(bundle),
            "--artifact-receipt",
            str(tmp_path / "absent.json"),
        ],
    )
    with pytest.raises(SystemExit, match="PostgreSQL sync failed: Artifact delivery receipt could not be read"):
        postgres_sync.main()
    assert not (root / "storage/diagnostics").exists()


def test_modules_behind_the_two_clis_raise_only_project_errors():
    """A plain ValueError or RuntimeError raised there would reach the operator as a bare class name."""
    import ast
    from pathlib import Path
    import facts

    plain = []
    for name in (
        "handoff",
        "artifact_store",
        "retention",
        "runtime",
        "errors",
        "postgres_sync",
        "postgres_schema",
        "postgres_read_model",
        "organize_store",
    ):
        path = Path(facts.__file__).with_name(name + ".py")
        for node in ast.walk(ast.parse(path.read_text())):
            target = node.exc.func if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) else None
            if isinstance(target, ast.Name) and target.id in {
                "ValueError",
                "RuntimeError",
                "Exception",
                "KeyError",
                "TypeError",
            }:
                plain.append(f"{name}.py:{node.lineno}")
    assert plain == []
