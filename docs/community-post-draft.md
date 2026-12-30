# Draft: Sonos Community post (for Mike's approval, not posted)

**Title:** LoopCast: play your Windows PC's audio on Sonos over WiFi, free and open source

I wanted to play whatever my laptop was playing (YouTube, mostly) on my Sonos Ray, and the Ray has no Bluetooth or line-in. So I built a small Windows app that does it over WiFi using the same local control that the desktop controller used to use, and I'm sharing it in case it helps someone else.

**What it does**
- Captures whatever Windows is playing and streams it to any Sonos speaker on your network. No cable, no Bluetooth, no extra hardware.
- About a second of delay in its low-delay mode (you pick the buffer, 0.3 to 3 s, bigger survives WiFi hiccups), or a sturdier mode at about 5 s.
- Undoes the Windows volume setting, so the speaker always gets full-quality audio.
- Includes a small browser add-on that holds the video picture back to match, so YouTube stays in lip sync.
- Single exe, nothing to install, MIT licensed. Source and download: https://github.com/mgcolby/LoopCast

**What it does not do**
- It is not Bluetooth and it cannot do zero delay; the Sonos always buffers a little.
- Windows only for now. The capture layer is Windows-specific; the rest is portable Python if anyone wants to do a Mac port.
- Not affiliated with Sonos in any way.

Tested on Ray, Beam and Five on S2. It should work on S1 too but I have not tried it. Feedback and bug reports welcome on GitHub.
