"""Offline regression (isolated Chromium, no account or API call): since 2026-12-10 muse.ai shows a generated video in
the chat only as a poster wrapper ([data-hatch-video-wrapper] with an <img>); the <video> is mounted when the media
viewer ([data-hatch-media-lightbox]) opens. Video tasks must recognise the wrapper, read the video from the viewer
(not muse's avatar <video>), close the viewer again, and fail fast when the viewer never shows a video."""
import base64, importlib.util, json, os, shutil, socket, struct, subprocess, sys, tempfile, time, zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
source = next((a for a in sys.argv[1:] if not a.startswith('--')), str(ROOT / 'engine.py'))
spec = importlib.util.spec_from_file_location('candidate', source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
checks = 0


def ok(cond, label):
    global checks
    assert cond, label
    checks += 1
    print('PASS', label)


def png(w, h, rgb):
    raw = b''.join(b'\x00' + bytes(rgb) * w for _ in range(h))
    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    data = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) + \
        chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')
    return 'data:image/png;base64,' + base64.b64encode(data).decode()


def webm(tmp, w, h, color):
    out = os.path.join(tmp, '%s.webm' % color)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=%s:s=%dx%d:d=1:r=10' % (color, w, h),
                    '-c:v', 'libvpx', '-b:v', '100k', out], check=True)
    return Path(out).read_bytes()


def page_js(poster, result, avatar, with_video=True):
    """A muse-like thread: avatar video outside any dialog, the result as a poster wrapper that opens a lightbox."""
    return '''(async function(){
      async function blobUrl(b64, type){var r=await fetch('data:'+type+';base64,'+b64);return URL.createObjectURL(await r.blob());}
      var res=await blobUrl(%s,'video/webm'), av=await blobUrl(%s,'video/webm');
      document.body.innerHTML=`<div class="hatch-muse-charm-view"><video id="avatar" autoplay muted loop playsinline src="${av}"></video></div>
        <div data-testid="hatch-chat-attachment-presentation-video"><div><span class="contents">
        <div role="button" tabindex="0" id="open" data-hatch-video-wrapper="true" data-hatch-video-poster="%s"
             aria-label="Open animated video media-generation-test-0.mp4"><img alt="" src="%s">
             <span class="sr-only">Video duration: 0:01</span></div></span></div></div>`;
      window.clicks=0;window.viewerClosed=0;
      document.getElementById('open').addEventListener('click',function(){window.clicks++;
        setTimeout(function(){document.body.insertAdjacentHTML('beforeend',
          '<div role="dialog" data-hatch-media-lightbox="true" id="viewer">'+(%s?'<video muted playsinline src="'+res+'"></video>':'')+'</div>');},600);});
      document.addEventListener('keydown',function(e){if(e.key==='Escape'){var d=document.getElementById('viewer');if(d){d.remove();window.viewerClosed++;}}});
      return res;
    })()''' % (json.dumps(base64.b64encode(result).decode()), json.dumps(base64.b64encode(avatar).decode()),
               poster, poster, 'true' if with_video else 'false')


with tempfile.TemporaryDirectory(prefix='muse-video-lightbox-', dir=Path.home(), ignore_cleanup_errors=True) as tmp:
    if not shutil.which('ffmpeg'):
        raise SystemExit('ffmpeg required to build the test videos.')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    chromium = os.environ.get('MUSE2API_CHROMIUM') or next(
        (shutil.which(n) for n in ('chromium', 'chromium-browser', 'google-chrome') if shutil.which(n)), None)
    if not chromium:
        raise SystemExit('Chromium required; set MUSE2API_CHROMIUM to its executable.')
    cfg = SimpleNamespace(chromium=chromium, cdp_port=port, home_dir=str(Path.home()), extra_path='',
                          profile_dir=tmp + '/profile', data_dir=tmp, download_dir=tmp + '/downloads',
                          media_dir=tmp + '/media')
    Path(cfg.download_dir).mkdir()
    RESULT, AVATAR = webm(tmp, 72, 128, 'red'), webm(tmp, 96, 96, 'blue')
    POSTER = png(72, 128, (200, 30, 30))
    engine = module.MuseEngine(cfg)
    try:
        engine.start()
        page = engine._open_page()
        engine.page = page
        engine._scroll_bottom = lambda: None

        result_src = page.js(page_js(POSTER, RESULT, AVATAR), await_promise=True)
        time.sleep(0.5)
        att = [a for a in engine.attachments() if a.get('vWrap')]
        ok(len(att) == 1 and att[0]['src'] == POSTER and not att[0]['vSrc'] and 'media-generation' in att[0]['vName'],
           'the chat result is recognised as a video wrapper with only a poster')
        att = att[0]

        found = engine._wait_attachment('', 10, 'video')
        ok(found and found.get('vWrap') and found['src'] == POSTER, 'a video task accepts the wrapper as its result')

        t0 = time.time()
        shown = engine._lightbox_video(att, timeout=10)
        ok(shown and shown['src'] == result_src and (shown['w'], shown['h']) == (72, 128),
           'the viewer is opened and the generated video is chosen, not the avatar (%.1fs)' % (time.time() - t0))
        data, mime, _ = engine.extract_bytes(shown['src'], expect='video')
        ok(data == RESULT and 'webm' in mime, 'the video bytes are read from the viewer')
        engine._close_viewer()
        ok(page.js('window.viewerClosed') == 1 and page.js("!!document.getElementById('viewer')") is False,
           'the viewer is closed again')

        page.js(page_js(POSTER, RESULT, AVATAR, with_video=False), await_promise=True)
        time.sleep(0.3)
        att = [a for a in engine.attachments() if a.get('vWrap')][0]
        t0 = time.time()
        ok(engine._lightbox_video(att, timeout=3) is None and time.time() - t0 < 6,
           'a viewer that never shows a video gives up instead of waiting for the task timeout')

        page.js('document.body.innerHTML="";')
        def fake_send(prompt):
            page.js(page_js(POSTER, RESULT, AVATAR), await_promise=True)
            return 'clicked'
        engine._send = fake_send
        res = engine._generate_attached('dolly in', 'video', time.monotonic() + 60, None, None, set())
        ok(res['kind'] == 'video' and open(res['path'], 'rb').read() == RESULT and (res['w'], res['h']) == (72, 128)
           and page.js("!!document.getElementById('viewer')") is False,
           'a video task delivers the viewer video end to end and leaves the viewer closed')
    finally:
        try:
            engine.stop()
        except Exception:
            pass

print('VIDEO_LIGHTBOX %d passed' % checks)
