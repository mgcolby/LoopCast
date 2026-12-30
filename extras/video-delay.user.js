// ==UserScript==
// @name         LoopCast Video Delay
// @namespace    https://github.com/mgcolby/LoopCast
// @version      1.1.0
// @description  Lip sync for LoopCast: holds back the picture of any HTML5 video to match the audio playing late on your Sonos. Automatic while LoopCast is streaming (it asks the app how far behind the speaker is); Ctrl+Shift+Up/Down trims in 100 ms steps, Ctrl+Shift+D toggles.
// @author       Michael Colby
// @license      MIT
// @match        *://*/*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// @downloadURL  https://github.com/mgcolby/LoopCast/raw/main/extras/video-delay.user.js
// @updateURL    https://github.com/mgcolby/LoopCast/raw/main/extras/video-delay.user.js
// ==/UserScript==

/*
How it works
  The page's <video> keeps playing untouched (that is what feeds the laptop's
  audio, and so the Sonos). We lay a <canvas> exactly over it, grab each
  presented frame, and draw it again DELAY ms later. Audio late on the speaker
  plus picture late on screen equals lip sync.

Limits
  - Protected video (Netflix, Prime, Disney+) cannot be read into a canvas; the
    overlay shows black there, so the script leaves those videos alone.
  - Use the site's own fullscreen button (YouTube, Twitch). If a page
    fullscreens the raw <video> element itself, the overlay is not shown.
  - The laptop's own speakers are still a second early. Turn them down.
*/

