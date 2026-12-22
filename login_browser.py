"""网页登录：在服务器上开一个有界面的 Chromium，经 noVNC 让管理员手动登录 muse.ai。

登录窗口是普通浏览器（不带远程调试参数），避免登录页识别自动化环境；点「完成」时
先正常关掉它，再用同一个 profile 起一个无头实例经 CDP 读出 cookie（含 httpOnly）。
VNC 只监听 127.0.0.1，浏览器经 app.py 转发的 WebSocket 连进来，凭一次性票据鉴权。
"""
from __future__ import annotations

import os
import secrets
import shutil
import signal
import subprocess
import threading
import time

from cdp import CDP, http_json

DISPLAY = int(os.environ.get("MUSE2API_LOGIN_DISPLAY", "77"))
VNC_PORT = int(os.environ.get("MUSE2API_LOGIN_VNC_PORT", "5977"))
CDP_PORT = int(os.environ.get("MUSE2API_LOGIN_CDP_PORT", "19212"))
IDLE_TIMEOUT = int(os.environ.get("MUSE2API_LOGIN_IDLE_TIMEOUT", "1800"))
NOVNC_DIRS = ("/usr/share/novnc", "/usr/share/webapps/novnc")
SCREEN = (1280, 860)


class LoginBrowserError(RuntimeError):
    pass


def novnc_dir() -> str | None:
    for d in NOVNC_DIRS:
        if os.path.isfile(os.path.join(d, "vnc.html")):
            return d
    return None


def missing_tools(chromium: str) -> list[str]:
    missing = [t for t in ("Xvfb", "x11vnc") if not shutil.which(t)]
    if not (shutil.which(chromium) or os.path.isfile(chromium)):
        missing.append(chromium)
    if not novnc_dir():
        missing.append("novnc")
    return missing


def _muse_cookie(c: dict) -> bool:
    dom = (c.get("domain") or "").lstrip(".").lower()
    return dom == "muse.ai" or dom.endswith(".muse.ai")


class LoginSession:
    def __init__(self, aid: str, label: str, profile: str, chromium: str,
                 site_url: str, proxy_server: str | None, log_path: str):
        self.aid = aid
        self.label = label
        self.profile = profile
        self.chromium = chromium
        self.site_url = site_url
        self.proxy_server = proxy_server
        self.log_path = log_path
        self.ticket = secrets.token_urlsafe(24)
        self.started_at = int(time.time())
        self.last_seen = time.time()
        self.xvfb: subprocess.Popen | None = None
        self.vnc: subprocess.Popen | None = None
        self.chrome: subprocess.Popen | None = None
        self._log = None

    def _env(self) -> dict:
        env = dict(os.environ)
        env["DISPLAY"] = f":{DISPLAY}"
        return env

    def _spawn(self, args: list[str], env: dict | None = None) -> subprocess.Popen:
        if self._log is None:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            self._log = open(self.log_path, "ab", buffering=0)
        return subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT,
                                env=env or self._env(), start_new_session=True)

    def _chrome_args(self, headless: bool) -> list[str]:
        args = [self.chromium, "--no-sandbox", "--disable-dev-shm-usage",
                "--no-first-run", "--no-default-browser-check", "--password-store=basic",
                f"--user-data-dir={self.profile}"]
        if self.proxy_server:
            args.append(f"--proxy-server={self.proxy_server}")
        if headless:
            args += ["--headless=new", "--disable-gpu", f"--remote-debugging-port={CDP_PORT}",
                     "--remote-debugging-address=127.0.0.1", "--remote-allow-origins=*", "about:blank"]
        else:
            args += ["--window-position=0,0", f"--window-size={SCREEN[0]},{SCREEN[1]}",
                     "--start-maximized", self.site_url]
        return args

    def _clear_locks(self):
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            p = os.path.join(self.profile, name)
            if os.path.lexists(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    def start_display(self):
        lock = f"/tmp/.X{DISPLAY}-lock"
        if os.path.exists(lock):
            try:
                os.unlink(lock)
            except OSError:
                pass
        self.xvfb = self._spawn(["Xvfb", f":{DISPLAY}", "-screen", "0",
                                 f"{SCREEN[0]}x{SCREEN[1]}x24", "-nolisten", "tcp"])
        for _ in range(50):
            if os.path.exists(f"/tmp/.X11-unix/X{DISPLAY}"):
                break
            if self.xvfb.poll() is not None:
                raise LoginBrowserError("Xvfb 启动失败，详见 data/login-browser.log")
            time.sleep(0.1)
        self.vnc = self._spawn(["x11vnc", "-display", f":{DISPLAY}", "-rfbport", str(VNC_PORT),
                                "-localhost", "-nopw", "-forever", "-shared", "-quiet"])
        time.sleep(0.5)
        if self.vnc.poll() is not None:
            raise LoginBrowserError("x11vnc 启动失败，详见 data/login-browser.log")

    def open_window(self):
        if self.chrome and self.chrome.poll() is None:
            return
        os.makedirs(self.profile, exist_ok=True)
        self._clear_locks()
        self.chrome = self._spawn(self._chrome_args(headless=False))

    def window_open(self) -> bool:
        return bool(self.chrome and self.chrome.poll() is None)

    @staticmethod
    def _stop(proc: subprocess.Popen | None, grace: float = 10.0):
        if not proc or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (OSError, AttributeError):
            proc.terminate()
        try:
            proc.wait(grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, AttributeError):
                proc.kill()
            proc.wait(5)

    def close_window(self):
        self._stop(self.chrome, grace=15.0)
        self.chrome = None

    def read_cookies(self) -> tuple[dict, dict]:
        self.close_window()
        self._clear_locks()
        env = dict(os.environ)
        env.pop("DISPLAY", None)
        proc = self._spawn(self._chrome_args(headless=True), env=env)
        try:
            ws = None
            for _ in range(60):
                if proc.poll() is not None:
                    raise LoginBrowserError("读取 cookie 的浏览器没起来，详见 data/login-browser.log")
                try:
                    ws = http_json(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2)["webSocketDebuggerUrl"]
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.5)
            if not ws:
                raise LoginBrowserError("读取 cookie 的浏览器没有打开调试端口")
            browser = CDP(ws, timeout=30)
            try:
                got = browser.send("Storage.getCookies").get("result", {}).get("cookies") or []
            finally:
                browser.close()
        finally:
            self._stop(proc, grace=10.0)
        cookies: dict[str, str] = {}
        expires: dict[str, int] = {}
        for c in got:
            if not _muse_cookie(c) or not c.get("name") or not c.get("value"):
                continue
            cookies[c["name"]] = c["value"]
            try:
                exp = int(float(c.get("expires", -1)))
            except (TypeError, ValueError):
                exp = -1
            if exp > 0:
                expires[c["name"]] = exp
        return cookies, expires

    def shutdown(self):
        self._stop(self.chrome, grace=10.0)
        self._stop(self.vnc, grace=3.0)
        self._stop(self.xvfb, grace=3.0)
        self.chrome = self.vnc = self.xvfb = None
        if self._log:
            try:
                self._log.close()
            except OSError:
                pass
            self._log = None

    def view(self) -> dict:
        return {"active": True, "id": self.aid, "label": self.label, "started_at": self.started_at,
                "window_open": self.window_open(),
                "view_path": f"login-browser/{self.ticket}/vnc.html?autoconnect=1&resize=scale"
                             f"&reconnect=1&path=login-browser/{self.ticket}/websockify"}


