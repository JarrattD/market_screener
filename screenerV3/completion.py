"""Fail-closed, read-back verified handoff. No research or credential creation."""
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from screenerV3.tab_order import output_tab_options
from screenerV3.batch_date import run_batch_date
from screenerV3.scan_coverage import valid_empty_evidence

HEADERS = {
    'alpha': ['Ticker', 'Company Name', 'FV Upside', '5Y Price Metric', ' ', 'NCAV Ratio', 'EV/aFCF', 'Payback Rating', 'Average Yield', 'HQ Country'],
    'beta': ['Ticker', 'Company Name', 'NCAV Ratio', 'EV/aFCF', 'P/TBV Ratio', 'HQ Location', ' ', 'FV Upside', '5Y Price Metric'],
}

def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()).hexdigest()

def matrix(kind, results):
    rows = [HEADERS[kind]]
    for ticker, v in results.items():
        if kind == 'alpha':
            row = [ticker, str(v['Name']), f"{v['FV Upside Metric']}%", f"{v['5Y Price Metric']}%", ' ', v['NCAV Ratio'], v['EV/aFCF'], v['Payback Rating'], v['5Y average'], str(v['HQ Location'])]
        else:
            row = [ticker, str(v['Name']), v['NCAV Ratio'], v['EV/aFCF'], v['P/TBV Ratio'], str(v['HQ Location']), ' ', f"{v['FV Upside Metric']}%", f"{v['5Y Price Metric']}%"]
        rows.append(row)
    # Fail before writing on NaN/Infinity or unserializable values.
    digest(rows)
    return rows

def canonical(rows, width):
    # gspread omits trailing empty cells; numeric JSON int/float differ only in representation.
    return [[str(float(v)) if isinstance(v, (float, int)) and not isinstance(v, bool) else str(v) for v in list(row) + [''] * (width-len(row))] for row in rows]

RECEIPT_PREFIX = 'screener-completion-v1:'

def tab_title(batch_date):
    return f"{batch_date.day}-{batch_date.strftime('%b')}-{batch_date.year}"

def resume_verified(sheet, kind, batch_date):
    """Read private checkpoint before constructing screener (which filters seen tickers)."""
    matches = [w for w in sheet.file.worksheets() if w.title == tab_title(batch_date)]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError('Ambiguous destination tab')
    worksheet = matches[0]
    note = worksheet.get_note('A1')
    if not note.startswith(RECEIPT_PREFIX):
        raise ValueError(f'{kind}: existing tab has no verified checkpoint; explicit reconciliation required')
    receipt = json.loads(note[len(RECEIPT_PREFIX):])
    if (receipt.get('kind') != kind or receipt.get('batch_id') != batch_date.isoformat()
            or receipt.get('spreadsheet_id') != sheet.file.id or receipt.get('tab_id') != worksheet.id
            or receipt.get('tab_title') != tab_title(batch_date)):
        raise ValueError('Private checkpoint identity mismatch')
    run_id = os.getenv('GITHUB_RUN_ID')
    if run_id and receipt.get('origin_run_id') != run_id:
        raise ValueError('Private checkpoint belongs to another workflow run')
    actual = worksheet.get_all_values(value_render_option='UNFORMATTED_VALUE')
    # Explicit render option required for numeric hash stability.
    width = len(HEADERS[kind])
    if (not actual or actual[0] != HEADERS[kind] or (len(actual) == 1 and (receipt.get('verified_empty') is not True
                or not valid_empty_evidence(receipt.get('empty_evidence'))))
            or len(actual)-1 != receipt.get('row_count')
            or digest(canonical(actual, width)) != receipt.get('content_sha256')):
        raise ValueError('Private checkpoint read-back mismatch')
    return receipt

def _receipt(sheet, kind, batch_date, sheet_id, expected, empty_evidence):
    width = len(expected[0])
    row_count = len(expected) - 1
    receipt = {'kind': kind, 'batch_id': batch_date.isoformat(), 'spreadsheet_id': sheet.file.id,
               'tab_id': sheet_id, 'tab_title': tab_title(batch_date), 'row_count': row_count,
               'content_sha256': digest(canonical(expected, width)),
               'verified_at': datetime.now(timezone.utc).isoformat(),
               'origin_run_id': os.getenv('GITHUB_RUN_ID'), 'origin_run_attempt': os.getenv('GITHUB_RUN_ATTEMPT')}
    if empty_evidence and not row_count:
        receipt['verified_empty'] = True
        receipt['empty_evidence'] = empty_evidence
    return receipt


def _atomic_output(sheet, kind, batch_date, expected, empty_evidence):
    """Create the tab, cells and note in one Sheets batch (all or nothing)."""
    import secrets
    file = sheet.file
    used = {w.id for w in file.worksheets()}
    sheet_id = secrets.randbelow(2**30 - 1) + 1
    while sheet_id in used:
        sheet_id = secrets.randbelow(2**30 - 1) + 1
    receipt = _receipt(sheet, kind, batch_date, sheet_id, expected, empty_evidence)
    note = RECEIPT_PREFIX + json.dumps(receipt, separators=(',', ':'))
    def cell(value):
        if isinstance(value, bool):
            return {'userEnteredValue': {'boolValue': value}}
        if isinstance(value, (int, float)):
            return {'userEnteredValue': {'numberValue': value}}
        return {'userEnteredValue': {'stringValue': value}}
    rows = [{'values': [cell(value) for value in row]} for row in expected]
    rows[0]['values'][0]['note'] = note
    request = {'requests': [
        {'addSheet': {'properties': {
            'sheetId': sheet_id, 'title': receipt['tab_title'],
            'gridProperties': {'rowCount': max(100, len(expected)), 'columnCount': len(expected[0])},
            **output_tab_options(file, kind),
        }}},
        {'updateCells': {'start': {'sheetId': sheet_id, 'rowIndex': 0, 'columnIndex': 0},
                         'rows': rows, 'fields': 'userEnteredValue,note'}},
    ]}
    try:
        file.batch_update(request)
    except Exception:
        # A response can be lost after Sheets commits the atomic write.
        # Reconcile only our exact receipt; never overwrite or repeat an uncertain write.
        existing = resume_verified(sheet, kind, batch_date)
        if existing and existing.get('tab_id') == sheet_id and existing.get('content_sha256') == receipt['content_sha256']:
            return existing
        raise
    checked = resume_verified(sheet, kind, batch_date)
    if checked != receipt:
        raise ValueError(f'{kind}: private receipt differs from intended output')
    return checked


