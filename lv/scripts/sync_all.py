"""Run every data refresh step in order; one failing source never stops the others.

Each step is a separate script that writes catalog.json atomically only after its own data is
ready. If a step fails, the steps before it keep their result, the failed step changes nothing
and the next step still runs. A short report is written to the GitHub Actions job summary.

Exit code is 0 unless the catalogue itself is unusable afterwards (then there is nothing safe to
publish). Use --strict to fail on any step, e.g. when checking a change locally.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
CATALOG = SCRIPTS.parent / 'public/data/catalog.json'

# (script, extra arguments, short Latvian description)
STEPS = (
    ('sync_catalog.py', (), 'data.gov.lv katalogs'),
    ('sync_xlsx.py', (), 'Valsts kases XLSX mēneša tabulas'),
    ('publish_budget_estimates.py', (), 'Valsts budžeta tāmes (JSON)'),
    ('sync_annual_xlsx.py', ('--allow-standby',), 'Valsts kases gada pārskati'),
    ('sync_csv_preview.py', ('--allow-standby',), 'IUB CSV kopsavilkumi'),
    ('sync_reviewed_xlsx.py', ('--allow-standby',), 'Valsts kases vēsturiskie pārskati'),
    ('sync_treasury_sheets.py', ('--allow-standby',), 'Valsts kases ieņēmumi pa gadiem'),
    ('sync_treasury_monthly.py', ('--allow-standby',), 'Valsts kases izpilde, atlīdzība, RAIM'),
    ('sync_other_csv.py', ('--allow-standby',), 'Citi CSV'),
    ('sync_first_preview.py', ('--allow-standby',), 'Publiskās tabulas (1. kopa)'),
    ('sync_second_preview.py', ('--allow-standby',), 'Publiskās tabulas (2. kopa)'),
    ('sync_iub_notices.py', ('--allow-standby',), 'IUB paziņojumi'),
)


def catalog_ok():
    try:
        data = json.loads(CATALOG.read_bytes())
        return isinstance(data.get('datasets'), list) and len(data['datasets']) > 0
    except (OSError, ValueError):
        return False


def summary(lines):
    target = os.environ.get('GITHUB_STEP_SUMMARY')
    if target:
        with open(target, 'a', encoding='utf-8') as handle:
            handle.write('\n'.join(lines) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strict', action='store_true', help='exit with an error if any step fails')
    args = parser.parse_args()
    results = []
    for script, extra, title in STEPS:
        print(f'::group::{title} ({script})', flush=True)
        started = time.monotonic()
        code = subprocess.call([sys.executable, str(SCRIPTS / script), *extra], cwd=SCRIPTS.parents[1])
        seconds = time.monotonic() - started
        print('::endgroup::', flush=True)
        if code:
            print(f'::warning title=Sinhronizācija::{title} neizdevās (kods {code}); '
                  'pārējie soļi turpinās, šī daļa paliek bez izmaiņām.', flush=True)
        results.append((title, script, code, seconds))
    failed = [r for r in results if r[2]]
    lines = ['## Datu atjaunošana', '', '| Solis | Rezultāts | Laiks |', '|---|---|---|']
    lines += [f'| {title} | {"❌ kļūda" if code else "✅ izdevās"} | {seconds:.0f} s |'
              for title, _, code, seconds in results]
    if failed:
        lines += ['', f'{len(failed)} no {len(results)} soļiem neizdevās. Vietne tiek publicēta ar pārējiem '
                  'datiem; neizdevušās daļas paliek pēdējā pārbaudītajā stāvoklī vai tiek izlaistas.']
    summary(lines)
    if not catalog_ok():
        print('::error::catalog.json nav lietojams; publicēšana apturēta.', flush=True)
        return 1
    if failed and args.strict:
        return 1
    print(f'Sync finished: {len(results) - len(failed)}/{len(results)} steps succeeded.', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
