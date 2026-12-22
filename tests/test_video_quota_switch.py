"""A used-up weekly video limit skips that account for a few hours and retries on the next one."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

QUOTA_EN = ("模型未生成媒体，仅返回文本: That generation failed — the video limit for the last 7 days "
            "has been reached, so no clip was produced.")
QUOTA_WEEKLY = ("模型未生成媒体，仅返回文本: Muse: You\u2019ve reached your weekly video generation limit. "
                "Upgrade now to create more videos. Upgrade")
QUOTA_ZH = "模型未生成媒体，仅返回文本: 生成尝试被过去 7 天的视频额度挡下了，这次没有生成出视频。"
QUOTA_NOT_RESET_ZH = "模型未生成媒体，仅返回文本: 这一镜仍没能生成：视频工具的本周限额尚未重置，没有产生 MP4，目前仍缺失。"
QUOTA_NOT_RESET_EN = ("模型未生成媒体，仅返回文本: The shot is still missing: the video tool\u2019s limit "
                      "hasn\u2019t reset yet, so no MP4 was produced.")
RESET_FRAME = "模型未生成媒体，仅返回文本: 我把构图重置回首帧后发现人物位置冲突，先暂停生成。"
CONFLICT = "模型未生成媒体，仅返回文本: 先暂停生成 — 首帧与文字描述有关键冲突，我没有自行取舍。"
BUSY = "模型未生成媒体，仅返回文本: 这次生成失败了：视频服务当前繁忙，没有生成可播放的 MP4。"


def cookies(name):
    return {"hatch_sess": name, "hatch_vml": name, "hatch_native_auth_device": name}


with tempfile.TemporaryDirectory() as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home, MUSE2API_KEY="test-only")
    spec = importlib.util.spec_from_file_location("video_quota_candidate", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)

    for text, want in ((QUOTA_EN, True), (QUOTA_WEEKLY, True), (QUOTA_ZH, True), (QUOTA_NOT_RESET_ZH, True),
                       (QUOTA_NOT_RESET_EN, True), (RESET_FRAME, False), (CONFLICT, False), (BUSY, False)):
        assert app.is_video_quota_refusal(text) is want, text
    print("PASS: the weekly video limit is told apart from refusals and a busy service")

    one = app.store.add_account(cookies("one"), "one")
    two = app.store.add_account(cookies("two"), "two")
    now = int(time.time())
    app.store.tasks["task_old"] = {"id": "task_old", "kind": "video", "status": "completed",
                                   "account": one["id"], "created_at": now - 5 * 24 * 3600}
    app.store.update_account(one["id"], quota={"weekly_reset": "Dec 25", "weekly_used_pct": 2,
                                               "extra_left": "867M tokens left", "found": True})
    assert app.store.video_quota_eta(one["id"], now) == now + 6 * 3600
    assert app.store.video_quota_eta(two["id"], now) == now + 6 * 3600
    print("PASS: a blocked account is asked again after a few hours whatever its history or token quota")

    calls = []

    def first_is_out_of_videos(cookies, prompt, **kwargs):
        calls.append(cookies["hatch_sess"])
        if cookies["hatch_sess"] == "one":
            raise app.MuseModelRefusalError(QUOTA_EN)
        return {"filename": "v.mp4", "size": 1, "kind": "video"}

    def run(kind="video", gen=first_is_out_of_videos):
        with patch.object(app, "_renew_and_persist", side_effect=lambda ident, **_: app.store.get_account(ident)), \
             patch.object(app, "_sync_cookies"), patch.object(app.engine, "start"), \
             patch.object(app.engine, "generate", side_effect=gen), \
             patch.object(app.engine, "reset_thread"), patch.object(app.engine, "close_current_page"), \
             patch.object(app.store, "pick_account",
                          side_effect=lambda exclude_ids=None, **_: next(
                              (a for a in app.store.accounts if a["id"] not in (exclude_ids or set())), None)):
            return app._run_generation_locked("p", kind, 60, deadline=app.time.monotonic() + 60)

    res, used = run()
    assert calls == ["one", "two"] and used == two["id"], (calls, used)
    blocked = app.store.video_quota_blocked()
    assert set(blocked) == {one["id"]} and blocked[one["id"]] > now
    assert "视频周额度用完" in app.store.get_account(one["id"])["note"]
    print("PASS: a used-up account is skipped for a few hours and the video is made on the next one")

    calls.clear()
    res, used = run()
    assert calls == ["two"], "the blocked account is not tried again"
    print("PASS: later videos never start on the blocked account")

    def images_work(cookies, prompt, **kwargs):
        calls.append(cookies["hatch_sess"])
        return {"filename": "i.png", "size": 1, "kind": "image"}

    calls.clear()
    res, used = run(kind="image", gen=images_work)
    assert calls == ["one"], "the video limit does not keep the account from images"
    print("PASS: images still use the account")

    def everyone_out(cookies, prompt, **kwargs):
        calls.append(cookies["hatch_sess"])
        raise app.MuseModelRefusalError(QUOTA_ZH)

    calls.clear()
    try:
        run(gen=everyone_out)
    except app.MuseVideoQuotaExhausted as exc:
        assert "所有 2 个账号的视频周额度都用完了" in str(exc) and "后再试" in str(exc), str(exc)
    else:
        raise AssertionError("all accounts used up must fail with the retry time")
    assert calls == ["two"], calls
    print("PASS: when every account is used up the task fails at once and says when the first one is tried again")

    try:
        run(gen=first_is_out_of_videos)
    except app.MuseVideoQuotaExhausted:
        pass
    else:
        raise AssertionError("a new video must not wait for an account while all are used up")
    print("PASS: a new video fails at once instead of waiting for an idle account")

    for a in app.store.accounts:
        a["video_quota_until"] = now - 1
    calls.clear()

    def conflict(cookies, prompt, **kwargs):
        calls.append(cookies["hatch_sess"])
        raise app.MuseModelRefusalError(CONFLICT)

    try:
        run(gen=conflict)
    except app.MuseVideoQuotaError:
        raise AssertionError("an ordinary refusal is not a quota problem")
    except app.MuseModelRefusalError:
        pass
    assert len(calls) == 1 and not app.store.video_quota_blocked(), "an ordinary refusal still fails on the first account"
    print("PASS: an expired block is lifted and an ordinary refusal still does not rotate")
