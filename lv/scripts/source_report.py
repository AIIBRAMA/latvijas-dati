"""Shared journal of what happened to each data source during one sync run.

Every sync script can call `record(...)`. The entries are written as JSON lines to the file named
in the SYNC_REPORT environment variable (sync_all.py sets it). Afterwards sync_all.py adds them to
the GitHub job summary and report_issues.py opens or closes GitHub issues for them.

Kinds of entries:
  needs attention (an issue is opened):  schema-changed, format-changed, not-found,
                                         publisher-changed, step-failed
  for information only (summary/notice): moved, auto-updated, unavailable
  everything fine (an open issue is closed):  ok
"""
import json
import os
import sys

ATTENTION = {'schema-changed', 'format-changed', 'not-found', 'publisher-changed', 'step-failed'}
INFO = {'moved', 'auto-updated', 'unavailable'}
KINDS = ATTENTION | INFO | {'ok'}

TITLES = {
    'schema-changed': 'jaunā versija neatbilst pārbaudītajai uzbūvei',
    'format-changed': 'mainījies faila formāts',
    'not-found': 'resurss data.gov.lv vairs nav atrodams',
    'publisher-changed': 'mainījies publicētājs vai licence',
    'step-failed': 'sinhronizācijas solis neizdevās',
    'moved': 'fails pārvietots, atrasts automātiski',
    'auto-updated': 'jauna datu versija pieņemta automātiski',
    'unavailable': 'avots īslaicīgi nebija sasniedzams',
    'ok': 'atjaunots',
}


def record(kind, key, title, detail='', **extra):
    """Remember one event; also print it as a GitHub Actions annotation."""
    if kind not in KINDS:
        raise ValueError(f'Unknown report kind: {kind}')
    entry = {'kind': kind, 'key': key, 'title': title, 'detail': detail,
             'script': os.path.basename(sys.argv[0] or ''), **extra}
    if kind in ATTENTION:
        print(f'::warning title={TITLES[kind]}::{title}: {detail}', flush=True)
    elif kind in INFO:
        print(f'::notice title={TITLES[kind]}::{title}: {detail}', flush=True)
    target = os.environ.get('SYNC_REPORT')
    if target:
        with open(target, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
    return entry


def read(path):
    """All entries of one run (a missing file means nothing was reported)."""
    try:
        with open(path, encoding='utf-8') as handle:
            return [json.loads(line) for line in handle if line.strip()]
    except FileNotFoundError:
        return []
