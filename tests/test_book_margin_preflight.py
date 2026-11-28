from contextlib import redirect_stderr
from datetime import date
from io import StringIO
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from screenerV3 import completion

ENV = {"GITHUB_RUN_ID": "42", "GITHUB_REPOSITORY": "tester/project"}
MANUAL = {"id": 42, "created_at": "2026-11-28T14:27:38Z", "event": "workflow_dispatch"}


def response(run):
    return StringIO(json.dumps(run))


def fail(status, headers=None):
    return HTTPError('https://example.test/private?sentinel=credential', status, 'secret response', headers, StringIO('secret body'))


class PreflightTests(unittest.TestCase):
    @patch.dict(os.environ, ENV, clear=True)
    def test_confirmed_rate_limit_retries_and_retains_original_manual_date(self):
        with patch.object(completion, 'urlopen', side_effect=[fail(403, {'Retry-After': '3'}), response(MANUAL)]) as get, patch.object(completion.time, 'sleep') as sleep:
            self.assertEqual(completion.london_batch_date(retry_metadata=True), date(2026, 11, 28))
            self.assertEqual(get.call_count, 2)
            sleep.assert_called_once_with(3)

    @patch.dict(os.environ, ENV, clear=True)
    def test_scheduled_delayed_creation_still_belongs_to_friday(self):
        run = dict(MANUAL, event='schedule')
        with patch.object(completion, 'urlopen', return_value=response(run)):
            self.assertEqual(completion.london_batch_date(retry_metadata=True), date(2026, 11, 27))

    @patch.dict(os.environ, ENV, clear=True)
    def test_permanent_error_does_not_retry_and_diagnostic_is_sanitized(self):
        output = StringIO()
        with patch.object(completion, 'urlopen', side_effect=fail(403)) as get, patch.object(completion.time, 'sleep') as sleep, redirect_stderr(output):
            with self.assertRaises(completion.RunMetadataError):
                with completion.screen_preflight('GitHub run metadata'):
                    completion.london_batch_date(retry_metadata=True)
            self.assertEqual(get.call_count, 1)
            sleep.assert_not_called()
        self.assertEqual(output.getvalue(), 'Pre-scan GitHub run metadata failed: screenerV3.completion.RunMetadataError (HTTP 403)\n')

    @patch.dict(os.environ, ENV, clear=True)
    def test_transport_and_server_exhaustion_has_no_date_fallback(self):
        with patch.object(completion, 'urlopen', side_effect=[URLError('private'), fail(503), fail(502)]) as get, patch.object(completion.time, 'sleep'):
            with self.assertRaises(completion.RunMetadataError) as exc:
                completion.london_batch_date(retry_metadata=True)
            self.assertEqual(exc.exception.status, 502)
            self.assertEqual(get.call_count, 3)

    @patch.dict(os.environ, ENV, clear=True)
    def test_other_producers_keep_single_attempt_with_original_error(self):
        with patch.object(completion, 'urlopen', side_effect=fail(503)) as get, patch.object(completion.time, 'sleep') as sleep:
            with self.assertRaises(HTTPError):
                completion.london_batch_date()
            self.assertEqual(get.call_count, 1)
            sleep.assert_not_called()

    @patch.dict(os.environ, ENV, clear=True)
    def test_mismatched_run_does_not_pass(self):
        with patch.object(completion, 'urlopen', return_value=response(dict(MANUAL, id=43))):
            with self.assertRaisesRegex(ValueError, 'identity mismatch'):
                completion.london_batch_date(retry_metadata=True)


if __name__ == "__main__":
    unittest.main()
