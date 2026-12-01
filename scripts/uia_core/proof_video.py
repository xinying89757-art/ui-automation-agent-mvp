"""Publish inspected, batch-bound clips as report evidence."""
from pathlib import Path
import re
import shutil

from .common import file_hash, inside, now, read_json, require


def publish(base, manifest, case_id, batch_id, assertion_id, sha256, clip=''):
    base = Path(base).resolve()
    require(all(isinstance(value, str) and re.fullmatch(pattern, value) for value, pattern in (
        (case_id, r'[\w.-]+'), (batch_id, r'[\w.-]+'), (assertion_id, r'A[1-9]\d*'),
        (sha256, r'[0-9a-f]{64}'))), 'Invalid proof video identity')
    require(isinstance(clip, str) and (not clip or bool(re.fullmatch(r'[a-z0-9_]+', clip))), 'Invalid video clip ID')
    case = manifest.get('cases', {}).get(case_id)
    require(case is not None, 'Unknown case')
    attempt = next((a for a in case.get('attempts', []) if a.get('batch_id') == batch_id), None)
    require(attempt is not None, 'No recorded attempt for this batch')
    rows = attempt.get('assertion_evidence') or []
    require(any(row.get('id') == assertion_id for row in rows), 'Assertion is absent from the batch receipt')
    root = Path('proof-video-quarantine') / batch_id
    stem = f'{case_id}-{assertion_id}' + (f'-{clip}' if clip else '')
    metadata = read_json(inside(base, str(root / f'{stem}.json')))
    expected = root / f'{stem}.webm'
    require(metadata == {'batch_id': batch_id, 'case_id': case_id, 'assertion_id': assertion_id,
                         'clip_id': clip, 'sha256': sha256, 'file': expected.as_posix()}, 'Candidate metadata does not match')
    source = inside(base, expected.as_posix())
    require(source.is_file() and file_hash(source) == sha256, 'Candidate video changed since inspection')
    destination = inside(base, f'proof-videos/{batch_id}/{stem}-{sha256}.webm')
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not destination.exists():
        temporary = destination.with_suffix('.tmp')
        shutil.copyfile(source, temporary)
        require(file_hash(temporary) == sha256, 'Video changed while copying')
        temporary.replace(destination)
        destination.chmod(0o600)
    require(file_hash(destination) == sha256, 'Published video hash mismatch')
    videos = attempt.setdefault('proof_videos', [])
    item = {'assertion_id': assertion_id, 'clip_id': clip, 'path': destination.relative_to(base).as_posix(),
            'sha256': sha256, 'inspected_at': now()}
    if not any(v.get('path') == item['path'] and v.get('sha256') == sha256 for v in videos):
        videos.append(item)
    return item
