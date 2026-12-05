"""Private, verified Sheet output. Never publish candidate data in Actions artifacts."""
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
import uuid

from screenerV3.revenue_net_cash_cooldown import active_history_tabs, filter_appearances

TITLE = "10% Rev & High GMs"
PREFIX = "revenue-net-cash-v1:"
STAGING = "revenue-net-cash-staging-v1:"
SEALED = "revenue-net-cash-sealed-v1:"
# Different CLI processes must never share the literal owner name "local".
RUN_OWNER = os.getenv("GITHUB_RUN_ID") or "local-" + uuid.uuid4().hex


# Limit response size without issuing a separate Sheets request for each tab.
HISTORY_BATCH_SIZE = 4
TRANSIENT_HTTP = {429, 500, 502, 503, 504}


def http_status(error):
    status = getattr(getattr(error, "response", None), "status_code", None)
    return status if isinstance(status, int) and 400 <= status <= 599 else None


def read_retry(call, *args, **kwargs):
    # Read-only operations are safe to retry. A final 64-second wait can
    # cross the Sheets per-minute quota reset; never retry access denials.
    for delay in (2, 8, 32, 64, None):
        try:
            return call(*args, **kwargs)
        except Exception as error:
            if http_status(error) not in TRANSIENT_HTTP or delay is None:
                raise
            time.sleep(delay)


@dataclass
class HistoryTab:
    title: str
    id: int
    note: str
    rows: list

    def get_note(self, _cell):
        return self.note

    def get_all_values(self):
        return self.rows


class HistorySnapshot:
    """Local read view for the same receipt/seal verifier used on live sheets."""

    def __init__(self, sheet_id, tabs):
        self.id, self.tabs = sheet_id, tabs

    def worksheets(self):
        return list(self.tabs.values())

    def worksheet(self, title):
        # Unlike an unpublished date, a missing published companion is an error.
        if title not in self.tabs:
            raise ValueError("Published history companion is missing")
        return self.tabs[title]


def history_snapshot(sheet, tabs, batch_date):
    """Read each historical receipt, seal and matrix once; never modify history."""
    active = [tab for tab, _date in active_history_tabs(tabs, batch_date)]
    if not active:
        return HistorySnapshot(sheet.id, {})

    def titles(raw):
        return [raw, "Coverage " + raw, "Inputs " + raw]

    # Titles of eligible raw tabs and their derived companion names use a
    # restricted alphabet. Quote their spaces/hyphens for stable A1 ranges.
    all_tabs = {tab.title: tab for tab in tabs}
    note_titles = [name for tab in active for name in titles(tab.title)
                   if name in all_tabs]
    got = read_retry(sheet.fetch_sheet_metadata, params={
        "ranges": [f"'{name}'!A1" for name in note_titles],
        "fields": "sheets(properties(sheetId,title),data(rowData(values(note))))",
    })
    note_cells = {}
    for tab in got.get("sheets", []):
        props = tab["properties"]
        name = props["title"]
        if name not in all_tabs or props["sheetId"] != all_tabs[name].id:
            raise ValueError("Publication-history tab identity changed")
        grids = tab.get("data") or [{}]
        rows = grids[0].get("rowData") or [{}]
        cells = rows[0].get("values") or [{}]
        note_cells[name] = cells[0].get("note", "")
    if set(note_titles) != set(note_cells):
        raise ValueError("Publication-history notes response is incomplete")

    verified = [tab for tab in active if note_cells[tab.title].startswith(PREFIX)]
    result = {}
    for i in range(0, len(verified), HISTORY_BATCH_SIZE):
        names = [name for tab in verified[i:i + HISTORY_BATCH_SIZE]
                 for name in titles(tab.title)]
        if any(name not in note_cells for name in names):
            raise ValueError("Published history companion is missing")
        # A quoted sheet name alone reads its full populated matrix, as
        # get_all_values did. Extra data cannot escape verification.
        ranges = [f"'{name}'" for name in names]
        got = read_retry(sheet.values_batch_get, ranges, params={
            "valueRenderOption": "FORMATTED_VALUE", "majorDimension": "ROWS",
        }).get("valueRanges", [])
        if len(got) != len(names):
            raise ValueError("Publication-history data response is incomplete")
        for name, value_range in zip(names, got):
            # Sheets may return a missing interior cell as null rather than
            # the empty string used in the receipt's RAW matrix.
            matrix = [["" if x is None else x for x in row]
                      for row in value_range.get("values", [])]
            result[name] = HistoryTab(name, all_tabs[name].id, note_cells[name], matrix)
    return HistorySnapshot(sheet.id, result)


