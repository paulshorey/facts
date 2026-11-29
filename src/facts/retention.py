"""Retention report and deliberate pruning for local handoff bundles and organized exports.

The default is a read-only report. Deleting needs apply=True and takes the same
writer locks as backup. Remote replicas are never examined or changed.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import sqlite3

from .artifact_store import DirectoryStore
from .core import ROOT, now
from .errors import FactsError
from .handoff import catalog_artifacts, journal, load_manifest, manifest_key, object_key
from .runtime import writer_lock

SNAPSHOT = re.compile(r'[0-9a-f]{64}')
EXPORT = re.compile(r'exports/([^/]+)/organized-v1/(snapshot_[0-9a-f]+)/(.+)')


def _size(paths):
    return sum(path.stat().st_size for path in paths)


def _tree(folder):
    return [path for path in folder.rglob('*') if path.is_file()]


def _reasons(root, bundle, snapshots, keep_last, pinned):
    """Why each snapshot is retained; an empty list means it may be pruned."""
    reasons = {snapshot: [] for snapshot in snapshots}
    def mark(snapshot, reason, source):
        if not isinstance(snapshot, str) or not SNAPSHOT.fullmatch(snapshot):
            raise FactsError(f'Unreadable snapshot reference in {source}; resolve it before pruning')
        if snapshot not in reasons:
            raise FactsError(f'{source} names snapshot {snapshot}, which has no manifest in this bundle')
        if reason not in reasons[snapshot]: reasons[snapshot].append(reason)
    for snapshot in pinned: mark(snapshot, 'pinned with --keep', '--keep')
    newest = sorted(snapshots, key=lambda s: (snapshots[s].get('created_at') or '', s), reverse=True)
    for snapshot in newest[:keep_last]: mark(snapshot, f'newest {keep_last}', 'the bundle')
    latest = bundle / 'latest.json'
    if latest.is_file():
        mark(json.loads(latest.read_text()).get('snapshot'), 'named by latest.json', 'latest.json')
    for kind in ['receipts', 'repairs']:
        for folder in sorted((bundle / kind).glob('*')):
            if folder.is_dir() and any(folder.iterdir()):
                mark(folder.name, 'delivery receipt' if kind == 'receipts' else 'repair record', f'{kind}/{folder.name}')
    for receipt in sorted((root / 'storage/deliveries/postgres').glob('*/*.json')):
        linked = json.loads(receipt.read_text()).get('artifact_manifest')
        if linked is not None:
            mark(linked, 'linked by a PostgreSQL import receipt', f'PostgreSQL receipt {receipt.name}')
    return reasons


def _handoff_plan(root, bundle, keep_last, pinned):
    store = DirectoryStore(bundle) if bundle.is_dir() else None
    folder = bundle / 'manifests'
    if store is None or not folder.is_dir():
        return None
    snapshots = {}
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.name.startswith('.'): continue
        if path.suffix != '.json' or not SNAPSHOT.fullmatch(path.stem):
            raise FactsError(f'Unexpected file in the manifest folder: {path.name}; resolve it before pruning')
        # Every manifest must load: an unreadable one could reference any pool object.
        snapshots[path.stem] = load_manifest(bundle, path.stem)
    if not snapshots:
        return None
    reasons = _reasons(root, bundle, snapshots, keep_last, pinned)
    kept = {s for s, why in reasons.items() if why}
    referenced = {s: {f['sha256'] for f in payload['files']} for s, payload in snapshots.items()}
    kept_objects = set().union(*(referenced[s] for s in kept))
    any_objects = set().union(*referenced.values())
    pool = {path.name: path for path in _tree(bundle / 'objects')} if (bundle / 'objects').is_dir() else {}
    missing = sorted(kept_objects - set(pool))
    released = [path for name, path in pool.items() if name not in kept_objects and name in any_objects]
    unreferenced = [path for name, path in pool.items() if name not in any_objects]
    manifests = [store.path(manifest_key(s)) for s in sorted(snapshots) if s not in kept]
    # Export files a kept snapshot can restore, with the size it recorded for each.
    preserved = {}
    for snapshot in kept:
        for item in snapshots[snapshot]['files']:
            if match := EXPORT.fullmatch(item['path']):
                preserved.setdefault((match[1], match[2]), {}).setdefault(snapshot, {})[match[3]] = item['size']
    listing = [{'snapshot': s, 'created_at': snapshots[s].get('created_at'), 'files': len(snapshots[s]['files']),
                'logical_bytes': sum(f['size'] for f in snapshots[s]['files']),
                'action': 'keep' if s in kept else 'prune', 'kept_because': reasons[s]}
               for s in sorted(snapshots, key=lambda s: (snapshots[s].get('created_at') or '', s))]
    report = {'bundle': str(bundle), 'snapshots': listing, 'kept_snapshots': len(kept),
              'prunable_snapshots': len(snapshots) - len(kept),
              'pool': {'objects': len(pool), 'bytes': _size(pool.values())},
              'kept_objects_missing_from_pool': len(missing),
              'reclaimable': {
                  'manifests': {'count': len(manifests), 'bytes': _size(manifests)},
                  'objects_only_in_pruned_snapshots': {'count': len(released), 'bytes': _size(released)},
                  'objects_in_no_manifest': {'count': len(unreferenced), 'bytes': _size(unreferenced)}}}
    report['reclaimable_bytes'] = sum(part['bytes'] for part in report['reclaimable'].values())
    return {'report': report, 'delete': [*manifests, *released, *unreferenced], 'missing': missing, 'preserved': preserved}


def _export_plan(root, keep_exports, preserved):
    catalog = root / 'storage/catalog.sqlite'
    parents = sorted(path for path in (root / 'exports').glob('*/organized-v1') if path.is_dir())
    if not parents:
        return {'report': {'topics': [], 'reclaimable_bytes': 0}, 'delete': []}
    cited = set()
    if catalog.is_file():
        with sqlite3.connect(f'file:{catalog}?mode=ro', uri=True) as database:
            for path in catalog_artifacts(database):
                if match := EXPORT.fullmatch(path): cited.add((match[1], match[2]))
        database.close()
    topics, delete = [], []
    for parent in parents:
        topic = parent.parent.name
        folders = sorted(path for path in parent.iterdir() if path.is_dir() and path.name.startswith('snapshot_'))
        exported, reasons = {}, {folder.name: [] for folder in folders}
        for folder in folders:
            try: exported[folder.name] = json.loads((folder / 'manifest.json').read_text()).get('exported_at') or ''
            except (OSError, ValueError):
                exported[folder.name] = ''; reasons[folder.name].append('unreadable export manifest')
        try: current = json.loads((parent / 'latest.json').read_text()).get('snapshot')
        except (OSError, ValueError): current = None
        if current not in reasons:
            # Without a trustworthy pointer nothing here is provably superseded.
            for name in reasons: reasons[name].append('latest.json is missing or names no present snapshot')
        else:
            reasons[current].append('named by latest.json')
        for name in sorted(reasons, key=lambda n: (exported[n], n), reverse=True)[:keep_exports]:
            reasons[name].append(f'newest {keep_exports}')
        rows = []
        for folder in folders:
            name = folder.name; files = _tree(folder); size = _size(files)
            if (topic, name) in cited: reasons[name].append('referenced by the catalog')
            present = {path.relative_to(folder).as_posix(): path.stat().st_size for path in files}
            restorable = any(all(members.get(path) == length for path, length in present.items())
                             for members in preserved.get((topic, name), {}).values())
            if not reasons[name] and not restorable:
                reasons[name].append('not restorable from a kept handoff snapshot; back up first')
            rows.append({'snapshot': name, 'exported_at': exported[name] or None, 'bytes': size,
                         'restorable_from_kept_handoff': restorable,
                         'action': 'keep' if reasons[name] else 'prune', 'kept_because': reasons[name]})
            if not reasons[name]: delete.append(folder)
        topics.append({'topic': topic, 'snapshots': rows,
                       'reclaimable_bytes': sum(row['bytes'] for row in rows if row['action'] == 'prune')})
    return {'report': {'topics': topics, 'reclaimable_bytes': sum(t['reclaimable_bytes'] for t in topics)}, 'delete': delete}


def _plan(root, bundle, keep_last, keep_exports, pinned):
    handoff = _handoff_plan(root, bundle, keep_last, pinned)
    exports = _export_plan(root, keep_exports, handoff['preserved'] if handoff else {})
    legacy = _tree(root / 'storage/backups') if (root / 'storage/backups').is_dir() else []
    report = {'policy': {'keep_last': keep_last, 'keep_exports': keep_exports, 'pinned': sorted(pinned),
                         'always_kept': ['newest snapshots', 'latest.json', 'delivery receipts', 'repair records',
                                         'PostgreSQL import receipts', 'catalog-referenced exports',
                                         'exports no kept snapshot can restore']},
              'handoff': handoff['report'] if handoff else None,
              'organized_exports': exports['report'],
              'legacy_backups': {'path': 'storage/backups', 'files': len(legacy), 'bytes': _size(legacy),
                                 'action': 'report only; this command never deletes them'},
              'remote': 'not examined; replica objects are never deleted by prune'}
    report['reclaimable_bytes'] = (handoff['report']['reclaimable_bytes'] if handoff else 0) + exports['report']['reclaimable_bytes']
    return report, handoff, exports


def prune(root=ROOT, bundle=None, *, keep_last=1, keep_exports=1, pinned=(), apply=False):
    root = Path(root).resolve(); bundle = Path(bundle or root / 'storage/handoffs').resolve()
    if keep_last < 1 or keep_exports < 1:
        raise FactsError('Keep at least one handoff snapshot and one organized export per topic')
    pinned = set(pinned)
    if not apply:
        # No locks and no writes: a concurrent backup or export can make this report stale.
        report, _, _ = _plan(root, bundle, keep_last, keep_exports, pinned)
        return {'mode': 'dry-run', **report, 'note': 'Nothing was deleted. Re-run with --apply while collection, export and backup are idle.'}
    with writer_lock(root), writer_lock(bundle):
        report, handoff, exports = _plan(root, bundle, keep_last, keep_exports, pinned)
        if handoff and handoff['missing']:
            raise FactsError(f'{len(handoff["missing"])} objects of kept snapshots are missing from the pool; '
                             'verify the kept snapshots before pruning')
        # Manifests go first, so an interruption never leaves a manifest without its objects.
        for path in (handoff['delete'] if handoff else []):
            path.unlink()
        for folder in exports['delete']:
            # Rename first: a half-removed folder must not look like a complete export.
            doomed = folder.with_name('.prune-' + folder.name); folder.rename(doomed); shutil.rmtree(doomed)
        result = {'mode': 'applied', **report, 'applied_at': now()}
        journal(bundle / 'prunes' / (re.sub(r'[^0-9A-Za-z]', '', result['applied_at']) + '.json'), result)
        return result