class LoginBrowser:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.session: LoginSession | None = None

    def profile_for(self, aid: str) -> str:
        return os.path.join(self.cfg.profile_root, "login", aid)

    def start(self, aid: str, label: str, proxy: dict | None) -> dict:
        with self.lock:
            cur = self.session
            if cur and cur.aid != aid:
                raise LoginBrowserError(f"账号 {cur.label} 的登录窗口还开着，先在那边完成或取消")
            if cur:
                cur.open_window()
                cur.last_seen = time.time()
                return cur.view()
            missing = missing_tools(self.cfg.chromium)
            if missing:
                raise LoginBrowserError("此环境缺少网页登录需要的组件：" + "、".join(missing)
                                        + "（Docker 镜像已内置；本机部署请自行安装）")
            server = None
            if proxy:
                if proxy.get("username") or proxy.get("password"):
                    raise LoginBrowserError("这个账号的代理带用户名密码，网页登录窗口不支持，请先在「代理」里改成无认证代理或清空")
                server = proxy.get("server")
            sess = LoginSession(aid, label, self.profile_for(aid), self.cfg.chromium, self.cfg.site_url,
                                server, os.path.join(self.cfg.data_dir, "login-browser.log"))
            try:
                sess.start_display()
                sess.open_window()
            except Exception:
                sess.shutdown()
                raise
            self.session = sess
            return sess.view()

    def status(self, aid: str | None = None) -> dict:
        with self.lock:
            sess = self.session
            if not sess or (aid and sess.aid != aid):
                return {"active": False, "busy_with": sess.label if sess else None}
            return sess.view()

    def by_ticket(self, ticket: str) -> LoginSession | None:
        sess = self.session
        if sess and secrets.compare_digest(sess.ticket, ticket or ""):
            sess.last_seen = time.time()
            return sess
        return None

    def harvest(self, aid: str) -> tuple[dict, dict]:
        with self.lock:
            sess = self.session
            if not sess or sess.aid != aid:
                raise LoginBrowserError("这个账号没有打开的登录窗口")
            sess.last_seen = time.time()
            return sess.read_cookies()

    def reopen(self, aid: str):
        with self.lock:
            sess = self.session
            if sess and sess.aid == aid:
                sess.open_window()

    def close(self, aid: str | None = None) -> bool:
        with self.lock:
            sess = self.session
            if not sess or (aid and sess.aid != aid):
                return False
            self.session = None
        sess.shutdown()
        return True

    def reap_idle(self) -> bool:
        sess = self.session
        if sess and time.time() - sess.last_seen > IDLE_TIMEOUT:
            return self.close(sess.aid)
        return False
