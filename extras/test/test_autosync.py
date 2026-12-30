"""Automatic lip-sync check: the userscript must take its delay from a running
LoopCast (/lipsync.json), follow it live, and release the picture when the app
stops streaming. Runs the real app server in-process; no speaker or audio needed.
Tampermonkey's GM_xmlhttpRequest is shimmed with fetch for the test page.

usage: .venv\\Scripts\\python extras\\test\\test_autosync.py
"""
import pathlib
import sys
import time

from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import loopcast as lc  # noqa: E402

SCRIPT = (HERE.parent / "video-delay.user.js").read_text(encoding="utf-8")
PAGE = (HERE / "delay_test_page.html").resolve().as_uri()
# Wrapped in an IIFE: Playwright's evaluate() would otherwise treat a bare function expression as
# something to call immediately.
GM_SHIM = """(() => {
window.GM_xmlhttpRequest = function (o) {
  fetch(o.url, { cache: 'no-store' }).then(r => r.text().then(t => o.onload && o.onload({ status: r.status, responseText: t })))
    .catch(() => o.onerror && o.onerror());
};
})()"""


def main():
    failures = []
    bc = lc.AudioBroadcaster(lambda s: None, lc.WavCodec())
    srv = lc.StreamServer(bc, port=5555, prefill_seconds=0.0)   # the script scans 5555..5560
    srv.start()
    print("app server on port", srv.port)
    if srv.port > 5560:
        print("port outside the script's scan range; is another LoopCast running?"); return 2
    bc.running = True                  # pretend we are streaming without touching audio devices
    bc.measured_delay_s = 1.2
    bc.target_name = "Test speaker"

    with sync_playwright() as p:
        browser = None
        for kwargs in ({"channel": "msedge"}, {"channel": "chrome"}, {}):
            try:
                browser = p.chromium.launch(headless=True, args=["--autoplay-policy=no-user-gesture-required"], **kwargs)
                break
            except Exception:  # noqa: BLE001
                pass
        page = browser.new_page(viewport={"width": 900, "height": 600})
        page.goto(PAGE)
        page.wait_for_function("document.getElementById('v').readyState >= 2 && !document.getElementById('v').paused", timeout=10000)
        page.evaluate(GM_SHIM)
        page.evaluate(SCRIPT)
        # 1) picks up the app's number automatically
        page.wait_for_function("window.loopcastVideoDelay.app && window.loopcastVideoDelay.app.streaming", timeout=8000)
        d = page.evaluate("window.loopcastVideoDelay.delayMs")
        n = page.evaluate("window.loopcastVideoDelay.overlays")
        print(f"auto: app streaming, delayMs={d}, overlays={n}")
        if d != 1200:
            failures.append(f"expected 1200 ms from the app, got {d}")
        if n != 1:
            failures.append("overlay not attached while app streams")
        # 2) follows the app live (EQ switched on -> +85 ms)
        bc.eq.set_gains(lc.EQ_PRESETS["Bass boost"])
        page.wait_for_function("window.loopcastVideoDelay.delayMs === 1285", timeout=8000)
        print("live follow: delay became", page.evaluate("window.loopcastVideoDelay.delayMs"), "after EQ on")
        # 3) trim hotkey adds on top and persists
        page.keyboard.press("Control+Shift+ArrowUp")
        d2 = page.evaluate("window.loopcastVideoDelay.delayMs")
        print("trim: after Ctrl+Shift+Up delayMs =", d2, "trim =", page.evaluate("window.loopcastVideoDelay.trimMs"))
        if d2 != 1385:
            failures.append(f"trim not applied on top of app value (got {d2})")
        # 4) app stops streaming -> picture released
        bc.running = False
        page.wait_for_function("window.loopcastVideoDelay.overlays === 0", timeout=8000)
        print("release: app stopped, overlays =", page.evaluate("window.loopcastVideoDelay.overlays"))
        # 5) app streams again -> re-attach
        bc.running = True
        page.wait_for_function("window.loopcastVideoDelay.overlays === 1", timeout=8000)
        print("re-attach: app streaming again, overlays = 1")
        browser.close()

    srv.stop()
    if failures:
        print("\nFAIL"); [print(" -", f) for f in failures]; return 1
    print("\nPASS"); return 0


if __name__ == "__main__":
    sys.exit(main())
