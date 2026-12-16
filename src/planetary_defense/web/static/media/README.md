# Background video for the dashboard

Put these files here (exact names). Any of them may be missing: without the video the dashboard keeps the
CSS starfield, and without the poster it shows nothing extra.

| File | What | Guidance |
|---|---|---|
| `space.webm` | the loop (VP9/AV1) | first choice for Chrome, Firefox, Edge |
| `space.mp4` | the same loop (H.264) | needed for Safari; add at least this one |
| `space-poster.jpg` | one frame of it | shown while the video loads, and instead of it for viewers who prefer reduced motion or save data |

* 10-20 s, seamless loop, no audio track, at most 1920x1080, 2-6 MB per file. It plays muted, so sound is wasted.
* Dark footage works best: the glass panels sit on top. The page adds a dark shade over it.
* Check the licence: NASA media (e.g. svs.gsfc.nasa.gov) is generally public domain, but each item says so;
  credit NASA in the README if you use it.

Converting with ffmpeg (from any source clip):

```bash
ffmpeg -i input.mov -an -vf "scale=1920:-2,fps=30" -c:v libx264 -crf 26 -preset slow -pix_fmt yuv420p -movflags +faststart space.mp4
ffmpeg -i input.mov -an -vf "scale=1920:-2,fps=30" -c:v libvpx-vp9 -crf 36 -b:v 0 -row-mt 1 space.webm
ffmpeg -i space.mp4 -frames:v 1 -q:v 3 space-poster.jpg
```

**Here now:** `space.mp4` (30 s loop, 1280x720, H.264 at about 1.1 Mbit/s with fast start, 4 MB) and
`space-poster.jpg` (its exact first frame, so the switch from the still to the video doesn't jump). No `space.webm`:
Chrome, Firefox and Safari all play the MP4. They were re-encoded from the original 9 MB file with macOS's
AVFoundation (the ffmpeg commands above give the same result).

The server sends these files with `Cache-Control: public, max-age=86400`: after replacing one, browsers pick it
up within a day (or at once after a hard reload).