def stable_hash(rows):
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":"), sort_keys=isinstance(rows, dict), allow_nan=False).encode()).hexdigest()


def strings(rows):
    # Store exact decimal strings, avoiding float/locale conversions in audits.
    return [["" if cell is None else str(cell) for cell in row] for row in rows]


def pad(rows, width):
    return [row + [""] * (width - len(row)) for row in rows]


def owned(tab):
    note = read_retry(tab.get_note, "A1")
    if note == STAGING + RUN_OWNER:
        return True
    if note.startswith(SEALED):
        try:
            return json.loads(note[len(SEALED):]).get("owner") == RUN_OWNER
        except (ValueError, TypeError):
            return False
    return False


def seal(tab):
    rows = read_retry(tab.get_all_values)
    width = max(map(len, rows)) if rows else 0
    value = {"owner": RUN_OWNER, "content_hash": stable_hash(pad(rows, width))}
    note = SEALED + json.dumps(value, sort_keys=True)
    tab.update_note("A1", note)
    if read_retry(tab.get_note, "A1") != note:
        raise ValueError("Companion seal verification failed")


def verified_seal(tab, rows, width):
    note = read_retry(tab.get_note, "A1")
    if not note.startswith(SEALED):
        raise ValueError("Completed companion is not sealed")
    value = json.loads(note[len(SEALED):])
    if value.get("content_hash") != stable_hash(pad(rows, width)):
        raise ValueError("Companion seal content differs")


def write_matrix(sheet, title, rows, overwrite=False, tab_options=None):
    import gspread
    rows = strings(rows)
    width = max(map(len, rows))
    rows = pad(rows, width)
    try:
        tab = read_retry(sheet.worksheet, title)
    except gspread.WorksheetNotFound:
        tab = sheet.add_worksheet(title=title, rows=max(len(rows), 100), cols=max(width, 10), **(tab_options or {}))
        tab.update_note("A1", STAGING + RUN_OWNER)
    else:
        if not overwrite:
            if not owned(tab):
                raise ValueError("Existing dated output is not owned by this run")
            existing = pad(read_retry(tab.get_all_values), width)
            if existing == rows:
                return tab
            if read_retry(tab.get_note, "A1") != STAGING + RUN_OWNER:
                raise ValueError("Existing dated output differs; no automatic overwrite")
            # Only our own incomplete write may be retried. Confirmed outputs remain immutable.
        tab.resize(rows=max(len(rows), 100), cols=max(width, 10))
        tab.clear()
    for offset in range(0, len(rows), 500):
        tab.update(range_name=f"A{offset + 1}", values=rows[offset:offset + 500], value_input_option="RAW")
        if offset + 500 < len(rows):
            time.sleep(1.1)  # Google Sheets per-user write quota, including large audits.
    actual = pad(read_retry(tab.get_all_values), width)
    if actual != rows:
        raise ValueError("Private sheet read-back differs from intended output")
    tab.freeze(rows=1)
    return tab


def open_destination(path, spreadsheet_id):
    import gspread
    if not spreadsheet_id or not isinstance(spreadsheet_id, str):
        raise ValueError("Explicit new-screen spreadsheet ID is required")
    client = gspread.service_account(filename=path)
    sheet = read_retry(client.open_by_key, spreadsheet_id)
    if sheet.title != TITLE or sheet.id != spreadsheet_id:
        raise ValueError("Unexpected destination; no writes performed")
    return sheet


def resume_complete(sheet, batch_date, config, *, historical=False):
    """Verify a batch; historical mode keeps its criteria hash as provenance.

    Coverage stores sorted Criteria JSON, so the original config key order
    used by the legacy hash cannot be recovered. Historical data and criteria
    remain bound by the verified coverage hash; current-run resumes still
    require exact config hash equality.
    """
    import gspread
    title = f"{batch_date.day}-{batch_date.strftime('%b')}-{batch_date.year}"
    try:
        tab = read_retry(sheet.worksheet, title)
    except gspread.WorksheetNotFound:
        return None
    note = read_retry(tab.get_note, "A1")
    if not note.startswith(PREFIX):
        return None
    receipt = json.loads(note[len(PREFIX):])
    actual = read_retry(tab.get_all_values)
    width = len(actual[0]) if actual else 0
    if (receipt.get("status") not in ("complete", "complete_with_unresolved")
            or receipt.get("tab_id") != tab.id
            or receipt.get("spreadsheet_id") != sheet.id
            or receipt.get("tab_title") != title
            or receipt.get("row_count") != max(0, len(actual)-1)
            or receipt.get("batch_date") != batch_date.isoformat()
            or not re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("criteria_hash", "")))
            or receipt.get("criteria_hash") != stable_hash(config)
            or stable_hash(pad(actual, width)) != receipt.get("content_hash")):
        raise ValueError("Existing completed batch failed verification")
    coverage_tab = read_retry(sheet.worksheet, "Coverage " + title)
    coverage = read_retry(coverage_tab.get_all_values)
    if stable_hash(pad(coverage, 2)) != receipt.get("coverage_hash"):
        raise ValueError("Existing coverage verification failed")
    verified_seal(coverage_tab, coverage, 2)
    if not receipt.get("inputs_hash"):
        raise ValueError("Completed inputs seal required")
    if receipt.get("inputs_hash"):
        inputs_tab = read_retry(sheet.worksheet, "Inputs " + title)
        inputs = read_retry(inputs_tab.get_all_values)
        if stable_hash(pad(inputs, 4)) != receipt["inputs_hash"]:
            raise ValueError("Existing inputs verification failed")
        verified_seal(inputs_tab, inputs, 4)
    return receipt


