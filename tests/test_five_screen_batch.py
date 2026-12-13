"""Exercise all real publishers using synthetic sources and in-memory Sheets."""
import asyncio
import contextlib
from copy import deepcopy
from datetime import date, datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import book_margin_screen as book
import cloud_screener
import negative_ev_fcf_screen as negative
import revenue_net_cash_screen as revenue
from screenerV3 import book_margin_output, negative_ev_output, revenue_net_cash_output
from screenerV3.completion import resume_verified, tab_title
from screenerV3.scan_coverage import ScanCoverage
from scripts import dispatch_other_screens as dispatch
from scripts import wait_for_main_screen as gate
import test_book_margin_output as book_sheet
import test_book_margin_screen as book_fixture
import test_completion as main_sheet
from test_main_v2_transport import FixtureHandler, make_screener, screener_class
import test_negative_ev_output as negative_sheet
import test_negative_ev_screen as negative_fixture
import test_revenue_net_cash_output as revenue_sheet
import test_revenue_net_cash_screen as revenue_fixture

DAY = datetime.now(timezone.utc).date()
SHA = 'f' * 40


def make_primary(kind, sheet, *, empty=False, degraded=False):
    factory = screener_class(kind)
    instance = make_screener(factory)
    instance.sheet_client = sheet
    read_profile = instance.handler.get_profile
    async def profile(session, ticker):
        if degraded:
            return []
        payload = await read_profile(session, ticker)
        if empty:
            for row in payload:
                row['country'] = 'CN'  # complete profile, genuine existing rule exclusion
        return payload
    instance.handler.get_profile = profile
    return instance


class FivePublishers(unittest.IsolatedAsyncioTestCase):
    async def test_healthy_empty_main_and_four_nonempty_outputs(self):
        main, v2 = main_sheet.Sheet(id='primary'), main_sheet.Sheet(id='v2')
        sheets = {'Screener': main, 'V2 Screener': v2}
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(StringIO()), patch.dict(os.environ, {}, clear=True):
            manifest = Path(td) / 'completion.json'
            await cloud_screener.main(
                sheet_factory=sheets.__getitem__, batch_date=DAY, manifest_path=str(manifest),
                pause=lambda _: asyncio.sleep(0), screener_factories={
                    'alpha': lambda: make_primary('payback_screener', main, empty=True),
                    'beta': lambda: make_primary('multi_metric_screener', v2),
                })
            a, b = resume_verified(main,'alpha',DAY), resume_verified(v2,'beta',DAY)
            self.assertEqual(a['row_count'], 0)
            self.assertTrue(a['verified_empty'])
            self.assertGreater(b['row_count'], 0)
            self.assertEqual(json.loads(manifest.read_text())['status'], 'both_writes_verified')

            book_client = book_fixture.FakeClient()
            # Keep source vintage deterministic relative to the assessment date.
            book_client.profiles['ONE']['as_of'] = datetime.now(timezone.utc).isoformat()
            environments = (
                (book, book_margin_output, book_sheet, book_client),
                (negative, negative_ev_output, negative_sheet, negative_fixture.FixtureClient()),
                (revenue, revenue_net_cash_output, revenue_sheet, revenue_fixture.FixtureClient()),
            )
            for module, output, test_sheet, client in environments:
                with self.subTest(screen=module.__name__), patch.dict(sys.modules, {
                        'gspread': types.SimpleNamespace(WorksheetNotFound=test_sheet.MissingSheet)}):
                    sheet = test_sheet.Sheet()
                    receipt = await module.screen(client, sheet, DAY)
                    raw = sheet.worksheet(tab_title(DAY))
                    self.assertGreater(len(raw.rows), 1)
                    self.assertTrue(raw.note.startswith(output.PREFIX))
                    self.assertEqual(output.resume_complete(sheet, DAY, module.CONFIG), receipt)

    async def test_provider_drop_is_not_a_verified_zero_or_pair_success(self):
        main, v2 = main_sheet.Sheet(id='primary'), main_sheet.Sheet(id='v2')
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(StringIO()):
            path = Path(td) / 'completion.json'
            with self.assertRaisesRegex(ValueError, 'Empty screener result'):
                await cloud_screener.main(
                    sheet_factory={'Screener':main, 'V2 Screener':v2}.__getitem__,
                    batch_date=DAY, manifest_path=str(path), pause=lambda _: asyncio.sleep(0),
                    screener_factories={
                        'alpha':lambda:make_primary('payback_screener', main, degraded=True),
                        'beta':lambda:make_primary('multi_metric_screener', v2),
                    })
            self.assertIsNone(resume_verified(main,'alpha',DAY))
            self.assertGreater(resume_verified(v2,'beta',DAY)['row_count'],0)
            self.assertFalse(path.exists())

    def test_coverage_counts_exact_symbols_not_duplicate_or_unrelated_rows(self):
        audit = ScanCoverage(['ABC','DEF','GHI'])
        self.assertIsNone(audit.profile({'symbol':'OTHER'}))
        for _ in range(5):
            audit.usable_profiles.add(audit.profile({'symbol':'ABC'}))
        self.assertFalse(audit.verified_empty())
        audit.usable_profiles.add(audit.profile({'symbol':'DEF'}))
        audit.begin('cash flow', [])
        self.assertTrue(audit.verified_empty())
        audit.begin('balance', ['ABC','DEF'])
        self.assertFalse(audit.verified_empty())