(() => {
  'use strict';
  if (window.top !== window.self && !/youtube|twitch|vimeo/.test(location.hostname)) {
    // Only run in frames that commonly host players; avoids ad iframes.
    if (!document.querySelector('video')) return;
  }

  const STORE_MS = 'loopcast.videoDelayMs';      // manual delay (used when the app is not reachable)
  const STORE_TRIM = 'loopcast.videoDelayTrim';  // your fine adjustment on top of the app's number
  const STORE_ON = 'loopcast.videoDelayOn';
  const MIN_MS = 0, MAX_MS = 5000, STEP_MS = 100, MAX_QUEUE_MS = 6000;
  const APP_PORTS = [5555, 5556, 5557, 5558, 5559, 5560];
  const POLL_MS = 2000;

  const load = (k, d) => { try { const v = localStorage.getItem(k); return v === null ? d : v; } catch { return d; } };
  const save = (k, v) => { try { localStorage.setItem(k, String(v)); } catch { /* private mode */ } };

  let manualMs = Math.min(MAX_MS, Math.max(MIN_MS, Number(load(STORE_MS, 1000)) || 0));
  let trimMs = Number(load(STORE_TRIM, 0)) || 0;
  let enabled = load(STORE_ON, '1') !== '0';
  let app = null;               // latest /lipsync.json from LoopCast, or null when unreachable
  let appPort = null;
  let delayMs = manualMs;       // what the overlay actually uses

  function recompute() {
    if (app && app.streaming) delayMs = Math.min(MAX_MS, Math.max(MIN_MS, app.delay_ms + trimMs));
    else delayMs = manualMs;
  }

  // ------------------------------------------------------------------ badge
  let badge, badgeTimer;
  function toast(text) {
    if (!badge) {
      badge = document.createElement('div');
      badge.id = 'loopcast-delay-badge';
      Object.assign(badge.style, {
        position: 'fixed', top: '16px', right: '16px', zIndex: 2147483647,
        padding: '8px 12px', borderRadius: '8px', font: '14px/1.2 system-ui, sans-serif',
        background: 'rgba(20,20,20,.85)', color: '#fff', pointerEvents: 'none',
        transition: 'opacity .3s', opacity: '0',
      });
      (document.body || document.documentElement).appendChild(badge);
    }
    badge.textContent = text;
    badge.style.opacity = '1';
    clearTimeout(badgeTimer);
    badgeTimer = setTimeout(() => { badge.style.opacity = '0'; }, 1800);
  }
  const fmt = () => {
    const base = `Video delay ${(delayMs / 1000).toFixed(1)} s`;
    const src = (app && app.streaming) ? ` (LoopCast ${(app.delay_ms / 1000).toFixed(1)}${trimMs ? (trimMs > 0 ? ' +' : ' ') + (trimMs / 1000).toFixed(1) : ''})` : ' (manual)';
    return base + src + (enabled ? '' : ' (off)');
  };

  // -------------------------------------------------- talk to the LoopCast app
  const canAsk = typeof GM_xmlhttpRequest === 'function';
  function askApp(port) {
    return new Promise(resolve => {
      if (!canAsk) return resolve(null);
      try {
        GM_xmlhttpRequest({
          method: 'GET', url: `http://127.0.0.1:${port}/lipsync.json`, timeout: 800,
          onload: r => { try { resolve(r.status === 200 ? JSON.parse(r.responseText) : null); } catch { resolve(null); } },
          onerror: () => resolve(null), ontimeout: () => resolve(null),
        });
      } catch { resolve(null); }
    });
  }
  async function pollApp() {
    let info = appPort ? await askApp(appPort) : null;
    if (!info) {
      appPort = null;
      for (const port of APP_PORTS) { info = await askApp(port); if (info) { appPort = port; break; } }
    }
    const was = app && app.streaming;
    app = info && info.app === 'LoopCast' ? info : null;
    const now = app && app.streaming;
    recompute();
    if (now && !was) { toast(`LoopCast streaming to ${app.speaker || 'Sonos'}: ${fmt()}`); if (enabled) scan(); }
    if (!now && was) toast('LoopCast stopped: picture back to normal');
    // While the app is not streaming, do not hold the picture back at all.
    for (const o of [...overlays.values()]) if (!now && app) o.destroy();
  }
  if (canAsk) { pollApp(); setInterval(pollApp, POLL_MS); }

  // ---------------------------------------------------------------- overlay
  class Overlay {
    constructor(video) {
      this.video = video;
      this.alive = true;
      this.queue = [];            // { t, bmp|null, seq }
      this.seq = 0;
      this.drawn = null;          // last drawn bitmap (kept for redraw on resize)
      this.canvas = document.createElement('canvas');
      this.canvas.className = 'loopcast-delay-canvas';
      Object.assign(this.canvas.style, {
        position: 'absolute', pointerEvents: 'none', background: 'transparent', left: '0', top: '0',
      });
      this.ctx = this.canvas.getContext('2d', { alpha: false, desynchronized: true });
      video.insertAdjacentElement('afterend', this.canvas);
      this.onLoadStart = () => this.flush();
      video.addEventListener('loadstart', this.onLoadStart);
      video.addEventListener('emptied', this.onLoadStart);
      this.useRVFC = typeof video.requestVideoFrameCallback === 'function';
      this.capture = this.capture.bind(this);
      this.render = this.render.bind(this);
      this.scheduleCapture();
      requestAnimationFrame(this.render);
    }

    targetSize() {
      const r = this.video.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const w = Math.max(1, Math.min(this.video.videoWidth || 1, Math.round(r.width * dpr)));
      const h = Math.max(1, Math.min(this.video.videoHeight || 1, Math.round(r.height * dpr)));
      return { w, h, r };
    }

    scheduleCapture() {
      if (!this.alive) return;
      if (this.useRVFC) this.video.requestVideoFrameCallback(this.capture);
      else requestAnimationFrame(() => { if (!this.video.paused) this.capture(performance.now()); this.scheduleCapture(); });
    }

    capture(now) {
      if (!this.alive) return;
      if (this.useRVFC) this.scheduleCapture();
      const v = this.video;
      if (v.readyState < 2 || v.videoWidth === 0) return;
      const { w, h } = this.targetSize();
      const entry = { t: performance.now(), bmp: null, seq: this.seq++ };
      this.queue.push(entry);
      // Drop anything older than the queue cap (pathological delay or stalled render).
      while (this.queue.length > 2 && this.queue[0].t < entry.t - MAX_QUEUE_MS) {
        const old = this.queue.shift(); if (old.bmp) old.bmp.close();
      }
      createImageBitmap(v, { resizeWidth: w, resizeHeight: h, resizeQuality: 'low' })
        .then(bmp => { if (this.alive && this.queue.includes(entry)) entry.bmp = bmp; else bmp.close(); })
        .catch(() => { this.tainted(); });
    }

    tainted() {
      // DRM / cross-origin video: cannot be read. Give up on this element quietly.
      if (!this.alive) return;
      this.destroy();
      taintedVideos.add(this.video);
    }

    render() {
      if (!this.alive) return;
      requestAnimationFrame(this.render);
      const { w, h, r } = this.targetSize();
      // Keep the canvas glued to the video's on-screen box.
      const op = this.canvas.offsetParent;
      const base = op ? op.getBoundingClientRect() : { left: 0, top: 0 };
      const cl = op ? op.clientLeft : 0, ct = op ? op.clientTop : 0;
      const sl = op ? op.scrollLeft : 0, st = op ? op.scrollTop : 0;
      const left = r.left - base.left - cl + sl, top = r.top - base.top - ct + st;
      const s = this.canvas.style;
      if (s.left !== `${left}px`) s.left = `${left}px`;
      if (s.top !== `${top}px`) s.top = `${top}px`;
      if (s.width !== `${r.width}px`) s.width = `${r.width}px`;
      if (s.height !== `${r.height}px`) s.height = `${r.height}px`;
      if (this.canvas.width !== w || this.canvas.height !== h) {
        this.canvas.width = w; this.canvas.height = h;
        if (this.drawn) this.ctx.drawImage(this.drawn, 0, 0, w, h);
      }
      const target = performance.now() - delayMs;
      let idx = -1;
      for (let i = 0; i < this.queue.length; i++) { if (this.queue[i].t <= target) idx = i; else break; }
      if (idx < 0) return;
      // Newest due frame whose bitmap is ready (bitmaps resolve async).
      let pick = -1;
      for (let i = idx; i >= 0; i--) { if (this.queue[i].bmp) { pick = i; break; } }
      if (pick < 0) return;
      const e = this.queue[pick];
      this.ctx.drawImage(e.bmp, 0, 0, w, h);
      if (this.drawn && this.drawn !== e.bmp) this.drawn.close();
      this.drawn = e.bmp;
      for (let i = 0; i < pick; i++) { const o = this.queue[i]; if (o.bmp && o.bmp !== this.drawn) o.bmp.close(); }
      this.queue.splice(0, pick + 1);
    }

    flush() {
      for (const e of this.queue) if (e.bmp && e.bmp !== this.drawn) e.bmp.close();
      this.queue.length = 0;
    }

    destroy() {
      this.alive = false;
      this.flush();
      if (this.drawn) { this.drawn.close(); this.drawn = null; }
      this.video.removeEventListener('loadstart', this.onLoadStart);
      this.video.removeEventListener('emptied', this.onLoadStart);
      this.canvas.remove();
      overlays.delete(this.video);
    }
  }

  // ------------------------------------------------------------- management
  const overlays = new Map();
  const taintedVideos = new WeakSet();

  function consider(video) {
    if (!enabled || overlays.has(video) || taintedVideos.has(video)) return;
    if (app && !app.streaming) return;        // LoopCast idle: no delay needed
    if (video.readyState < 2 || video.videoWidth < 64 || video.paused) return;
    if (!video.isConnected) return;
    overlays.set(video, new Overlay(video));
  }

  function hook(video) {
    if (!video.__loopcastHooked) {
      video.__loopcastHooked = true;
      video.addEventListener('playing', () => consider(video));
    }
    consider(video);   // also re-attaches after a disable/enable toggle
  }

  function scan(root = document) {
    root.querySelectorAll('video').forEach(hook);
  }

  function setEnabled(on) {
    enabled = on;
    save(STORE_ON, on ? '1' : '0');
    if (!on) for (const o of [...overlays.values()]) o.destroy();
    else scan();
  }

  new MutationObserver(muts => {
    for (const m of muts) {
      for (const n of m.addedNodes) {
        if (n.nodeType !== 1) continue;
        if (n.tagName === 'VIDEO') hook(n); else if (n.querySelectorAll) scan(n);
      }
      for (const n of m.removedNodes) {
        if (n.nodeType !== 1) continue;
        const vids = n.tagName === 'VIDEO' ? [n] : (n.querySelectorAll ? [...n.querySelectorAll('video')] : []);
        for (const v of vids) { const o = overlays.get(v); if (o && !v.isConnected) o.destroy(); }
      }
    }
  }).observe(document.documentElement, { childList: true, subtree: true });
  scan();

  // ---------------------------------------------------------------- hotkeys
  window.addEventListener('keydown', ev => {
    if (!(ev.ctrlKey && ev.shiftKey) || ev.altKey || ev.metaKey) return;
    const k = ev.key;
    if (k === 'ArrowUp' || k === 'ArrowDown') {
      const d = k === 'ArrowUp' ? STEP_MS : -STEP_MS;
      if (app && app.streaming) { trimMs += d; save(STORE_TRIM, trimMs); }
      else { manualMs = Math.min(MAX_MS, Math.max(MIN_MS, manualMs + d)); save(STORE_MS, manualMs); }
      recompute();
      if (!enabled) setEnabled(true);
      toast(fmt());
    } else if (k === 'D' || k === 'd') {
      setEnabled(!enabled);
      toast(fmt());
    } else return;
    ev.preventDefault(); ev.stopPropagation();
  }, true);

  // Expose a tiny API for tests and consoles: window.loopcastVideoDelay
  window.loopcastVideoDelay = {
    get delayMs() { return delayMs; },
    set delayMs(v) { manualMs = Math.min(MAX_MS, Math.max(MIN_MS, Number(v) || 0)); save(STORE_MS, manualMs); app = null; recompute(); },
    get app() { return app; },
    get trimMs() { return trimMs; },
    get enabled() { return enabled; },
    set enabled(v) { setEnabled(!!v); },
    get overlays() { return overlays.size; },
    rescan: scan,
  };
})();
