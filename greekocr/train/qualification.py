"""Scientific admission contracts; never manufacture a qualification receipt.

Short controls keep the actual recipe/population and use an external update cap.
Paths below are custody references, not network locations or approval signatures.
"""
import copy
import json
import math
import os
from pathlib import Path

from .longdata import sha


MONITOR_PROTOCOL = 'C4-memory-5s-15s-trend900-v1'
CUDA_CHECKS = ('uninterrupted_resumed_exact', 'uninterrupted_branched_exact',
               'actual_TERM_recovered', 'segment_off_exact')
MEMORY_CHECKS = ('full_metadata_and_plan', 'representative_and_worst_widths',
                 'repeated_worker_lifecycle', 'two_fresh_transitions', 'workers_exited',
                 'compact_cpu_ctc', 'complete_pooled_dev', 'checkpoint_TERM_resume_finish',
                 'generation_overlap_measured_or_disabled')
# These locations are replaced by hashes/header identity in the scope below.
INPUT_PATHS = ('reconstruction_receipt', 'removal_receipt', 'accepted_generator', 'fresh_manifest')


def scope(binding):
    """Explicitly permitted differences; every other config field must match."""
    result = copy.deepcopy(binding)
    config = result['config']
    for key in (*INPUT_PATHS, 'purpose', 'cuda_qualification_receipt', 'memory_qualification_receipt'):
        config.pop(key, None)
    # Never bind one qualification receipt into another (no circular hashes).
    for key in ('cuda_qualification_sha256', 'memory_qualification_sha256'):
        result['input_receipts'].pop(key, None)
    return result


def raw_evidence(receipt, receipt_path, checks):
    evidence = receipt.get('evidence', {})
    for check in checks:
        refs = evidence.get(check)
        if not isinstance(refs, list) or not refs:
            raise ValueError('qualification raw evidence missing: ' + check)
        for ref in refs:
            path = Path(receipt_path).parent / ref['path']
            if not path.is_file() or sha(path) != ref.get('sha256'):
                raise ValueError('qualification raw evidence mismatch: ' + check)


def require_cuda(path, binding):
    receipt = json.loads(Path(path).read_text())
    runtime = binding['runtime']
    gpu = runtime.get('gpu') or {}
    if (receipt.get('schema') != 'C4-CUDA-v1' or receipt.get('successful') is not True
        or receipt.get('device') != 'cuda' or receipt.get('model') != 'compact'
        or binding['config']['device'] != 'cuda'
        or not gpu.get('uuid') or not gpu.get('driver')
        or not runtime.get('autocast_dtype')
        or receipt.get('scope') != scope(binding)
        or any(receipt.get('checks', {}).get(k) is not True for k in CUDA_CHECKS)):
        raise ValueError('actual compact target CUDA qualification required: scope/target/check mismatch')
    raw_evidence(receipt, path, CUDA_CHECKS)
    return sha(path)


def _cgroup2_mounts():
    """Kernel mount inventory; a scratch directory is not a cgroup."""
    import re
    mounts = []
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left, right = line.split(' - ', 1)
        if right.split()[0] == 'cgroup2':
            mount = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), left.split()[4])
            mounts.append(Path(mount).resolve())
    return mounts


def require_memory(path, binding):
    receipt = json.loads(Path(path).read_text())
    if (receipt.get('schema') != 'C4-memory-v1' or receipt.get('successful') is not True
        or receipt.get('scope') != scope(binding)
        or receipt.get('monitor_protocol') != MONITOR_PROTOCOL
        or any(receipt.get('checks', {}).get(k) is not True for k in MEMORY_CHECKS)):
        raise ValueError('successful target/config/population memory qualification required')
    measurements = receipt.get('measurements', {})
    keys = ('ram_limit_bytes', 'ram_peak_bytes', 'aggregate_pss_peak_bytes',
            'gpu_capacity_bytes', 'gpu_peak_bytes', 'shm_capacity_bytes', 'shm_peak_bytes',
            'sample_interval_max_seconds', 'oom_events_delta')
    if any(type(measurements.get(k)) not in (int, float) or not math.isfinite(measurements[k])
           or measurements[k] < 0 for k in keys):
        raise ValueError('memory qualification measurements missing/nonfinite')
    m = measurements
    # Require kernel cgroup membership, not just a caller-selected memory.max.
    cg = Path(os.environ.get('LONGTRAIN_CGROUP', '/nonexistent'))
    try:
        cg = cg.resolve(strict=True)
        if (not any(cg.is_relative_to(mount) for mount in _cgroup2_mounts())
            or os.getpid() not in map(int, (cg / 'cgroup.procs').read_text().split())):
            raise ValueError('process is not in the monitored cgroup v2')
        ram = int((cg / 'memory.max').read_text())
        shm = os.statvfs('/dev/shm')
        shm_capacity = shm.f_blocks * shm.f_frsize
        shm_used = (shm.f_blocks - shm.f_bavail) * shm.f_frsize
    except (OSError, ValueError) as exc:
        raise ValueError('finite monitored LONGTRAIN_CGROUP membership and launch shared memory required') from exc
    gpu = (binding['runtime'].get('gpu') or {}).get('total_memory')
    if (ram != m['ram_limit_bytes'] or gpu != m['gpu_capacity_bytes']
        or ram <= 0 or gpu <= 0 or shm_capacity <= 0
        or shm_capacity != m['shm_capacity_bytes']
        or m['ram_peak_bytes'] >= ram - max(.2 * ram, 8 * 2**30)
        or m['gpu_peak_bytes'] >= gpu - max(.2 * gpu, 2 * 2**30)
        or max(m['shm_peak_bytes'], shm_used) >= .8 * shm_capacity
        or m['sample_interval_max_seconds'] > 5 or m['oom_events_delta'] != 0):
        raise ValueError('memory qualification capacity/ceiling mismatch')
    raw_evidence(receipt, path, MEMORY_CHECKS)
    return sha(path)
