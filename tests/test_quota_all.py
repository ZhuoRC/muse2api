"""POST /admin/quota/all checks enabled accounts one at a time in the background and records each result."""
import os, sys, tempfile, threading, time
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
home = tempfile.TemporaryDirectory()
os.environ.update(MUSE2API_HOME=home.name, MUSE2API_PROFILE_ROOT=home.name, MUSE2API_KEY='test-only')
import app

ids = {}
for label in ('a@example.com', 'b@example.com', 'c@example.com', 'off@example.com'):
    ids[label] = app.add_account(app.AccountRequest(label=label, cookies={'hatch_sess': 's'}))['added'][0]['id']
app.store.update_account(ids['off@example.com'], enabled=False)

active = 0
peak = 0
calls = []
gate = threading.Event()
guard = threading.Lock()


def fake_quota(aid):
    global active, peak
    with guard:
        active += 1
        peak = max(peak, active)
    gate.wait(2)
    time.sleep(0.02)
    with guard:
        active -= 1
    calls.append(aid)
    if aid == ids['b@example.com']:
        raise app.MuseAuthError('session expired')
    if aid == ids['c@example.com']:
        raise app.MuseGenerationError('额度面板未读到有效数据；旧缓存未覆盖')
    q = {"found": True, "plan": "Free plan", "weekly_used_pct": 12, "checked_at": int(time.time())}
    app.store.update_account(aid, quota=q)
    return q


def wait_done():
    for _ in range(200):
        st = app.query_all_quota_status()
        if not st['running']:
            return st
        time.sleep(0.02)
    raise AssertionError('bulk quota check did not finish')


with patch.object(app, '_quota_sync', side_effect=fake_quota):
    r = app.query_all_quota()
    assert r['status'] == 'started' and r['total'] == 3 and r['running']
    busy = app.query_all_quota()
    assert busy['status'] == 'busy'
    assert app.list_accounts()['quota_all']['running']
    gate.set()
    st = wait_done()
    assert peak == 1, peak
    assert calls == [ids['a@example.com'], ids['b@example.com'], ids['c@example.com']], calls
    assert st['done'] == 3 and st['ok_count'] == 1 and st['failed_count'] == 2 and st['current'] is None
    by = {x['label']: x for x in st['results']}
    assert by['a@example.com']['ok'] and by['a@example.com']['weekly_used_pct'] == 12
    assert not by['b@example.com']['ok'] and 'session expired' in by['b@example.com']['error']
    assert app.store.get_account(ids['b@example.com'])['ok'] is False
    assert not by['c@example.com']['ok']

    calls.clear()
    r = app.query_all_quota(include_disabled=True)
    assert r['status'] == 'started' and r['total'] == 4
    st = wait_done()
    assert ids['off@example.com'] in calls and st['done'] == 4

print('PASS: bulk quota check runs serially in the background, skips disabled accounts by default and records each result')
home.cleanup()
