"""Web login: finish writes verified cookies back; unverified sessions reopen the window; tickets gate noVNC."""
import os, sys, tempfile
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
home = tempfile.TemporaryDirectory()
os.environ.update(MUSE2API_HOME=home.name, MUSE2API_PROFILE_ROOT=home.name, MUSE2API_KEY='test-only')
import app
import login_browser
from fastapi.testclient import TestClient
from engine import MuseAuthError

acc, _ = app.store.import_account({"hatch_sess": "old"}, "login@example.com")
aid = acc["id"]
lb = app.LOGIN_BROWSER

try:
    lb.start(aid, "login@example.com", {"server": "http://proxy.example.com:8080", "username": "u", "password": "p"})
    raise AssertionError("authenticated proxy must be refused")
except login_browser.LoginBrowserError as exc:
    assert "代理" in str(exc) or "缺少" in str(exc)

with patch.object(login_browser, "missing_tools", return_value=["Xvfb"]):
    try:
        lb.start(aid, "login@example.com", None)
        raise AssertionError("missing tools must be reported")
    except login_browser.LoginBrowserError as exc:
        assert "Xvfb" in str(exc)

reopened = []
with patch.object(lb, "harvest", return_value=({"other": "x"}, {})), \
        patch.object(lb, "reopen", side_effect=reopened.append):
    r = app._finish_login_sync(aid)
assert not r["ok"] and "hatch_sess" in r["error"] and reopened == [aid]

reopened.clear()
with patch.object(lb, "harvest", return_value=({"hatch_sess": "new"}, {"hatch_sess": 1_900_000_000})), \
        patch.object(lb, "reopen", side_effect=reopened.append), \
        patch.object(app.engine, "renew_session_http", side_effect=MuseAuthError("401")):
    r = app._finish_login_sync(aid)
assert not r["ok"] and "401" in r["error"] and reopened == [aid]
assert app.store.get_account(aid)["cookies"] == {"hatch_sess": "old"}

closed = []
ok = {"ok": True, "vm_state": "RUNNING", "cookies": {"hatch_sess": "fresh", "hatch_gw": "g"},
      "cookies_exp": {"hatch_sess": 1_900_000_000}}
with patch.object(lb, "harvest", return_value=({"hatch_sess": "new"}, {})), \
        patch.object(lb, "close", side_effect=closed.append), \
        patch.object(app.engine, "renew_session_http", return_value=ok):
    r = app._finish_login_sync(aid)
saved = app.store.get_account(aid)
assert r["ok"] and r["cookie_count"] == 2 and closed == [aid]
assert saved["cookies"] == {"hatch_sess": "fresh", "hatch_gw": "g"} and saved["ok"] is True
assert saved["last_keepalive"] and "网页登录成功" in saved["note"]

client = TestClient(app.app)
assert client.get("/login-browser/nope/vnc.html").status_code == 404
H = {"Authorization": "Bearer test-only"}
assert client.get(f"/admin/accounts/{aid}/login-browser", headers=H).json()["active"] is False
assert client.post(f"/admin/accounts/{aid}/login-browser").status_code == 401

novnc = tempfile.TemporaryDirectory()
Path(novnc.name, "vnc.html").write_text("<html>vnc</html>")
Path(home.name, "secret.txt").write_text("secret")
sess = login_browser.LoginSession(aid, "login@example.com", home.name, "chromium", "https://muse.ai/", None,
                                  os.path.join(home.name, "lb.log"))
lb.session = sess
with patch.object(login_browser, "novnc_dir", return_value=novnc.name):
    assert client.get(f"/login-browser/{sess.ticket}/vnc.html").text == "<html>vnc</html>"
    assert client.get(f"/login-browser/{sess.ticket}/..%2F..%2Fsecret.txt").status_code == 404
    assert client.get("/login-browser/wrong/vnc.html").status_code == 404
view = client.get(f"/admin/accounts/{aid}/login-browser", headers=H).json()
assert view["active"] and view["view_url"].startswith(f"/login-browser/{sess.ticket}/vnc.html?")
assert f"path=login-browser/{sess.ticket}/websockify" in view["view_url"]
lb.session = None
print("ok")
