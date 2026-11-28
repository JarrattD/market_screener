"""Bounded, verified Google Sheets I/O for Book Margin and Negative EV only."""

import math
import sys
import time

READ_ROWS = 750
REQUEST_INTERVAL = 1.1
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
RETRY_COUNT = 5


def service_account(filename):
    import gspread
    from gspread.exceptions import APIError
    from gspread.http_client import HTTPClient
    from requests.exceptions import ChunkedEncodingError, ConnectionError, ProxyError, SSLError, Timeout

    class ScreenHTTPClient(HTTPClient):
        last_request = None

        def request(self, method, endpoint, *args, **kwargs):
            verb = method.upper()
            # GET is read-only; PUT sets the exact same cell values. Never replay
            # an ambiguous POST batchUpdate (it may have created a worksheet).
            safe = verb in {"GET", "PUT"}
            for attempt in range(RETRY_COUNT + 1):
                if self.last_request is not None:
                    wait = self.last_request + REQUEST_INTERVAL - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)
                self.last_request = time.monotonic()
                try:
                    return super().request(method, endpoint, *args, **kwargs)
                except APIError as exc:
                    status = exc.response.status_code
                    if not safe or status not in RETRYABLE_STATUS or attempt == RETRY_COUNT:
                        # Do not print request/response bodies or the spreadsheet URL.
                        print(f"Google Sheets {verb} failed: HTTP {status} (attempt {attempt + 1})",
                              file=sys.stderr, flush=True)
                        raise
                    try:
                        retry_after = float(exc.response.headers.get("Retry-After", 0))
                    except (TypeError, ValueError):
                        retry_after = 0
                    if not math.isfinite(retry_after):
                        retry_after = 0
                    delay = min(60, max(2 ** (attempt + 1), retry_after))
                    print(f"Google Sheets {verb} HTTP {status}; retrying in {delay:g}s",
                          file=sys.stderr, flush=True)
                    time.sleep(delay)
                except (ConnectionError, Timeout, ChunkedEncodingError) as exc:
                    # The history reader uses GET. Do not replay writes after a
                    # connection drops: delivery to Sheets may be ambiguous.
                    kind = f"{type(exc).__module__}.{type(exc).__name__}"
                    if verb != "GET" or isinstance(exc, (SSLError, ProxyError)) or attempt == RETRY_COUNT:
                        print(f"Google Sheets {verb} transport failed: {kind} (attempt {attempt + 1})",
                              file=sys.stderr, flush=True)
                        raise
                    delay = min(60, 2 ** (attempt + 1))
                    print(f"Google Sheets {verb} {kind}; retrying in {delay:g}s",
                          file=sys.stderr, flush=True)
                    time.sleep(delay)

    return gspread.service_account(filename=filename, http_client=ScreenHTTPClient)


def read_values(tab, *, read_rows=READ_ROWS):
    """Read a whole grid in bounded parts with get_all_values semantics.

    Retain internal empty rows across chunk boundaries and all occupied columns.
    Trim only terminal empty rows. The caller still verifies the complete hash.
    """
    if getattr(tab, "row_count", 0) <= read_rows:
        return tab.get_all_values()
    from gspread.utils import rowcol_to_a1
    rows = []
    for first in range(1, tab.row_count + 1, read_rows):
        last = min(first + read_rows - 1, tab.row_count)
        area = f"A{first}:{rowcol_to_a1(last, tab.col_count)}"
        values = [list(row) for row in tab.get(area)]
        if len(values) > last - first + 1:
            raise ValueError("Google Sheets returned more rows than requested")
        rows.extend(values)
        rows.extend([[] for _ in range(last - first + 1 - len(values))])
    while rows and not any(cell != "" for cell in rows[-1]):
        rows.pop()
    width = max(map(len, rows), default=0)
    return [row + [""] * (width - len(row)) for row in rows]
