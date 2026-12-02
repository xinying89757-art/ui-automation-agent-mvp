"""Validation and run receipts for independently exercised feature maps."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path

from .common import atomic_write, digest, file_hash, now, read_json, require
from .secrets import scrub_text

STATUSES = {'draft', 'verified', 'stale', 'needs_review'}
DEADLINE_MS = 600_000


def map_file(root, value):
    require(isinstance(value, str) and value, 'Feature map requires map_file')
    root = Path(root).resolve()
    directory = root / 'features'
    relative = Path(value)
    path = root / relative
    require(relative.parts[:1] == ('features',) and '..' not in relative.parts and
            path.suffix == '.md' and directory in path.resolve().parents and path.is_file(),
            'Missing or invalid feature map path', value)
    return path


def evidence_file(base, value):
    require(isinstance(value, str) and value, 'Feature map evidence requires a relative path')
    base = Path(base).resolve()
    relative = Path(value)
    path = base / relative
    require(not relative.is_absolute() and '..' not in relative.parts and
            base in path.resolve().parents and path.is_file(), 'Missing or invalid run evidence', value)
    return path


def validate_entry(root, feature, knowledge_ids):
    require(isinstance(feature, dict) and isinstance(feature.get('name'), str) and feature['name'].strip(),
            'Feature requires a name')
    for key in ('aliases', 'knowledge_refs'):
        values = feature.get(key)
        require(isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values),
                'Invalid feature ' + key)
    for ref in feature['knowledge_refs']:
        require(ref in knowledge_ids, 'Missing feature knowledge reference', ref)
    if not {'map_file', 'status', 'verification'} & feature.keys():
        return
    status = feature.get('status', 'draft')
    require(isinstance(status, str) and status in STATUSES, 'Invalid feature map status')
    path = map_file(root, feature.get('map_file')) if 'map_file' in feature or status == 'verified' else None
    if path:
        for link in re.findall(r'(?<!!)\[[^\]]+\]\(([^)]+)\)', path.read_text(encoding='utf-8')):
            target = link.split('#', 1)[0]
            if not target or re.match(r'^[a-z][a-z0-9+.-]*:', target, re.I):
                continue
            resolved = (path.parent / target).resolve()
            require(Path(root).resolve().parent in resolved.parents and resolved.is_file(),
                    'Missing or invalid feature map link', link)
    verification = feature.get('verification')
    if status == 'verified' or verification is not None:
        require(isinstance(verification, dict), 'Verified feature requires a verification record')
        require(all(isinstance(verification.get(key), str) and verification[key].strip()
                    for key in ('run_id', 'environment', 'verified_at', 'map_sha256', 'evidence', 'evidence_sha256')),
                'Incomplete feature verification record')
        try:
            date.fromisoformat(verification['verified_at'])
        except ValueError:
            require(False, 'Invalid feature verification date')
        ref = Path(verification['evidence'])
        require(not ref.is_absolute() and '..' not in ref.parts and ref.parts[:2] == ('evidence', 'feature-maps'),
                'Invalid verification evidence path')
        require(all(re.fullmatch(r'[0-9a-f]{64}', verification[key])
                    for key in ('map_sha256', 'evidence_sha256')), 'Invalid feature verification digest')
        if status == 'verified':
            require(feature.get('environment') == verification['environment'], 'Feature verification environment differs')
            require(file_hash(path) == verification['map_sha256'], 'Verified feature map content changed')


def record(base, manifest, data):
    from . import knowledge

    require(isinstance(data, dict), 'Feature map check must be an object')
    feature_id = data.get('feature_id')
    require(isinstance(feature_id, str) and feature_id, 'Missing feature ID')
    feature = knowledge.catalog('feature-map.yaml').get('features', {}).get(feature_id)
    require(feature, 'Unknown feature', feature_id)
    require(feature.get('environment') == (manifest.get('config', {}).get('environment') or {}).get('id'),
            'Feature map check environment does not match')
    path = map_file(knowledge._root(), feature.get('map_file'))
    map_bytes = path.read_bytes()
    sha = hashlib.sha256(map_bytes).hexdigest()
    require(data.get('map_sha256') == sha, 'Feature map changed since the check')
    ids = re.findall(r'^### (F[0-9]+)\s', map_bytes.decode('utf-8'), flags=re.M)
    require(ids and len(ids) == len(set(ids)), 'Feature map needs unique F-numbered steps')
    for key in ('duration_ms', 'exploration_ms', 'human_prompts'):
        require(type(data.get(key)) is int and data[key] >= 0, 'Invalid feature check ' + key)
    require(data['exploration_ms'] <= data['duration_ms'], 'Exploration exceeds elapsed time')
    for key in ('independent_operator', 'cleanup_verified'):
        require(type(data.get(key)) is bool, 'Invalid feature check ' + key)
    rows = data.get('steps')
    require(isinstance(rows, list), 'Feature check requires steps')
    observed = {}
    for row in rows:
        require(isinstance(row, dict) and row.get('id') in ids and row['id'] not in observed
                and row.get('outcome') in ('passed', 'blocked'), 'Invalid feature check step')
        ref = row.get('evidence')
        require(isinstance(ref, str) and Path(ref).parts[:1] == ('evidence',),
                'Feature map step notes must be in the run evidence directory')
        observed[row['id']] = {'id': row['id'], 'outcome': row['outcome'], 'evidence': ref,
                               'sha256': file_hash(evidence_file(base, ref))}
    blocker = data.get('blocker', '')
    require(isinstance(blocker, str), 'Invalid feature check blocker')
    complete = len(observed) == len(ids) and all(row['outcome'] == 'passed' for row in observed.values())
    require(complete or blocker.strip(), 'Record where the map check stopped')
    eligible = (complete and not blocker.strip() and data['cleanup_verified'] and data['independent_operator']
                and not data['human_prompts'] and data['duration_ms'] <= DEADLINE_MS)
    receipt = {key: data[key] for key in ('feature_id', 'map_sha256', 'duration_ms', 'exploration_ms',
                                         'human_prompts', 'cleanup_verified', 'independent_operator')}
    receipt.update(steps=[observed[k] for k in ids if k in observed], environment=feature['environment'],
                   blocker=blocker, eligible=eligible)
    serialized = json.dumps(receipt, ensure_ascii=False)
    require(scrub_text(serialized, manifest['config']) == serialized, 'Feature check includes sensitive metadata')
    checks = manifest.setdefault('feature_map_checks', [])
    receipt_id = digest(receipt)
    existing = next((row for row in checks if row.get('id') == receipt_id), None)
    if existing:
        return existing
    snapshot = 'evidence/feature-maps/' + sha + '.md'
    snapshot_path = Path(base) / snapshot
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_bytes(map_bytes)
    receipt.update(id=receipt_id, checked_at=now(), run_id=manifest['run_id'], map_snapshot=snapshot)
    ref = 'evidence/feature-maps/' + receipt_id + '.json'
    atomic_write(Path(base) / ref, receipt)
    projection = dict(receipt, evidence=ref, evidence_sha256=file_hash(Path(base) / ref))
    checks.append(projection)
    return projection


def verification_for(base, manifest, ident, refs):
    matches = [row for row in manifest.get('feature_map_checks', [])
               if row['feature_id'] == ident and row['evidence'] in refs and row['eligible']]
    require(len(matches) == 1, 'Verified map requires one eligible independent check')
    row = matches[0]
    require(file_hash(evidence_file(base, row['evidence'])) == row['evidence_sha256'],
            'Feature map check evidence changed')
    require(file_hash(evidence_file(base, row['map_snapshot'])) == row['map_sha256'],
            'Feature map check snapshot changed')
    require(all(file_hash(evidence_file(base, step['evidence'])) == step['sha256'] for step in row['steps']),
            'Feature map step evidence changed')
    return {'run_id': manifest['run_id'], 'environment': row['environment'], 'verified_at': row['checked_at'][:10],
            'map_sha256': row['map_sha256'], 'evidence': row['evidence'], 'evidence_sha256': row['evidence_sha256']}
