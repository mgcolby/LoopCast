# LoopCast

Play whatever your Windows laptop is playing on your Sonos speakers, over WiFi,
with about a second of delay. (Formerly SonosCast.)

Sonos Ray, Beam, Arc, Five and One have no Bluetooth receiver, so Bluetooth
can't do this. LoopCast does what Sonos actually supports: it captures the
laptop's default audio output, serves it as an audio stream on your home
network, and tells the speaker to tune in.

![LoopCast window: Speaker, Format, Buffer, Volume, Start streaming](docs/screenshot.png)

## Download

Grab `LoopCast.zip` from the
[latest release](https://github.com/mgcolby/LoopCast/releases/latest),
unzip, double-click `LoopCast.exe`. Windows 10/11, no install, no Python.

Two one-time Windows prompts on first run:

- **SmartScreen** "unknown publisher": choose "More info", then "Run anyway".
  The exe is unsigned; build it yourself from source if you prefer.
- **Windows Defender Firewall** "allow this app to communicate": tick
  **Private networks** and click **Allow access**. The speaker fetches the
  audio *from* the laptop, so if this is blocked the Sonos never connects and
  the status sits on TRANSITIONING forever. Clicked Cancel by mistake? Windows
  Security > Firewall & network protection > Allow an app through firewall >
  tick LoopCast for Private.

## Use

1. Pick a speaker from the dropdown (Rescan if one is missing).
2. Tick the group box if every speaker grouped with it should play too.
3. Leave Format on **Low delay (WAV)** and Buffer on **1 s**. Press
   **Start streaming**. Sound starts in about a second.
4. The Volume slider controls the Sonos volume.
5. **Stop streaming** or closing the window stops the speaker.

## Delay and dropouts

The laptop side adds under 100 ms. The delay you hear is audio sitting in the
Sonos player's buffer, and you choose how much:

| Format | Buffer setting | Delay you hear | Use when |
| --- | --- | --- | --- |
| Low delay (WAV) | 0.3 to 3 s, default 1 s | = the buffer | Default. The buffer is your cushion against WiFi hiccups: 1 s survives a 1 s hiccup. |
| Robust (MP3) | fixed by Sonos | ~5 s | WAV breaks up even at 3 s, or a weak/busy WiFi. |

Breaking up? Stop, raise Buffer one step, Start. If the speaker stops on its
own, LoopCast restarts the stream automatically.

### Grouped speakers

In a Sonos group one speaker is the leader: it is the only one that pulls the
stream, and it re-sends a copy to every other member over WiFi. The leader is
whichever speaker you started the group from in the Sonos app. If that happens
to be the speaker with the weakest WiFi, the whole group breaks up while a
single speaker would have been fine.

With "Let the best-connected speaker lead the group" checked (the default),
LoopCast measures every member's link when you press Start and, if the current
leader is clearly the worst, rebuilds the group so the strongest speaker leads.
Ties and small differences keep your grouping as it is. The measurement and the
choice are written to loopcast.log. The Robust (MP3) format also helps groups:
each member receives a fifth of the data of WAV.

## Sound quality

The WAV path is lossless: the Sonos receives exactly the 48 kHz 16-bit mix
that Windows produces. Two things outside the app decide how good that mix is:

- **Windows volume.** Windows applies the master volume *before* the point
  where the audio is captured, so a slider at 50 % hands the app a signal
  10 dB down and you end up turning the Sonos way up to compensate. LoopCast
  now captures in floating point and multiplies the exact cut back out (it
  reads the dB figure Windows reports for the device), so the Sonos always gets
  full-scale audio wherever the Windows slider sits. The status line shows the
  compensation. Muting Windows normally leaves the stream intact (see below).
  Use the Sonos volume as your volume control.
- **The source.** YouTube audio is 128 to 160 kbps compressed. The Sonos app
  playing Spotify, Apple Music or a lossless library will sound better than any
  YouTube stream, and nothing downstream can put back what the encoder removed.
  For critical listening, prefer the music service's own Sonos integration.

Smaller things: turn off any "audio enhancements" Windows offers for the
output device you stream from (Settings, Sound, device properties), because the
capture includes them, and they are tuned for laptop speakers, not a Sonos.
The Sonos app's EQ and Loudness toggle for the speaker apply to this stream
like any other. The Robust (MP3) path runs at 320 kbps, high-quality encoder.

## Equalizer

Press **Equalizer** for a 10-band graphic EQ (31 Hz to 16 kHz, plus or minus
12 dB) that is applied to the stream before it leaves the laptop, so it works
on every speaker and both formats, and on top of whatever the Sonos app's own
Bass/Treble/Loudness are doing. Presets for bass, treble, quiet listening,
voice, and taming harsh video audio; drag any slider to go custom. Changes
apply live and are remembered, together with your last speaker, format and
buffer, in `loopcast-settings.json` next to the exe.

![Equalizer window](docs/equalizer.png)

Under the hood it is an original design: the slider curve becomes a smooth
magnitude response, the response is trimmed so its peak sits at 0 dB (boosts
can never clip, the trim is shown in the window), and a windowed linear-phase
FIR is built from it and run with FFT overlap-add. Measured on test tones, each
band lands within 1 dB of its slider with no leakage two octaves away, at about
1 % of one CPU core, adding 85 ms to the delay. `extras/test/test_eq.py` is
that measurement.

## Lip sync for video

The Sonos is always a buffer's worth behind, and nothing can send audio before
the laptop plays it. The fix is to hold the picture back by the same amount,
so the sound leads the video on the laptop. Two ways:

- **Browser video (YouTube, Twitch, most sites):** install the
  [lip-sync userscript](extras/video-delay.user.js) once (run
  `extras/install-lipsync.bat`, or add it to Tampermonkey / Violentmonkey
  yourself). From then on it is automatic: whenever LoopCast is streaming, the
  script asks the app how far behind the speaker is (the app measures it at the
  moment the speaker starts playing, plus the EQ's 85 ms) and holds the video
  picture back by exactly that much. Stop streaming and the picture goes back
  to normal. A small badge shows the number. If your eye disagrees,
  **Ctrl+Shift+Up / Down** trims in 0.1 s steps and the trim is remembered;
  **Ctrl+Shift+D** turns it off. Limits: protected video (Netflix, Prime,
  Disney+) can't be read into a canvas, so it leaves those alone; use the
  site's own fullscreen button, not the browser's.
- **Local files:** VLC (J / K keys) and mpv (`--audio-delay=-1.0`) run the
  audio ahead of the picture by a chosen amount.

Turn the laptop's own speakers down: they will be a second ahead of the
picture.

## Things to know

- Laptop and Sonos must be on the same network. A VPN on the laptop is fine.
- The laptop's own speakers keep playing too. **Mute Windows**: measured on an
  HDMI output, muting leaves the captured stream intact, so the laptop goes
  quiet and the Sonos keeps playing at full level. A few drivers mute before
  the capture point; if the Sonos goes quiet when you mute, use a low volume
  instead (the app compensates for it).
- Silence on the Sonos almost always means silence from the source: a muted
  browser tab keeps an "active" audio session while sending nothing.
- It follows the laptop's *default* output device at the moment you press
  Start. Switch devices in Windows, then Stop and Start again.
- Two copies on one network each pick their own port automatically.
- `loopcast.log` next to the exe records every status and speaker state
  change. Read it first when something misbehaves.

## How it works

```
WASAPI loopback (default output)  ->  pacer (exactly real time, silence when idle)
   ->  WAV header + PCM, or MP3 (LAME)  ->  HTTP server on the laptop (port 5555+)
   ->  Sonos AVTransport.SetAVTransportURI + Play (via SoCo)  ->  speaker pulls the stream
```

Things learned the hard way, all measured on Sonos Rays and baked into the code:

- **Windows delivers no loopback audio while nothing is playing.** The pacer
  synthesises silence on a wall clock so the stream is always exactly real
  time. Under-delivering by even 25 % makes the Sonos starve and rebuffer.
- **Sonos buffers by stream type.** A plain `http://` WAV "file" starts in
  ~0.5 s with ~0.3 s buffered. An `x-rincon-mp3radio://` stream holds ~5 s and
  gates on both wall time and bytes. MP3 over plain `http://` still gets the
  5 s treatment.
- **Prefilling silence sets the cushion.** For WAV, N seconds of silence sent
  on connect makes the Sonos hold exactly N seconds, and it stays inside the
  speaker rather than piling up on the laptop. For MP3 radio, a 2 s prefill
  cuts the start wait from 5.5 s to 3 s without changing the delay.
- **Bind strictly.** Windows lets two processes bind the same port with
  `SO_REUSEADDR` and silently splits connections between them.

## Run or build from source

Python 3.11+ on Windows.

```
py -3.11 -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python loopcast.py                            # GUI
.venv\Scripts\python loopcast.py --selftest Kitchen wav     # 10 s headless probe against a speaker
set LOOPCAST_DEBUG=1                                         # log every HTTP connection
build.bat                                                     # PyInstaller -> dist\LoopCast.exe + dist\LoopCast.zip
```

The self-test prints how many seconds of audio the speaker had pulled when it
reported PLAYING, which is the delay you'll hear, then a per-second timeline of
sent versus expected audio.

The userscript has an automated check that plays a time-coded synthetic video
in a real Chromium (Edge or Chrome if installed, else Playwright's bundled
build) and verifies alignment, stacking, delay accuracy and the hotkeys:

```
.venv\Scripts\pip install playwright
.venv\Scripts\python extras	est	est_video_delay.py
```

## Contributing

Issues and pull requests welcome. Useful things to add: a macOS or Linux
capture backend (everything but `AudioBroadcaster._capture_loop` is portable),
a tray icon, FLAC for lower bandwidth at low delay.

## License

MIT, see `LICENSE`. Third-party packages and their licenses are listed in
`THIRD_PARTY_NOTICES.md`. Sonos is a trademark of Sonos, Inc.; this project is
not affiliated with Sonos.