class FixtureActions:
    def __init__(self, *, failed=None):
        self.jobs, self.sent, self.failed = {}, [], failed
        self.parent = self.make(100, dispatch.MAIN_WORKFLOW)
    @staticmethod
    def make(ident, path, conclusion='success'):
        repo = {'full_name': dispatch.REPOSITORY}
        return dict(id=ident, path=path, event='workflow_dispatch', head_branch='main',
                    head_sha=SHA, created_at='2026-12-15T13:00:00Z', status='completed',
                    conclusion=conclusion, repository=repo, head_repository=repo)
    def request(self, path, data=None):
        if '/workflows/' in path:
            workflow = path.split('/workflows/')[1].split('/')[0]
            if data is None:
                return {'workflow_runs':[{'id':self.jobs[workflow]['id'],
                        'display_title':'Coordinated screener from run 100'}] if workflow in self.jobs else []}
            assert data == {'ref':'main','inputs':{'parent_run_id':'100'},'return_run_details':True}
            ident = 200 + len(self.jobs)
            self.sent.append(workflow)
            self.jobs[workflow] = self.make(ident, '.github/workflows/'+workflow,
                                           'failure' if workflow == self.failed else 'success')
            return {'workflow_run_id':ident}
        ident = int(path.rsplit('/',1)[-1])
        return deepcopy(self.parent if ident == 100 else next(j for j in self.jobs.values() if j['id']==ident))


class BatchRouting(unittest.TestCase):
    def test_dispatch_all_once_and_fail_when_any_child_fails(self):
        api = FixtureActions()
        with contextlib.redirect_stdout(StringIO()):
            dispatch.dispatch_batch(api,'100',SHA)
            dispatch.dispatch_batch(api,'100',SHA)
            self.assertEqual(api.sent, list(dispatch.WORKFLOWS))
            api.jobs[dispatch.WORKFLOWS[1]]['conclusion']='failure'
            with self.assertRaisesRegex(dispatch.DispatchError,'Not all child'):
                dispatch.dispatch_batch(api,'100',SHA)
            self.assertEqual(api.sent, list(dispatch.WORKFLOWS))

    def test_dispatch_child_cannot_claim_other_revision(self):
        api=FixtureActions()
        with contextlib.redirect_stdout(StringIO()):
            dispatch.dispatch_batch(api,'100',SHA)
            api.jobs[dispatch.WORKFLOWS[0]]['head_sha']='1'*40
            with self.assertRaisesRegex(dispatch.DispatchError,'identity'):
                dispatch.dispatch_batch(api,'100',SHA)

    def test_manual_gate_rejects_wrong_day_and_waits_for_verified_upstream_jobs(self):
        parent=FixtureActions.make(100,dispatch.MAIN_WORKFLOW)
        parent['run_attempt']=1
        parent['status']='in_progress'  # summary waits for children
        child=FixtureActions.make(101,'.github/workflows/book-margin-screen.yml')
        child['run_attempt']=1
        env = dict(GITHUB_REPOSITORY=dispatch.REPOSITORY,GITHUB_REF='refs/heads/main',
                   GITHUB_SHA=SHA,GITHUB_RUN_ID='101',GITHUB_RUN_ATTEMPT='1',
                   GITHUB_EVENT_NAME='workflow_dispatch',
                   GITHUB_WORKFLOW_REF=dispatch.REPOSITORY+'/'+child['path']+'@refs/heads/main')
        jobs=[dict(name=n,status='completed',conclusion='success',run_id=100,
                   run_attempt=1,head_sha=SHA) for n in ('test-completion','run-screener')]
        class API:
            def get_json(self,path):
                if path.endswith('/101'): return child
                if path.endswith('/100'): return parent
                return dict(total_count=len(jobs),jobs=jobs)
        gate.verify_manual_parent(API(),env,'100')
        jobs[1]['conclusion']='failure'
        with self.assertRaises(gate.GateError):
            gate.verify_manual_parent(API(),env,'100')
        jobs[1]['conclusion']='success'
        child['created_at']='2026-12-16T01:00:00Z'
        with self.assertRaisesRegex(gate.GateError,'batch'):
            gate.verify_manual_parent(API(),env,'100')