def publish(sheet, batch_date, rows, audit, coverage, config, records=None):
    import gspread
    if not records:
        raise ValueError("Inputs are required even for zero-result runs")
    title = f"{batch_date.day}-{batch_date.strftime('%b')}-{batch_date.year}"
    tabs = read_retry(sheet.worksheets)
    if not tabs or tabs[0].title != "Revenue Net Cash Ranked":
        raise ValueError("Expected Ranked as the first tab; no raw output written")
    print("Verifying revenue/net-cash publication history", flush=True)
    history = history_snapshot(sheet, tabs, batch_date)
    tab_options = {"index": 1}
    config_hash = stable_hash(config)
    rows, coverage = filter_appearances(history, batch_date, rows, coverage,
                                        PREFIX, resume_complete)
    # A completed receipt is checked BEFORE mutating audit or companion tabs.
    # This also protects a second invocation that started before the first
    # invocation finished and therefore did not see its initial checkpoint.
    existing = resume_complete(sheet, batch_date, config)
    if existing:
        if existing.get("content_hash") != stable_hash(strings(rows)):
            raise ValueError("Conflicting completed batch; no writes performed")
        return existing
    dated_titles = [title, "Coverage " + title] + (["Inputs " + title] if records else [])
    for dated_title in dated_titles:
        try:
            candidate = read_retry(sheet.worksheet, dated_title)
        except gspread.WorksheetNotFound:
            continue
        if not owned(candidate):
            raise ValueError("Dated output belongs to another run; no writes performed")
    # Audit and coverage are explicit, not hidden behind an apparently complete result.
    print("Writing verified private revenue/net-cash output", flush=True)
    audit_tab = write_matrix(sheet, "Latest assessment audit", audit, overwrite=True)
    inputs_tab = None
    if records:
        inputs_tab = write_matrix(sheet, "Inputs " + title, records)
    coverage_rows = [["Field", "Value"]] + [[k, v] for k, v in coverage.items()]
    coverage_rows += [["Batch date", batch_date.isoformat()], ["Criteria", json.dumps(config, sort_keys=True)],
                      ["Latest audit", "Latest assessment audit"],
                      ["Limitations", "FMP coverage only. Unresolved data are not failed criteria; no guarantee every global issuer is covered."]]
    coverage_tab = write_matrix(sheet, "Coverage " + title, coverage_rows)
    tab = write_matrix(sheet, title, rows,
                       tab_options=tab_options)
    # Companion tables become immutable before the final completion marker.
    seal(coverage_tab)
    if inputs_tab is not None:
        seal(inputs_tab)
    receipt = {"batch_date": batch_date.isoformat(), "status": coverage["status"],
               "tab_id": tab.id, "spreadsheet_id": sheet.id, "tab_title": title, "criteria_hash": config_hash,
               "row_count": len(rows)-1, "origin_run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
               "workflow": os.getenv("GITHUB_WORKFLOW_REF"),
               "content_hash": stable_hash(strings(rows)),
               "coverage_hash": stable_hash(strings(coverage_rows)),
               "inputs_hash": stable_hash(strings(records)) if records else None,
               "verified_at": datetime.now(timezone.utc).isoformat(),
               "origin_run_id": os.getenv("GITHUB_RUN_ID"), "commit": os.getenv("GITHUB_SHA")}
    tab.update_note("A1", PREFIX + json.dumps(receipt, sort_keys=True))
    if read_retry(tab.get_note, "A1") != PREFIX + json.dumps(receipt, sort_keys=True):
        raise ValueError("Checkpoint verification failed")
    return receipt

