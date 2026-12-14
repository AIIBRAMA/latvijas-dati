"""Open, update or close GitHub issues from the sync run report (lv/.sync-report.json).

* A source that needs a person (changed columns, gone from the catalogue, new format ...) gets one
  open issue with the label `datu-avots`. The issue is found again by a hidden marker with the
  source id, so a daily run never opens duplicates; it only edits the text when the situation
  changes.
* When that source is refreshed successfully again, the issue gets a comment and is closed.
* Short outages (timeouts) open nothing: the next run usually succeeds on its own.

Needs GITHUB_TOKEN and GITHUB_REPOSITORY (both present in GitHub Actions; the workflow job needs
`permissions: issues: write`). Without a token, or with --dry-run, it only prints what it would do.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

import source_report

LABEL = 'datu-avots'
API = 'https://api.github.com'
MARKER = re.compile(r'<!-- datu-avots:(\S+) -->')
STATE = re.compile(r'<!-- datu-avots-stavoklis:([0-9a-f]{16}) -->')

ADVICE = {
    'schema-changed': (
        'Datu publicētājs ievietojis jaunu faila versiju, kuras uzbūve atšķiras no pārbaudītās '
        '(citas kolonnas, lapas nosaukums, vērtību tipi vai strauji mainījies rindu skaits). '
        'Vietnē pagaidām paliek pēdējā pārbaudītā kopija (ja tāda ir).\n\n'
        'Ko darīt: atver jauno failu, pārliecinies, ka izmaiņas ir pareizas, un atjauno šī avota '
        'aprakstu (`headers`, `row_count`, `sha256`, `table_sha256`) failā `lv/scripts/{script}`.'),
    'format-changed': (
        'data.gov.lv katalogā šim resursam tagad norādīts cits faila formāts. '
        'Ko darīt: pārbaudi resursu data.gov.lv un, ja formāts tiešām mainīts, pielāgo avota '
        'aprakstu failā `lv/scripts/{script}`.'),
    'not-found': (
        'Resurss data.gov.lv katalogā vairs nav atrodams ne pēc identifikatora, ne pēc faila nosaukuma. '
        'Ko darīt: atrodi datu kopu data.gov.lv un ieraksti jauno datu kopas/resursa identifikatoru '
        'failā `lv/scripts/{script}`, vai izņem avotu, ja publicētājs to vairs nepublicē.'),
    'publisher-changed': (
        'Mainījies datu kopas publicētājs, licence vai redzamība. Kamēr tas nav pārbaudīts, dati netiek '
        'pārpublicēti. Ko darīt: pārbaudi datu kopu data.gov.lv un atjauno `organization` failā '
        '`lv/scripts/{script}`, ja izmaiņas ir pareizas.'),
    'step-failed': (
        'Viss sinhronizācijas solis beidzās ar kļūdu (pārējie soļi turpināja darbu). '
        'Ko darīt: atver darbplūsmas žurnālu un sameklē kļūdas paziņojumu (Traceback).'),
}


def plan(entries):
    """Group the report by source: {key: entries} needing attention, and keys that are fine now."""
    by_key = {}
    for entry in entries:
        by_key.setdefault(entry['key'], []).append(entry)
    attention, healthy = {}, set()
    for key, items in by_key.items():
        kinds = {e['kind'] for e in items}
        if kinds & source_report.ATTENTION:
            attention[key] = items
        elif 'ok' in kinds:
            healthy.add(key)
    return attention, healthy


def state_hash(items):
    facts = sorted((e['kind'], e['detail']) for e in items if e['kind'] in source_report.ATTENTION)
    return hashlib.sha256(json.dumps(facts, ensure_ascii=False).encode()).hexdigest()[:16]


def issue_text(key, items, run_url):
    main = next(e for e in items if e['kind'] in source_report.ATTENTION)
    title = f'Datu avots: {main["title"]} — {source_report.TITLES[main["kind"]]}'
    if len(title) > 200:
        title = title[:197] + '...'
    lines = [f'**Avots:** {main["title"]}', '']
    url = next((e.get('url') for e in items if e.get('url')), None)
    if url:
        lines += [f'**Fails:** {url}', '']
    lines += ['**Kas notika:**', '']
    for e in items:
        if e['kind'] != 'ok':
            lines.append(f'- {source_report.TITLES[e["kind"]]}: {e["detail"]}')
    script = main.get('script') or 'sync_*.py'
    lines += ['', ADVICE[main['kind']].format(script=script), '',
              'Šo issue atvēra automātiskā datu atjaunošana. Tas tiks aizvērts pats, '
              'tiklīdz avots atkal tiks atjaunots bez kļūdām.']
    if run_url:
        lines += ['', f'Palaidiens: {run_url}']
    lines += ['', f'<!-- datu-avots:{key} -->', f'<!-- datu-avots-stavoklis:{state_hash(items)} -->']
    return title, '\n'.join(lines)


class GitHub:
    def __init__(self, repo, token):
        self.repo, self.token = repo, token

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(f'{API}/repos/{self.repo}/{path}', data=data, method=method, headers={
            'Authorization': f'Bearer {self.token}', 'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'latvijas-dati-sync'})
        with urllib.request.urlopen(req, timeout=30) as response:
            text = response.read()
        return json.loads(text) if text else None

    def open_issues(self):
        found, page = {}, 1
        while True:
            batch = self.call('GET', f'issues?state=open&labels={LABEL}&per_page=100&page={page}')
            for issue in batch:
                match = MARKER.search(issue.get('body') or '')
                if match and 'pull_request' not in issue:
                    found[match.group(1)] = issue
            if len(batch) < 100:
                return found
            page += 1


def sync_issues(entries, github, run_url='', dry_run=False):
    """Apply the plan; returns a list of short descriptions of what was (or would be) done."""
    attention, healthy = plan(entries)
    existing = github.open_issues() if github else {}
    done = []
    for key, items in sorted(attention.items()):
        title, body = issue_text(key, items, run_url)
        issue = existing.get(key)
        if issue is None:
            done.append(f'atvērt: {title}')
            if not dry_run:
                github.call('POST', 'issues', {'title': title, 'body': body, 'labels': [LABEL]})
            continue
        old = STATE.search(issue.get('body') or '')
        if old and old.group(1) == state_hash(items):
            done.append(f'bez izmaiņām: #{issue["number"]} {title}')
            continue
        done.append(f'atjaunot: #{issue["number"]} {title}')
        if not dry_run:
            github.call('PATCH', f'issues/{issue["number"]}', {'title': title, 'body': body})
            github.call('POST', f'issues/{issue["number"]}/comments',
                        {'body': 'Situācija mainījusies, apraksts atjaunots.' + (f' Palaidiens: {run_url}' if run_url else '')})
    for key in sorted(healthy & set(existing)):
        issue = existing[key]
        done.append(f'aizvērt: #{issue["number"]} {issue.get("title")}')
        if not dry_run:
            github.call('POST', f'issues/{issue["number"]}/comments',
                        {'body': '✅ Avots atkal tiek atjaunots bez kļūdām, tāpēc aizveru šo issue automātiski.'
                                 + (f' Palaidiens: {run_url}' if run_url else '')})
            github.call('PATCH', f'issues/{issue["number"]}', {'state': 'closed', 'state_reason': 'completed'})
    return done


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('report', type=Path, nargs='?', default=Path(__file__).resolve().parents[1] / '.sync-report.json')
    parser.add_argument('--dry-run', action='store_true', help='only print what would be done')
    args = parser.parse_args()
    try:
        entries = json.loads(args.report.read_text(encoding='utf-8'))['entries']
    except FileNotFoundError:
        print(f'::warning::Sync report {args.report} not found; no issues updated.')
        return 0
    token, repo = os.environ.get('GITHUB_TOKEN'), os.environ.get('GITHUB_REPOSITORY')
    server, run_id = os.environ.get('GITHUB_SERVER_URL', 'https://github.com'), os.environ.get('GITHUB_RUN_ID')
    run_url = f'{server}/{repo}/actions/runs/{run_id}' if repo and run_id else ''
    dry_run = args.dry_run or not (token and repo)
    github = GitHub(repo, token) if token and repo else None
    try:
        actions = sync_issues(entries, github, run_url, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 - GitHub API trouble must never stop the publication.
        print(f'::warning::Could not update GitHub issues: {exc}')
        return 0
    for line in actions or ['nav ko darīt']:
        print(('[sausais palaidiens] ' if dry_run else '') + line, flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
