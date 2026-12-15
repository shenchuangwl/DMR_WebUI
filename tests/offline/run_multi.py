"""Run the NEW multi-coin tests offline: P1 (single-coin-compatible parameterisation of bit/, BM-01..BM-10)
and P2 (the multi-coin engine bit/multi, BM-11..BM-20, dry-run).

Usage:  /usr/bin/python3 tests/offline/run_multi.py --out /dir/outside/the/repo/multi-p1-rN
        (optional: --only test_p1_logger --only test_p2_smoke  to run a subset)

Safety model: the same as tests/offline/run.py.
  * prepare.py stages an allow-listed source snapshot with a SYNTHETIC config under <out>/isolated.
  * Every test process is started through no_network.py (seccomp: connect/sendto/sendmsg -> EPERM).
  * guard/sitecustomize.py is first on PYTHONPATH: reads of the repository and writes outside <out> are denied.
  * Nothing is executed from the repository itself; <out> must be new and outside the repository.

On top of prepare.py this runner stages
  * tests/offline/multi/*.py                     -> <out>/multi
  * bit/bit_short_term_main.py, bit_long_term_main.py -> <out>/isolated/bit   (BM-10: imported, never run as __main__)
  * a second tree <out>/isolated_cfg with ONLY the real bit/config/{bit_config,bit_short_term_config,
    bit_long_term_config}.py and an EMPTY bit/config/__init__.py (so no .env is loaded) for TV-06/TV-07.
    These three files are copied only if they exist and none of them contains a literal credential;
    otherwise the config test is skipped and reported. The child environment is built from scratch, so
    no API key variable reaches the tests.
  * a third tree <out>/isolated_p2 for the P2 engine tests: the prepare.py snapshot (strategy, bit/common,
    bit/utils, root common, feature_switches.py, the two entry files; without bit/B_TEST and switch_model.py)
    plus bit/multi/**/*.py, bit/bit_multi_main.py, bit/config/bit_multi_config.py and the REAL
    bit/config/{bit_config,bit_short_term_config,bit_long_term_config}.py in place of the synthetic ones
    (the engine needs make_symbol_config and the full timeframe tables), under the same credential check
    (extended to bit_multi_config.py), again with an EMPTY bit/config/__init__.py and the synthetic
    bit/config/config.py (log constants only). A valid bit/data/config/model_state.json is written into
    this tree at staging time, i.e. before any test process can import bit.config.feature_switches.
    The P1 trees are not touched by this, so the P1 tests run exactly as before.
  * The config test and the P2 tests check against the ORIGINAL strategy config (DMR 6/12 periods,
    correction sequence table). A bit_config.py made from bit_config.example.py carries neither and is
    recognised by its line BIT_CONFIG_IS_TEMPLATE = True: those labels are then skipped and reported,
    except the labels in TEMPLATE_INDEPENDENT, which do not depend on the strategy config.

It also takes a stat-only snapshot (size, mtime) of the real bit/data and data directories before and
after the tests and fails if anything there changed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MULTI = HERE / 'multi'

MAIN_TREE_TESTS = ['test_p1_logger', 'test_p1_config_inject', 'test_p1_state_files',
                   'test_p1_open_permit', 'test_p1_events', 'test_p1_entries']
CFG_TREE_TESTS = ['test_p1_symbol_config']
P2_TREE_TESTS = ['test_p2_smoke']
P2_TREE_TESTS += ['test_p2_bridge_commands']
P2_TREE_TESTS += ['test_p2_permit_cycle']
P2_TREE_TESTS += ['test_p2_live_paths']
P2_TREE_TESTS += ['test_x1_rescue']
P2_TREE_TESTS += ['test_s2_pool']
P2_TREE_TESTS += ['test_s2_guard']
P2_TREE_TESTS += ['test_s2_records']
P2_TREE_TESTS += ['test_s2_readonly_check']
TREE_OF = dict([(x, 'isolated') for x in MAIN_TREE_TESTS] + [(x, 'isolated_cfg') for x in CFG_TREE_TESTS]
               + [(x, 'isolated_p2') for x in P2_TREE_TESTS])
ALL_TESTS = MAIN_TREE_TESTS + CFG_TREE_TESTS + P2_TREE_TESTS
ENTRY_FILES = ['bit/bit_short_term_main.py', 'bit/bit_long_term_main.py']
BIT_CONFIG = 'bit/config/bit_config.py'
MULTI_CONFIG = 'bit/config/bit_multi_config.py'
REAL_CONFIG_FILES = [BIT_CONFIG, 'bit/config/bit_short_term_config.py', 'bit/config/bit_long_term_config.py']
TREE_CONFIG_FILES = {'isolated_cfg': REAL_CONFIG_FILES, 'isolated_p2': REAL_CONFIG_FILES + [MULTI_CONFIG]}
TEMPLATE_MARKER = re.compile(r'^BIT_CONFIG_IS_TEMPLATE\s*=\s*True\b', re.M)
TEMPLATE_INDEPENDENT = {'test_s2_readonly_check'}   # does not depend on the strategy config: runs with the template too
P2_ENGINE_FILES = ['bit/bit_multi_main.py', 'bit/config/bit_multi_config.py', 'bit/bit_multi_rescue.py']
P2_ENGINE_DIR = 'bit/multi'
# The model state the P2 sandbox starts from: model 2 (no automatic opening). The dry engine applies the
# model of the settings file in memory only (D4), so this file must still read model 2 after a test.
P2_MODEL_STATE = {'running_model': 'NEW', 'claim_orphan_positions': True, 'auto_open': False,
                  'auto_close': True, 'claim_mode': 'ENABLED'}
REAL_STATE_DIRS = ['bit/data', 'data']
# Same expression as:  grep -cE "(API_KEY|API_SECRET|api_key|api_secret)[^=]*=[[:space:]]*['\"][A-Za-z0-9]{16,}"
CREDENTIAL_LITERAL = re.compile(r"""(API_KEY|API_SECRET|api_key|api_secret)[^=]*=\s*['"][A-Za-z0-9]{16,}""")
# Stricter extra: any quoted token of 32+ key-like characters.
LONG_TOKEN = re.compile(r"""['"][A-Za-z0-9+/_-]{32,}['"]""")

parser = argparse.ArgumentParser()
parser.add_argument('--out', required=True)
parser.add_argument('--python', default=str(ROOT / 'venv/bin/python'))
parser.add_argument('--only', action='append', default=[],
                    help='run only this test label (repeatable); default: all')
a = parser.parse_args()
E = Path(a.out).resolve()
if E.exists():
    parser.error('Use a new evidence directory (existing evidence is never overwritten)')
if E == ROOT or ROOT in E.parents:
    parser.error('Evidence must be outside repository')
unknown = [x for x in a.only if x not in ALL_TESTS]
if unknown:
    parser.error('unknown test label(s): %s' % ', '.join(unknown))
E.mkdir(parents=True)
PY = Path(a.python).absolute()


def env_for(tree):
    """Child environment built from scratch: nothing of the caller's environment is inherited."""
    return {'PATH': str(PY.parent) + ':/usr/bin:/bin', 'HOME': str(E),
            'PYTHONPATH': str(E / 'guard') + ':' + str(E / tree),
            'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUNBUFFERED': '1',
            'BIT_EVIDENCE_ROOT': str(E), 'BIT_PRODUCTION_ROOT': str(ROOT),
            'BIT_VENV_ROOT': str(PY.parent.parent), 'TMPDIR': str(E / 'tmp'),
            # The trailing-stop code compares kline times in Asia/Singapore with local-time entry stamps
            # (existing behaviour, not part of P1). Pinning the zone makes the scenarios identical on any host.
            'TZ': 'Asia/Singapore',
            'PIP_NO_INDEX': '1', 'LC_ALL': 'C.UTF-8'}


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def snapshot_real_state():
    """Stat only (never opens a file): relative path -> [size, mtime_ns]."""
    snap = {}
    for rel in REAL_STATE_DIRS:
        for dirpath, _dirs, files in os.walk(ROOT / rel):
            for name in files:
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                snap[os.path.relpath(path, ROOT)] = [st.st_size, st.st_mtime_ns]
    return snap


# ---------------------------------------------------------------- staging (file copies only)
# Source-only staging runs before runtime denial; prepare has an explicit allowlist.
subprocess.run(['/usr/bin/python3', str(HERE / 'no_network.py'), '/usr/bin/python3', str(HERE / 'prepare.py')],
               env={k: v for k, v in env_for('isolated').items() if k != 'PYTHONPATH'}, check=True)
manifest = {}
(E / 'multi').mkdir()
for f in sorted(MULTI.glob('*.py')):
    shutil.copy2(f, E / 'multi' / f.name)
    manifest['tests/offline/multi/' + f.name] = sha256(f)
for rel in ENTRY_FILES:
    shutil.copy2(ROOT / rel, E / 'isolated' / rel)
    manifest[rel] = sha256(ROOT / rel)
(E / 'tmp').mkdir()
(E / 'results').mkdir()

credential_counts = {}
for rel in REAL_CONFIG_FILES + [MULTI_CONFIG]:
    if not (ROOT / rel).is_file():   # e.g. a fresh clone where bit_config.py was not yet made from the .example.py
        credential_counts[rel] = {'missing': True}
        continue
    lines = (ROOT / rel).read_text(encoding='utf-8').splitlines()
    credential_counts[rel] = {
        'credential_literal_lines': sum(1 for line in lines if CREDENTIAL_LITERAL.search(line)),
        'long_quoted_token_lines': sum(1 for line in lines if LONG_TOKEN.search(line))}


def staging_problem(tree):
    """Why the real config files of this tree cannot be staged; None when they can."""
    needed = TREE_CONFIG_FILES[tree]
    missing = [rel for rel in needed if credential_counts[rel].get('missing')]
    if missing:
        hint = ' (make it from bit/config/bit_config.example.py first)' if BIT_CONFIG in missing else ''
        return 'real config files were not staged: missing %s%s' % (', '.join(missing), hint)
    flagged = [rel for rel in needed if credential_counts[rel]['credential_literal_lines']
               or credential_counts[rel]['long_quoted_token_lines']]
    if flagged:
        return ('real config files were not staged: a literal credential pattern was found in %s '
                '(see credential_check)' % ', '.join(flagged))
    return None


# bit_config.py made from the public template: no DMR 6/12 periods and no correction sequence table, so the signals,
# thresholds and sequence ids the config and P2 tests expect do not apply. Those labels are skipped, not failed.
template_config = (not credential_counts[BIT_CONFIG].get('missing')
                   and bool(TEMPLATE_MARKER.search((ROOT / BIT_CONFIG).read_text(encoding='utf-8'))))
cfg_tree_ok = staging_problem('isolated_cfg') is None
p2_tree_ok = staging_problem('isolated_p2') is None
print(json.dumps({'credential_check': credential_counts, 'template_config': template_config,
                  'real_config_staged': cfg_tree_ok, 'p2_tree_staged': p2_tree_ok}), flush=True)
if cfg_tree_ok:
    cfg_dir = E / 'isolated_cfg' / 'bit' / 'config'
    cfg_dir.mkdir(parents=True)
    (E / 'isolated_cfg' / 'bit' / '__init__.py').write_text('')
    (cfg_dir / '__init__.py').write_text('')  # empty on purpose: the real one loads .env
    for rel in REAL_CONFIG_FILES:
        shutil.copy2(ROOT / rel, E / 'isolated_cfg' / rel)
        manifest[rel] = sha256(ROOT / rel)
if p2_tree_ok:
    # P2 tree = the prepare.py snapshot + the engine + the real config modules (never the real __init__.py / .env)
    P2 = E / 'isolated_p2'
    shutil.copytree(E / 'isolated', P2, ignore=shutil.ignore_patterns('B_TEST', '__pycache__', 'switch_model.py'))
    for path in sorted((ROOT / P2_ENGINE_DIR).rglob('*.py')):
        if path.is_symlink():
            continue
        rel = str(path.relative_to(ROOT))
        (P2 / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, P2 / rel)
        manifest[rel] = sha256(path)
    for rel in P2_ENGINE_FILES + REAL_CONFIG_FILES:
        shutil.copy2(ROOT / rel, P2 / rel)      # the real config files replace prepare.py's synthetic ones
        manifest[rel] = sha256(ROOT / rel)
    (P2 / 'bit' / 'config' / '__init__.py').write_text('')  # empty on purpose: the real one loads .env
    model_state = P2 / 'bit' / 'data' / 'config' / 'model_state.json'
    model_state.parent.mkdir(parents=True, exist_ok=True)
    model_state.write_text(json.dumps(P2_MODEL_STATE, indent=2, ensure_ascii=False))
(E / 'manifest_multi.json').write_text(json.dumps(manifest, indent=2))

# ---------------------------------------------------------------- execution
results = []


def run(label, args, tree='isolated', timeout=900):
    cmd = ['/usr/bin/python3', str(E / 'no_network.py'), str(PY)] + args
    with (E / (label + '.log')).open('w') as log:
        try:
            rc = subprocess.run(cmd, cwd=E / tree, env=env_for(tree), stdout=log, stderr=subprocess.STDOUT,
                                timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            rc = 124
    result = {'label': label, 'tree': tree, 'command': cmd, 'exit': rc}
    results.append(result)
    return result


probe = """import socket,os
s=socket.socket()
try: s.connect(('127.0.0.1',9))
except PermissionError: print('kernel connect EPERM')
else: raise SystemExit('network allowed')
try: open(os.environ['BIT_PRODUCTION_ROOT']+'/config/config.py')
except PermissionError: print('production config read denied')
else: raise SystemExit('config allowed')
try: open('/p1-probe-no-such-directory/never-created','w')   # cannot create anything even without the guard
except PermissionError: print('write outside sandbox denied')
else: raise SystemExit('write outside sandbox allowed')
import bit
root=os.path.realpath(os.environ['BIT_EVIDENCE_ROOT'])+os.sep
if not os.path.realpath(bit.__file__).startswith(root): raise SystemExit('bit is not the staged copy')
print('bit package is the staged copy')
leaked=[k for k in os.environ if 'KEY' in k.upper() or 'SECRET' in k.upper() or 'TOKEN' in k.upper()]
if leaked: raise SystemExit('credential-like variable names in environment: %d' % len(leaked))
print('no credential-like environment variable')
"""
r = run('guard-probe', ['-c', probe])
print(json.dumps(r), flush=True)
if r['exit']:
    raise SystemExit('Safety probe failed; refusing test execution')

before = snapshot_real_state()
skipped = []
selected = a.only or ALL_TESTS
for label in ALL_TESTS:   # strictly one after another, never in parallel
    if label not in selected:
        continue
    tree = TREE_OF[label]
    reason = staging_problem(tree) if tree in TREE_CONFIG_FILES else None
    if reason is None and template_config and tree in TREE_CONFIG_FILES and label not in TEMPLATE_INDEPENDENT:
        reason = ('bit/config/bit_config.py was made from bit_config.example.py (BIT_CONFIG_IS_TEMPLATE): this test '
                  'checks against the original strategy config (DMR 6/12 periods, correction sequence table), which '
                  'the template does not carry')
    if reason:
        skipped.append({'label': label, 'reason': reason})
        continue
    if tree == 'isolated_p2':
        # each P2 label starts from a clean engine state inside the staged tree (dry root, bridge dir, engine lock and
        # dry risk ledgers left by the previous label are moved aside, never deleted) so labels do not depend on order
        aside = E / 'tmp' / ('state-before-' + label)
        aside.mkdir(parents=True, exist_ok=True)
        leftovers = [E / 'isolated_p2' / 'bit' / 'data' / 'dry', E / 'isolated_p2' / 'data' / 'bit_multi']
        leftovers += sorted((E / 'isolated_p2' / 'data' / 'runtime_state').glob('*bit_multi*'))
        for n, item in enumerate(leftovers):
            if item.exists():
                shutil.move(str(item), str(aside / ('%02d-%s' % (n, item.name))))
    r = run(label, [str(E / 'multi' / (label + '.py'))], tree=tree)
    summary_file = E / 'results' / (label + '.json')
    if summary_file.exists():
        s = json.loads(summary_file.read_text())
        r.update(tests_run=s['tests_run'], tests_failed=s['tests_failed'], failed=s['failed'],
                 skipped_tests=len(s['skipped']))
    else:
        r.update(tests_run=0, tests_failed=0, failed=['no result file written (crash before/after the tests)'])
    print(json.dumps({k: v for k, v in r.items() if k != 'command'}), flush=True)
after = snapshot_real_state()
changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))

tests = [x for x in results if x['label'] != 'guard-probe']
total = sum(x.get('tests_run', 0) for x in tests)
failed_tests = sum(x.get('tests_failed', 0) for x in tests)
bad = [x['label'] for x in tests if x['exit'] or x.get('failed') or not x.get('tests_run')]
passed = not bad and not changed and total > 0
# complete: every one of the 16 labels ran (no --only, nothing skipped) and passed
report = {'passed': passed, 'complete': passed and not skipped and not a.only, 'tests_total': total,
          'tests_failed': failed_tests, 'failed_labels': bad, 'skipped': skipped, 'template_config': template_config,
          'credential_check': credential_counts, 'real_config_staged': cfg_tree_ok,
          'p2_tree_staged': p2_tree_ok,
          'real_state_files_checked': len(after), 'real_state_changed': changed, 'results': results}
(E / 'results.json').write_text(json.dumps(report, indent=2))
print(json.dumps({k: v for k, v in report.items() if k != 'results'}, indent=2))
sys.exit(0 if passed else 1)
