"""Receipt-bound evidence for independent validation copies, without reruns."""
from __future__ import annotations

import hashlib
import json
import math
import tempfile
import time
from pathlib import Path
from typing import Any

from .postprocessing_evidence import collect_postprocessing_evidence


def safe_path(case: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = case / path
    if not path.resolve().is_relative_to(case.resolve()):
        raise ValueError(f"evidence path outside case: {value}")
    current = path
    while current != case and current != current.parent:
        if current.is_symlink():
            raise ValueError(f"evidence path contains symlink: {value}")
        current = current.parent
    return path.resolve()


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def find_receipt(case: Path, log_path: str) -> Path | None:
    matches = []
    receipts = list((case/'task/.runtime').glob('*/execution.json'))
    if len(receipts) > 128:
        raise ValueError('too many execution receipts; select execution_receipt explicitly')
    for path in receipts:
        safe_path(case, str(path))
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError('execution receipt exceeds size limit')
        data = json.loads(path.read_text())
        if any(item.get('log') == log_path for item in data.get('cases', {}).values()):
            matches.append(path)
    if len(matches) > 1:
        raise ValueError('multiple execution receipts match run log; select execution_receipt explicitly')
    return matches[0] if matches else None


def _collect_groups(case: Path, receipt: Path, *, target_steps: int,
                   batch_scan_bytes: int, total_scan_bytes: int,
                   max_scan_seconds: int) -> dict[str, Any]:
    from .solver_evidence import collect_solver_evidence, configuration_evidence
    receipt = safe_path(case, str(receipt))
    if receipt.stat().st_size > 4 * 1024 * 1024:
        raise ValueError('execution receipt exceeds size limit')
    data = json.loads(receipt.read_text())
    if not isinstance(data.get('cases'), dict) or not 1 <= len(data['cases']) <= 128:
        raise ValueError('execution receipt needs 1–128 groups')
    deadline = time.monotonic() + max_scan_seconds
    manifest = safe_path(case, str(receipt.with_name('manifest.json')))
    if digest(manifest) != data['manifest_sha256']:
        raise ValueError('execution manifest hash mismatch')
    groups = {}
    remaining = total_scan_bytes
    for name, item in data['cases'].items():
        if time.monotonic() >= deadline:
            raise ValueError('group evidence time budget exceeded')
        if len(item.get('postprocessing', [])) > 128:
            raise ValueError('too many group postprocessing tables')
        source = safe_path(case, item['case_path'])
        if not source.is_dir():
            raise ValueError(f'group case missing: {name}')
        low, high = map(float, item['physical_time_range_s'])
        if not all(map(math.isfinite, (low, high))) or low > high:
            raise ValueError('invalid physical time range')
        log = safe_path(case, item['log'])
        begin, end = item['log_byte_start'], item['log_byte_end']
        if not (isinstance(begin, int) and isinstance(end, int)
                and 0 <= begin < end <= log.stat().st_size and end-begin <= remaining):
            raise ValueError(f'invalid or over-budget log interval: {name}')
        remaining -= end-begin
        # Stream only the declared byte interval into a disposable parser input.
        (case/'temp').mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='group-evidence-',dir=case/'temp') as directory:
            segment = Path(directory)/'segment.log'
            hash_value = hashlib.sha256()
            with log.open('rb') as inp, segment.open('wb') as out:
                inp.seek(begin)
                left = end-begin
                while left:
                    block = inp.read(min(left, 1024*1024))
                    if not block:
                        raise ValueError('log interval truncated')
                    hash_value.update(block)
                    out.write(block)
                    left -= len(block)
            if hash_value.hexdigest() != item['log_segment_sha256']:
                raise ValueError(f'log segment hash mismatch: {name}')
            evidence = collect_solver_evidence(segment, target_steps=target_steps,
                batch_scan_bytes=batch_scan_bytes, total_scan_bytes=total_scan_bytes,
                max_scan_seconds=max(1, int(deadline-time.monotonic())))
        tables = []
        for table in item.get('postprocessing', []):
            path = safe_path(case, table['path'])
            if not path.is_relative_to(source) or path.relative_to(source).parts[0] != 'postProcessing':
                raise ValueError(f'postprocessing outside group: {name}')
            if digest(path) != table['sha256']:
                raise ValueError(f'postprocessing hash mismatch: {path}')
            tables.append(path)
        evidence['log'].update(path=item['log'], byte_start=begin, byte_end=end,
                               segment_sha256=item['log_segment_sha256'])
        evidence['case_path'] = str(source.relative_to(case))
        evidence['physical_time_range_s'] = [low, high]
        evidence['returncode'] = item.get('returncode')
        evidence['configuration'] = configuration_evidence(source)
        evidence['postprocessing'] = collect_postprocessing_evidence(
            source, time_range=(low, high), paths=tables)
        evidence['postprocessing']['source_case'] = evidence['case_path']
        evidence['postprocessing']['file_hashes'] = {t['path']: t['sha256'] for t in item.get('postprocessing', [])}
        evidence['postprocessing']['time_range_s'] = [low, high]
        groups[name] = evidence
    return {
        'schema': 'openfoam-grouped-solver-evidence/v1',
        'execution_receipt': str(receipt.relative_to(case)),
        'execution_receipt_sha256': digest(receipt),
        'manifest_sha256': data['manifest_sha256'], 'groups': groups,
        'fatal_markers': sorted({m for g in groups.values() for m in g['fatal_markers']}),
        'coverage': {'steps_found': sum(g['coverage']['steps_found'] for g in groups.values()),
                     'target_steps': target_steps*len(groups),
                     'bytes_examined': sum(g['coverage']['bytes_examined'] for g in groups.values()),
                     'coverage_limited': any(g['coverage']['coverage_limited'] for g in groups.values())},
        'postprocessing': {'status': 'group_scoped', 'root_case_excluded': True},
        'analysis_limits': ['Independent groups must not be merged into one convergence trend.',
                            'Only receipt-listed tables and physical time ranges are used.',
                            'Execution success does not establish physical validation.'],
    }


def collect_groups(case: Path, receipt: Path, **limits: Any) -> dict[str, Any]:
    """Reject incomplete receipts without silently substituting root-case evidence."""
    try:
        return _collect_groups(case.resolve(), receipt, **limits)
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError) as exc:
        raise ValueError(f'invalid execution receipt: {exc}') from exc