def write_verified(sheet, kind, results, batch_date, *, empty_evidence=None):
    if not results and not valid_empty_evidence(empty_evidence):
        raise ValueError('Empty screener result requires investigation; no ready manifest emitted')
    expected = matrix(kind, results)
    existing = resume_verified(sheet, kind, batch_date)
    width = len(expected[0])
    if existing is not None:
        if existing['content_sha256'] != digest(canonical(expected, width)):
            raise ValueError('Existing verified output differs; refusing overwrite')
        return existing
    return _atomic_output(sheet, kind, batch_date, expected, empty_evidence)

def publish_manifest(receipts, batch_date, path='research_completion.json'):
    if len(receipts) != 2 or {x['kind'] for x in receipts} != {'alpha', 'beta'}:
        raise ValueError('Both outputs required')
    if len({x['spreadsheet_id'] for x in receipts}) != 2 or any(x['tab_title'] != tab_title(batch_date) or x.get('batch_id') != batch_date.isoformat() for x in receipts):
        raise ValueError('Outputs must be distinct spreadsheets for same logical date')
    run_id = os.getenv('GITHUB_RUN_ID')
    if run_id and any(x.get('origin_run_id') != run_id for x in receipts):
        raise ValueError('Both private outputs must originate in the current workflow run')
    payload = {'schema_version': 2, 'status': 'both_writes_verified', 'batch_id': batch_date.isoformat(),
               'repository': os.getenv('GITHUB_REPOSITORY'), 'commit': os.getenv('GITHUB_SHA'),
               'run_id': os.getenv('GITHUB_RUN_ID'), 'run_attempt': os.getenv('GITHUB_RUN_ATTEMPT'),
               'outputs': ['alpha', 'beta']}
    # No spreadsheet/tab IDs, counts, content hashes or private receipts in public artifacts.
    target = Path(path)
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(payload, indent=2) + '\n')
    temporary.replace(target)
    return payload

class RunMetadataError(RuntimeError):
    def __init__(self, status=None):
        self.status = status
        super().__init__('Workflow metadata lookup failed')


@contextmanager
def screen_preflight(stage):
    try:
        yield
    except Exception as exc:
        # Do not print URLs, bodies, authentication errors or workbook IDs.
        status = getattr(exc, 'status', None)
        if type(status) is not int:
            status = getattr(exc, 'code', None)
        if type(status) is not int:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
        status_info = f' (HTTP {status})' if type(status) is int and 100 <= status <= 599 else ''
        kind = f'{type(exc).__module__}.{type(exc).__name__}'
        print(f'Pre-scan {stage} failed: {kind}{status_info}', file=sys.stderr, flush=True)
        raise


def _read_run_metadata(repository, run_id, *, retry):
    url = f'https://api.github.com/repos/{repository}/actions/runs/{run_id}'
    request = Request(url, headers={
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
    })
    token = os.getenv('SCREENER_RUN_METADATA_TOKEN')
    if token:
        # Do not forward the workflow token if the server redirects this request.
        request.add_unredirected_header('Authorization', f'Bearer {token}')
    delays = (2, 4) if retry else ()
    for attempt in range(len(delays) + 1):
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as exc:
            if not retry:
                raise
            status = exc.code
            headers = exc.headers or {}
            retryable = status in (429, 500, 502, 503, 504) or (
                status == 403 and (
                    headers.get('Retry-After') is not None
                    or headers.get('X-RateLimit-Remaining') == '0'))
            exc.close()
            if not retryable or attempt == len(delays):
                raise RunMetadataError(status) from None
            delay = delays[attempt]
            try:
                delay = max(delay, min(60, int(headers.get('Retry-After', 0))))
            except (TypeError, ValueError):
                pass
        except (URLError, TimeoutError):
            if not retry:
                raise
            if attempt == len(delays):
                raise RunMetadataError() from None
            delay = delays[attempt]
        time.sleep(delay)


def london_batch_date(*, retry_metadata=False):
    run_id = os.getenv('GITHUB_RUN_ID')
    repository = os.getenv('GITHUB_REPOSITORY')
    if run_id or repository:
        if not run_id or not run_id.isdigit() or not repository or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
            raise ValueError('Invalid workflow run identity')
        # Read the original run creation date, not the current time or attempt start.
        # A failed or mismatched lookup must never select a different output tab.
        run = _read_run_metadata(repository, run_id, retry=retry_metadata)
        if str(run.get('id')) != run_id:
            raise ValueError('Workflow run identity mismatch')
        return run_batch_date(run)
    return datetime.now(ZoneInfo('Europe/London')).date()
