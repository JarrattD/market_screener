from contextlib import redirect_stderr
from io import StringIO
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from screenerV3 import book_margin_sheet_io as io


class TransportTests(unittest.TestCase):
    def run_with(self, method, side_effect, error=None):
        gspread = ModuleType("gspread")
        exceptions = ModuleType("gspread.exceptions")
        requests = ModuleType("requests")
        transport = ModuleType("requests.exceptions")
        http_client = ModuleType("gspread.http_client")
        exceptions.APIError = type("APIError", (Exception,), {})
        for name, base in [
            ("ConnectionError", Exception), ("Timeout", Exception),
            ("ChunkedEncodingError", Exception), ("ProxyError", None), ("SSLError", None),
        ]:
            setattr(transport, name, type(name, (base or transport.ConnectionError,), {"__module__": "requests.exceptions"}))
        request = Mock(side_effect=[getattr(transport, v)("do not log secret") if isinstance(v, str) and hasattr(transport, v) else v for v in side_effect])

        class HTTPClient:
            def request(self, *args, **kwargs):
                return request(*args, **kwargs)

        http_client.HTTPClient = HTTPClient
        gspread.service_account = lambda filename, http_client: http_client()
        modules = {"gspread": gspread, "gspread.exceptions": exceptions, "gspread.http_client": http_client,
                   "requests": requests, "requests.exceptions": transport}
        log = StringIO()
        with patch.dict(sys.modules, modules), patch.object(io.time, "sleep"), redirect_stderr(log):
            client = io.service_account("unused")
            if error:
                with self.assertRaises(getattr(transport, error)):
                    client.request(method, "https://example.invalid/private")
            else:
                self.assertEqual(client.request(method, "https://example.invalid/private"), {"ok": True})
        self.assertNotIn("secret", log.getvalue())
        self.assertNotIn("example.invalid", log.getvalue())
        return request.call_count, log.getvalue()

    def test_get_can_recover_and_remains_bounded(self):
        self.assertEqual(self.run_with("GET", ["ConnectionError", "Timeout", {"ok": True}])[0], 3)
        count, log = self.run_with("GET", ["ConnectionError"] * 6, "ConnectionError")
        self.assertEqual(count, io.RETRY_COUNT + 1)
        self.assertIn("transport failed: requests.exceptions.ConnectionError", log)

    def test_ambiguous_transport_writes_never_replayed(self):
        for verb in ["POST", "PUT"]:
            with self.subTest(verb=verb):
                self.assertEqual(self.run_with(verb, ["ConnectionError"], "ConnectionError")[0], 1)

    def test_tls_or_proxy_failure_not_retried(self):
        for name in ["SSLError", "ProxyError"]:
            with self.subTest(name=name):
                self.assertEqual(self.run_with("GET", [name], name)[0], 1)
