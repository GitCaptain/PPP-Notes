#!/usr/bin/env python3
"""Build and validate without privileges; measure only under JIT-Bench isolation."""
import argparse
import csv
import hashlib
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True
import generate
import isolate

HERE = Path(__file__).resolve().parent
LAYOUTS = ('compact', 'wide', 'irregular')
POLY = ((3, 2), (8, 4), (100, 2))
DOMAINS = POLY + tuple((100, 2**i) for i in range(2, 7)) + ((1024, 8), (1024, 64))
PROFILES = ('d95', 'd50', 'blocks50', 'hot90')
ALGORITHMS = ('dense', 'delta', 'ids', 'linear', 'simd', 'bitmap', 'hash', 'guard', 'single', 'single_hint')
FORMULAS = ('poly', 'poly_hint', 'cmp')
FLAGS = ('-std=c++17', '-O3', '-march=native', '-fno-vectorize', '-fno-slp-vectorize', '-Wall', '-Wextra', '-Werror')
REPEATS = 20
FIELDS = ['layout', 'width', 'exact', 'profile', 'stage', 'trial', 'seed', 'position',
          'algorithm', 'bytes', 'calls', 'elapsed_ns', 'trace', 'default_count', 'first_count']


def cases(suite):
    for layout in LAYOUTS:
        for domain in DOMAINS:
            for profile in PROFILES:
                for stage in ('call', 'lookup'):
                    methods = ALGORITHMS + (FORMULAS if domain in POLY else ())
                    if suite == 'focus':
                        if layout == 'irregular' and stage == 'call':
                            if profile not in ('d95', 'd50') and domain not in ((3, 2), (100, 16), (1024, 64)):
                                continue
                        elif domain in POLY and profile == 'd50':
                            methods = ('dense',) + FORMULAS
                        else:
                            continue
                    yield (layout, *domain, profile, stage), methods


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + '\n')


def output(*args):
    return subprocess.check_output(args, text=True)


def build(out, layout, compiler):
    folder = out/layout
    folder.mkdir()
    generate.generate(folder, layout)
    exe = folder/'dispatch'
    subprocess.run([compiler, *FLAGS, '-I', folder, HERE/'dispatch.cpp', folder/'handlers.S', '-o', exe], check=True)
    assembly = output('objdump', '-Cd', '-Mintel', exe)
    (folder/'dispatch.asm').write_text(assembly)
    # Inspect the actual hot loops. A hint is not an instruction guarantee.
    with (folder/'codegen.txt').open('w') as f:
        for block in assembly.split('\n\n'):
            name = block.split('\n', 1)[0]
            if 'batch<' in name or '<_Z5batch' in name:
                insns = re.findall(r'\t(cmov\w+|j\w+|call|vpcmpeq\w*)\s', block)
                print(name, *insns, file=f)
    libs = re.findall(r'(?:=> |^\s*)(/\S+) \(', output('ldd', exe), re.M)
    return {str(p): digest(p) for p in (exe, folder/'handlers.S', folder/'generated.h', *map(Path, libs))}


def validate(out):
    for layout in LAYOUTS:
        for width, exact in DOMAINS:
            subprocess.run([out/layout/'dispatch', str(width), str(exact), 'check'], check=True)
    print('All address checks passed for all three layouts.', flush=True)


def check_files(files):
    for path, expected in files.items():
        if digest(Path(path)) != expected:
            raise RuntimeError(f'Input changed: {path}')


