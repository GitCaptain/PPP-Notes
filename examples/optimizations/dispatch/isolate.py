"""Run dispatch measurements under JIT-Bench's reviewed exclusive-core helper."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import uuid


ACTIVE = 'isolation-proof-active.json'
MONITOR = 'isolation-monitor.jsonl'
MAX_SECONDS = 86400


def _prepare(jit: Path, out: Path):
    uid = os.geteuid()
    if not uid or out.stat().st_uid != uid:
        raise RuntimeError('Run as the unprivileged JIT-Bench account with a user-owned directory')
    if sys.path[0] != str(jit):
        sys.path.insert(0, str(jit))


@contextmanager
def monitored(jit: Path, out: Path, proof: Path):
    _prepare(jit, out)
    from bench_isolation import Guard

    guard = Guard(proof)
    with (out / ACTIVE).open('xb') as snapshot:
        snapshot.write(proof.read_bytes())
    guard.start(out / MONITOR)
    try:
        yield guard
    finally:
        guard.stop()  # Joins the sampling thread and checks once more.


def _samples(out: Path, digest: str):
    count = 0
    with (out / MONITOR).open() as stream:
        for line in stream:
            sample = json.loads(line)
            if sample.get('valid') is not True or sample.get('proof_sha256') != digest:
                raise RuntimeError('Invalid or unrelated isolation sample')
            count += 1
            yield sample
    if count < 2:
        raise RuntimeError('Missing isolation start/stop samples')


def launch(jit: Path, out: Path):
    _prepare(jit, out)

    runner = Path(__file__).resolve().with_name('bench.py')
    # Neither systemd-run invocation may expand variables or unit specifiers in paths.
    if any(re.search(r'[$%]', str(path)) for path in (jit, out, runner)):
        raise ValueError('Use paths without $ or % for isolated runs')
    unit = 'dispatch-supervisor-' + uuid.uuid4().hex + '.service'
    log = out / 'supervisor.log'
    log.touch(exist_ok=False)
    print(f'Status: systemctl status {unit}\nProgress: tail -f {shlex.quote(str(log))}', flush=True)
    result = subprocess.run([
        '/usr/bin/sudo', '-n', '/usr/bin/systemd-run', '--wait', '--unit=' + unit,
        '--service-type=exec', '--slice=system.slice', '--property=KillMode=process',
        f'--property=RuntimeMaxSec={MAX_SECONDS + 120}',
        f'--property=StandardOutput=append:{log}', f'--property=StandardError=append:{log}',
        f'--working-directory={jit}', '/usr/bin/python3', '-I', str(jit / 'exclusive_core.py'),
        '--max-seconds', str(MAX_SECONDS), '--frequency-khz', '2100000',
        '--command', '/usr/bin/python3', str(runner), '--worker', '--jit-bench', str(jit),
        '--out', str(out),
    ])

    verify_restoration(jit, out)
    result.check_returncode()


def verify_restoration(jit: Path, out: Path) -> dict:
    """Recheck a finished run against root records and current host controls."""
    _prepare(jit, out)
    from benchmark_analysis import validate_partition_evidence
    from benchmark_compare import save
    from verify_benchmark_compare import restored_state

    # The helper prints this before starting the worker. Check restoration even
    # if the worker failed before it could save its copy of the active proof.
    log = out / 'supervisor.log'
    lines = log.read_text().splitlines()
    match = re.fullmatch(r'ISOLATION PROOF: (/run/arksteed-exclusive-[0-9a-f]{32}/proof\.json)',
                         lines[0] if lines else '')
    if not match:
        raise RuntimeError(f'Missing supervisor proof; restoration unverified, see {log}')
    proof = Path(match[1])
    restoration = restored_state(proof)
    print(f'Live host restoration verified: {proof}', flush=True)
    if not lines[-1].startswith('RESTORED:') or not (out / 'finished.json').is_file():
        raise RuntimeError(f'Missing worker completion or supervisor restoration, see {log}')
    if proof.with_name('violation.json').exists():
        raise RuntimeError(f'Isolation violation recorded in {proof.parent}')
    raw = (out / ACTIVE).read_bytes()
    active = json.loads(raw)
    expected = dict(active, status='restored', frequency_restored=True, restore_errors=[])
    if active['status'] != 'active' or json.loads(proof.read_text()) != expected:
        raise RuntimeError('Captured active proof differs from supervisor proof')
    validate_partition_evidence(active, _samples(out, hashlib.sha256(raw).hexdigest()))
    save(out / 'restoration-verification.json', restoration)
    return restoration
