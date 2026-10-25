"""Automated check of extras/video-delay.user.js in a real Chromium.

A synthetic <video> whose red channel encodes time plays in a page. After the
script attaches, the overlay canvas must show the colour the source had
DELAY ms earlier (within 100 ms), sit exactly over the video, and stay under
the page's own controls. Hotkeys and the disable toggle are checked too.

usage: .venv\\Scripts\\python extras\\test\\test_video_delay.py
"""
import pathlib
import sys
import time

from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = (HERE.parent / "video-delay.user.js").read_text(encoding="utf-8")
PAGE = (HERE / "delay_test_page.html").resolve().as_uri()
DELAY_MS = 1000
TOL_STEPS = 6          # 6 * 20 ms = 120 ms tolerance


def circ_diff(a, b):
    d = abs(a - b) % 256
    return min(d, 256 - d)


def main():
    failures = []
    with sync_playwright() as p:
        browser = None
        for kwargs in ({"channel": "msedge"}, {"channel": "chrome"}, {}):
            try:
                browser = p.chromium.launch(headless=True, args=["--autoplay-policy=no-user-gesture-required"], **kwargs)
                print("browser:", kwargs or "bundled chromium")
                break
            except Exception as exc:  # noqa: BLE001
                print("launch failed", kwargs, type(exc).__name__)
        if browser is None:
            print("no browser available"); return 2
        page = browser.new_page(viewport={"width": 900, "height": 600})
        page.goto(PAGE)
        page.wait_for_function("document.getElementById('v').readyState >= 2 && !document.getElementById('v').paused", timeout=10000)
        page.add_script_tag(content=SCRIPT)
        page.evaluate(f"window.sonoscastVideoDelay.delayMs = {DELAY_MS}")
        page.wait_for_function("window.sonoscastVideoDelay.overlays === 1", timeout=5000)
        print("overlay attached")
        time.sleep(DELAY_MS / 1000 + 1.5)   # let the queue fill past the delay

        # 1) geometry: canvas covers the video, controls stay on top
        geo = page.evaluate("""() => {
            const v = document.getElementById('v').getBoundingClientRect();
            const c = document.querySelector('.sonoscast-delay-canvas').getBoundingClientRect();
            const ctl = document.getElementById('controls').getBoundingClientRect();
            const top = document.elementFromPoint(ctl.left + 10, ctl.top + 10).id;
            const mid = document.elementFromPoint(v.left + v.width/2, v.top + 20);
            return { dx: c.left - v.left, dy: c.top - v.top, dw: c.width - v.width, dh: c.height - v.height,
                     controlsOnTop: top === 'controls', midIsCanvas: mid.className === 'sonoscast-delay-canvas' };
        }""")
        print("geometry:", geo)
        if any(abs(geo[k]) > 1.5 for k in ("dx", "dy", "dw", "dh")):
            failures.append(f"canvas not aligned with video: {geo}")
        if not geo["controlsOnTop"]:
            failures.append("page controls are hidden under the overlay")
        if geo["midIsCanvas"]:
            failures.append("overlay intercepts pointer events (should be pointer-events:none)")

        # 2) timing: overlay colour == source colour DELAY ms ago, sampled 8 times
        errs = []
        for _ in range(8):
            r = page.evaluate("""(delay) => {
                const c = document.querySelector('.sonoscast-delay-canvas');
                const ctx = c.getContext('2d');
                const now = performance.now();
                const px = ctx.getImageData(Math.floor(c.width/2), Math.floor(c.height/2), 1, 1).data;
                return { shown: px[0], expected: window.__srcRedAt(now - delay), live: window.__srcRedAt(now) };
            }""", DELAY_MS)
            errs.append((circ_diff(r["shown"], r["expected"]), circ_diff(r["shown"], r["live"])))
            time.sleep(0.25)
        worst = max(e[0] for e in errs)
        print("timing errors (steps of 20 ms) vs expected:", [e[0] for e in errs], " vs live:", [e[1] for e in errs])
        if worst > TOL_STEPS:
            failures.append(f"overlay is off by up to {worst * 20} ms from the requested {DELAY_MS} ms")
        if min(e[1] for e in errs) <= TOL_STEPS:
            failures.append("overlay sometimes shows the LIVE frame (no delay applied)")

        # 3) hotkeys: Ctrl+Shift+Up adds 100 ms; Ctrl+Shift+D disables and removes the canvas
        page.keyboard.press("Control+Shift+ArrowUp")
        d = page.evaluate("window.sonoscastVideoDelay.delayMs")
        badge = page.evaluate("document.getElementById('sonoscast-delay-badge')?.textContent")
        print("after Ctrl+Shift+Up:", d, "badge:", badge)
        if d != DELAY_MS + 100:
            failures.append(f"hotkey did not step delay (got {d})")
        page.keyboard.press("Control+Shift+KeyD")
        time.sleep(0.2)
        state = page.evaluate("({on: window.sonoscastVideoDelay.enabled, n: window.sonoscastVideoDelay.overlays, canvases: document.querySelectorAll('.sonoscast-delay-canvas').length})")
        print("after Ctrl+Shift+D:", state)
        if state["on"] or state["n"] != 0 or state["canvases"] != 0:
            failures.append(f"disable did not remove the overlay: {state}")
        page.keyboard.press("Control+Shift+KeyD")
        page.wait_for_function("window.sonoscastVideoDelay.overlays === 1", timeout=5000)
        print("re-enabled: overlay back")

        browser.close()

    if failures:
        print("\nFAIL"); [print(" -", f) for f in failures]; return 1
    print("\nPASS"); return 0


if __name__ == "__main__":
    sys.exit(main())