def execute(out, case, methods, trial, ms):
    layout, w, h, profile, stage = case
    # Same trace for all implementations and layouts. D50 and blocks50 differ only in order.
    seed = 193939 + trial * 7919
    order = list(methods)
    random.Random(727 + trial//2).shuffle(order)
    if trial % 2:
        order.reverse()
    lines = output(out/layout/'dispatch', str(w), str(h), profile, str(seed), stage, str(ms), *order)
    rows = []
    for index, (expected, line) in enumerate(zip(order, lines.splitlines(), strict=True)):
        name, *numbers = line.split(',')
        size, calls, elapsed, trace, defaults, first = map(int, numbers)
        if name != expected or elapsed < ms*1_000_000 or not calls:
            raise RuntimeError('Invalid sample: ' + line)
        rows.append((*case, trial, seed, index, name, size, calls, elapsed, trace, defaults, first))
    if len({r[-3:] for r in rows}) != 1:
        raise RuntimeError('Trace mismatch')
    return rows


def worker(out, jit, proof):
    plan = json.loads((out/'plan.json').read_text())
    blocks = list(cases(plan['suite']))
    with isolate.monitored(jit, out, proof) as guard:
        check_files(plan['files'])
        validate(out)
        with (out/'raw.csv').open('x') as stream:
            writer = csv.writer(stream)
            writer.writerow(FIELDS)
            for trial in range(REPEATS):
                random.Random(12345+trial).shuffle(blocks)
                for i, (case, methods) in enumerate(blocks, 1):
                    print(f'{trial+1}/{REPEATS} block {i}/{len(blocks)}:', *case, flush=True)
                    writer.writerows(execute(out, case, methods, trial, 1000))
                    stream.flush()
                    guard.check()
        check_files(plan['files'])
    save(out/'finished.json', {name: digest(out/name) for name in ('raw.csv', 'plan.json', isolate.MONITOR)})


def summarize(out):
    finished = json.loads((out/'finished.json').read_text())
    check_files({out/name: finished[name] for name in ('raw.csv', 'plan.json', isolate.MONITOR)})
    suite = json.loads((out/'plan.json').read_text())['suite']
    groups = defaultdict(dict)
    with (out/'raw.csv').open() as stream:
        for r in csv.DictReader(stream):
            case = (r['layout'], int(r['width']), int(r['exact']), r['profile'], r['stage'])
            group = groups[case, int(r['trial'])]
            if r['algorithm'] in group or int(r['elapsed_ns']) < 10**9:
                raise RuntimeError('Duplicate or short sample')
            group[r['algorithm']] = int(r['bytes']), int(r['elapsed_ns']) / int(r['calls'])
    rows = []
    for case, methods in cases(suite):
        series = [groups.pop((case, i)) for i in range(REPEATS)]
        if any(set(g) != set(methods) for g in series):
            raise RuntimeError(f'Incomplete data: {case}')
        for name in methods:
            times = [g[name][1] for g in series]
            ratios = [g[name][1]/g['dense'][1] for g in series]
            q1, median, q3 = statistics.quantiles(times, n=4, method='inclusive')
            relative = statistics.quantiles(ratios, n=4, method='inclusive')
            stats = [min(times), q1, median, q3, max(times), (q3-q1)/median, *relative]
            rows.append((*case, name, series[0][name][0], len(times), *(f'{x:.6f}' for x in stats)))
    if groups:
        raise RuntimeError('Unexpected measurement blocks')
    with (out/'summary.csv').open('w') as stream:
        writer = csv.writer(stream)
        writer.writerow(FIELDS[:5] + ['algorithm', 'bytes', 'repeats', 'min_ns', 'q1_ns', 'median_ns',
                                      'q3_ns', 'max_ns', 'iqr_over_median', 'ratio_q1', 'ratio_median', 'ratio_q3'])
        writer.writerows(rows)
    print('Verified results:', out/'summary.csv')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--run', action='store_true', help='requires sudo -v; disables Turbo host-wide during measurement')
    modes.add_argument('--smoke', action='store_true', help='unprivileged correctness and short execution checks only')
    modes.add_argument('--verify', action='store_true', help='check restoration and analyze a completed --out')
    modes.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--isolation-proof', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--jit-bench', type=Path, default=Path('../JIT-Bench'))
    parser.add_argument('--out', type=Path)
    parser.add_argument('--cxx', default=os.environ.get('CXX', 'clang++'))
    parser.add_argument('--suite', choices=('focus', 'full'), default='focus')
    args = parser.parse_args()
    if not os.geteuid():
        parser.error('Run as your normal account, not under sudo')
    jit = args.jit_bench.resolve()
    if args.worker or args.verify:
        if not args.out:
            parser.error('--out required')
        out = args.out.resolve(strict=True)
        if json.loads((out/'plan.json').read_text())['smoke']:
            parser.error('Smoke output is not an isolated measurement')
        if args.worker:
            if not args.isolation_proof:
                parser.error('missing isolation proof')
            worker(out, jit, args.isolation_proof)
        else:
            isolate.verify_restoration(jit, out)
            summarize(out)
        return
    compiler = shutil.which(args.cxx)
    if not compiler or 'clang' not in output(compiler, '--version'):
        parser.error('specify --cxx /absolute/path/to/clang++')
    compiler = str(Path(compiler).absolute())
    stamp = time.strftime('%Y%m%d-%H%M%S')
    out = (args.out or Path.home()/'.cache'/'pp-dispatch'/stamp).resolve()
    out.mkdir(parents=True, exist_ok=False)
    print('Output:', out, flush=True)
    files = {str(HERE/p): digest(HERE/p) for p in ('dispatch.cpp','bench.py','isolate.py','generate.py')}
    if args.run:
        for name in ('exclusive_core.py', 'bench_isolation.py'):
            files[str(jit/name)] = digest(jit/name)
    with ThreadPoolExecutor(max_workers=3) as pool:
        for result in pool.map(lambda layout: build(out, layout, compiler), LAYOUTS):
            files.update(result)
    save(out/'plan.json', dict(suite=args.suite, smoke=args.smoke, compiler=compiler,
                              version=output(compiler,'--version'), flags=FLAGS, files=files,
                              repeats=REPEATS, cpu=output('lscpu')))
    validate(out)
    if args.smoke:
        check_files(files)
        for case, methods in cases(args.suite):
            execute(out, case, methods, 0, 1)
        print('Smoke passed. No isolation or performance claim.')
        return
    seconds = REPEATS * sum(len(m) for _, m in cases(args.suite))
    print(f'{seconds} one-second samples plus warmup and validation.', flush=True)
    isolate.launch(jit, out)
    summarize(out)


if __name__ == '__main__':
    main()
