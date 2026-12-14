"""Run every data refresh step in order; one failing source never stops the others.

Each step is a separate script that writes catalog.json atomically only after its own data is
ready. If a step fails, the steps before it keep their result, the failed step changes nothing
and the next step still runs. A short report is written to the GitHub Actions job summary.

Every source reports what happened to it (moved, new version accepted, changed columns ...) into
a run report (see source_report.py). The report is added to the job summary and saved as JSON
(--report, default lv/.sync-report.json) for report_issues.py, which opens GitHub issues.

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

import source_report

SCRIPTS = Path(__file__).resolve().parent
CATALOG = SCRIPTS.parent / 'public/data/catalog.json'
REPORT = SCRIPTS.parent / '.sync-report.json'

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


def cell(text):
    return str(text).replace('|', '\\|').replace('\n', ' ')


def source_lines(entries):
    """Job summary section: one row for every source that needs attention or changed."""
    shown = [e for e in entries if e['kind'] != 'ok']
    if not shown:
        return ['', 'Visi pārbaudītie datu avoti atbilst gaidītajam.']
    lines = ['', '## Datu avotu izmaiņas', '', '| Avots | Kas notika | Sīkāk |', '|---|---|---|']
    for e in sorted(shown, key=lambda e: (e['kind'] not in source_report.ATTENTION, e['title'])):
        mark = '⚠️ ' if e['kind'] in source_report.ATTENTION else 'ℹ️ '
        lines.append(f'| {cell(e["title"])} | {mark}{source_report.TITLES[e["kind"]]} | {cell(e["detail"])} |')
    if any(e['kind'] in source_report.ATTENTION for e in shown):
        lines += ['', 'Par ⚠️ rindām tiek atvērts GitHub issue; pārējie avoti publicēti kā parasti.']
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strict', action='store_true', help='exit with an error if any step fails')
    parser.add_argument('--report', type=Path, default=REPORT, help='where to save the run report (JSON)')
    args = parser.parse_args()
    journal = Path(os.environ.get('SYNC_REPORT') or args.report.with_suffix('.jsonl'))
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text('', encoding='utf-8')
    env = {**os.environ, 'SYNC_REPORT': str(journal)}
    results = []
    for script, extra, title in STEPS:
        print(f'::group::{title} ({script})', flush=True)
        started = time.monotonic()
        code = subprocess.call([sys.executable, str(SCRIPTS / script), *extra], cwd=SCRIPTS.parents[1], env=env)
        seconds = time.monotonic() - started
        print('::endgroup::', flush=True)
        if code:
            print(f'::warning title=Sinhronizācija::{title} neizdevās (kods {code}); '
                  'pārējie soļi turpinās, šī daļa paliek bez izmaiņām.', flush=True)
        results.append((title, script, code, seconds))
    entries = source_report.read(journal)
    for title, script, code, _ in results:
        # A crashed step is itself a problem to look at; a step that runs again closes it.
        entries.append({'kind': 'step-failed' if code else 'ok', 'key': f'step:{script}', 'title': title,
                        'detail': f'{script} beidzās ar kodu {code}; skatīt darbplūsmas žurnālu' if code else ''})
    args.report.write_text(json.dumps({'entries': entries}, ensure_ascii=False, indent=1), encoding='utf-8')
    failed = [r for r in results if r[2]]
    lines = ['## Datu atjaunošana', '', '| Solis | Rezultāts | Laiks |', '|---|---|---|']
    lines += [f'| {title} | {"❌ kļūda" if code else "✅ izdevās"} | {seconds:.0f} s |'
              for title, _, code, seconds in results]
    if failed:
        lines += ['', f'{len(failed)} no {len(results)} soļiem neizdevās. Vietne tiek publicēta ar pārējiem '
                  'datiem; neizdevušās daļas paliek pēdējā pārbaudītajā stāvoklī vai tiek izlaistas.']
    lines += source_lines(entries)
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
