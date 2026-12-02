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
    identity = {'batch_id': batch_id, 'case_id': case_id, 'assertion_id': assertion_id,
                'clip_id': clip, 'sha256': sha256, 'file': expected.as_posix()}
    require(isinstance(metadata, dict) and all(metadata.get(k) == value for k, value in identity.items()),
            'Candidate metadata does not match')
    require(set(metadata) <= set(identity) | {'duration_ms', 'incomplete', 'checkpoints'},
            'Unsupported proof video metadata')
    checkpoints = metadata.get('checkpoints', [])
    require(isinstance(checkpoints, list) and len(checkpoints) <= 12, 'Invalid proof checkpoints')

    def checked_source(relative, checksum):
        source = inside(base, relative.as_posix())
        require(source.is_file() and file_hash(source) == checksum, 'Candidate media changed since inspection')
        return source

    video = checked_source(expected, sha256)
    frames = []
    for i, checkpoint in enumerate(checkpoints, 1):
        relative = root / f'{stem}-frame-{i}.jpg'
        require(isinstance(checkpoint, dict) and checkpoint.get('file') == relative.as_posix() and
                isinstance(checkpoint.get('label'), str) and 0 < len(checkpoint['label']) <= 80 and
                isinstance(checkpoint.get('sha256'), str) and re.fullmatch(r'[0-9a-f]{64}', checkpoint['sha256']),
                'Invalid proof checkpoint identity')
        frames.append((checked_source(relative, checkpoint['sha256']), checkpoint))

    def publish_file(source, checksum):
        destination = inside(base, f'proof-videos/{batch_id}/{source.stem}-{checksum}{source.suffix}')
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not destination.exists():
            temporary = destination.with_suffix('.tmp')
            try:
                shutil.copyfile(source, temporary)
                require(file_hash(temporary) == checksum, 'Media changed while copying')
                temporary.chmod(0o600)
                temporary.replace(destination)
            finally:
                if temporary.exists():
                    temporary.unlink()
        require(file_hash(destination) == checksum, 'Published media hash mismatch')
        return destination.relative_to(base).as_posix()

    duration = metadata.get('duration_ms')
    require(duration is None or type(duration) is int and 0 < duration <= 120_000, 'Invalid clip duration')
    videos = attempt.setdefault('proof_videos', [])
    item = {'assertion_id': assertion_id, 'clip_id': clip, 'path': publish_file(video, sha256),
            'sha256': sha256, 'inspected_at': now()}
    if duration is not None:
        item.update(duration_ms=duration, incomplete=metadata.get('incomplete') is True,
                    checkpoints=[{'label': frame['label'], 'sha256': frame['sha256'],
                                  'path': publish_file(source, frame['sha256'])}
                                 for source, frame in frames])
    if not any(v.get('path') == item['path'] and v.get('sha256') == sha256 for v in videos):
        videos.append(item)
    return item
