"""One-click manual batch. Dispatch only the three declared screener workflows."""
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from screenerV3.batch_date import run_batch_date
from scripts.wait_for_main_screen import REPOSITORY, MAIN_WORKFLOW, normalized_path

WORKFLOWS = ('negative-ev-fcf-screen.yml', 'revenue-net-cash-screen.yml', 'book-margin-screen.yml')
ROOT = f'/repos/{REPOSITORY}/actions'
ORIGIN = 'https://api.github.com'


class DispatchError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class GitHub:
    def __init__(self, token, *, sleep=time.sleep, opener=None):
        self.token, self.sleep = token, sleep
        self.opener = opener or build_opener(NoRedirect())

    def request(self, path, data=None):
        method = 'GET' if data is None else 'POST'
        request = Request(ORIGIN + path, data=None if data is None else json.dumps(data).encode(),
                          method=method, headers={'Accept': 'application/vnd.github+json',
                          'Content-Type': 'application/json', 'X-GitHub-Api-Version': '2026-03-10'})
        request.add_unredirected_header('Authorization', 'Bearer ' + self.token)
        # Never retry a POST that may already have been accepted.
        for attempt in range(3 if method == 'GET' else 1):
            try:
                with self.opener.open(request, timeout=25) as response:
                    return json.load(response)
            except HTTPError as exc:
                status = exc.code
                exc.close()
                if method == 'POST' or status not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise DispatchError(f'{method} failed (HTTP {status}); inspect Actions before retrying') from None
            except (URLError, TimeoutError, ValueError):
                if method == 'POST' or attempt == 2:
                    raise DispatchError(f'{method} outcome unavailable; inspect Actions before retrying') from None
            self.sleep(5 * (attempt + 1))


def read_run(api, run_id, workflow, sha):
    run = api.request(f'{ROOT}/runs/{run_id}')
    if (str(run.get('id')) != str(run_id)
            or run.get('event') != 'workflow_dispatch'
            or run.get('head_branch') != 'main'
            or run.get('head_sha') != sha
            or normalized_path(run.get('path')) != workflow
            or run.get('repository', {}).get('full_name') != REPOSITORY
            or run.get('head_repository', {}).get('full_name') != REPOSITORY):
        raise DispatchError('Run identity or revision changed')
    return run


def ensure_child(api, workflow, parent_id):
    prefix = f'{ROOT}/workflows/{workflow}'
    query = urlencode({'branch': 'main', 'event': 'workflow_dispatch', 'per_page': 100})
    listing = api.request(f'{prefix}/runs?{query}')
    title = f'Coordinated screener from run {parent_id}'
    matches = [r for r in listing['workflow_runs'] if r.get('display_title') == title]
    if len(matches) > 1:
        raise DispatchError(f'{workflow}: duplicate child runs; inspect Actions')
    if matches:
        child_id = matches[0].get('id')
    else:
        payload = api.request(f'{prefix}/dispatches', {
            'ref': 'main', 'inputs': {'parent_run_id': parent_id}, 'return_run_details': True,
        })
        child_id = payload.get('workflow_run_id')
    if type(child_id) is not int or child_id < 1:
        raise DispatchError(f'{workflow}: GitHub did not return a run ID')
    return child_id


def dispatch_batch(api, parent_id, sha, *, clock=time.monotonic, sleep=time.sleep, budget=340*60, summary=None):
    parent = read_run(api, parent_id, MAIN_WORKFLOW, sha)
    batch = run_batch_date(parent)
    children = {}
    errors = []
    for workflow in WORKFLOWS:
        try:
            run_id = ensure_child(api, workflow, parent_id)
        except (DispatchError, KeyError, TypeError) as exc:
            print(f'{workflow}: dispatch not verified ({type(exc).__name__}: {exc})', flush=True)
            errors.append(workflow)
            continue
        children[workflow] = run_id
        line = f'[{workflow}](https://github.com/{REPOSITORY}/actions/runs/{run_id})'
        print(line, flush=True)
        if summary:
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'- {line}\n')
    deadline = clock() + budget
    while children and clock() < deadline:
        for workflow, run_id in list(children.items()):
            run = read_run(api, run_id, '.github/workflows/' + workflow, sha)
            if run_batch_date(run) != batch:
                raise DispatchError(f'{workflow}: child is outside the coordinated batch date')
            if run.get('status') == 'completed':
                conclusion = run.get('conclusion')
                print(f'{workflow}: {conclusion}', flush=True)
                if conclusion != 'success':
                    errors.append(workflow)
                del children[workflow]
        if children:
            sleep(min(90, max(0, deadline-clock())))
    if errors or children:
        raise DispatchError('Not all child workflows verified successful; see linked Actions runs')


if __name__ == '__main__':
    env = os.environ
    parent_id, sha = env.get('GITHUB_RUN_ID', ''), env.get('GITHUB_SHA', '')
    if (env.get('GITHUB_REPOSITORY') != REPOSITORY or env.get('GITHUB_REF') != 'refs/heads/main'
            or env.get('GITHUB_EVENT_NAME') != 'workflow_dispatch' or not re.fullmatch(r'[0-9]+', parent_id)
            or not re.fullmatch(r'[0-9a-f]{40}', sha) or not env.get('SCREENER_DISPATCH_TOKEN')):
        raise SystemExit('Invalid coordinated workflow context')
    try:
        dispatch_batch(GitHub(env['SCREENER_DISPATCH_TOKEN']), parent_id, sha, summary=env.get('GITHUB_STEP_SUMMARY'))
    except DispatchError as exc:
        raise SystemExit(str(exc)) from None
