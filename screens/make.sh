#!/bin/bash
# Makes the clips in this folder again. Needs Podman, `npm ci` and `npx playwright install chromium`.
# On a Mac the repository must be in a folder the Podman machine shares, such as your home folder.
set -euo pipefail
cd "$(dirname "$0")"
FFMPEG=docker.io/linuxserver/ffmpeg@sha256:932a58c1fb782fdb7fdff9bfb4782c6fafe9ce44a52c83261ca8393905c37d2f
work=$(mktemp -d "$PWD/.make.XXXXXX")
trap 'rm -r "$work"' EXIT

node - "$work" <<'JS'
const { chromium } = require('playwright');
const { readFileSync } = require('node:fs');
const { pathToFileURL } = require('node:url');
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
  await page.goto(pathToFileURL('screen.html').href);
  await page.evaluate(svg => { document.getElementById('logo').innerHTML = svg; }, readFileSync('../brand/derived/beamos-logo-dark-bg-transparent.svg', 'utf8'));
  for (const [name, text] of [['starting', 'Starting stream'], ['reconnecting', 'Reconnecting…']]) {
    await page.evaluate(async t => { document.querySelector('p').textContent = t; await document.fonts.load('700 76px Montserrat'); }, text);
    for (let frame = 0; frame < 48; frame++) {
      await page.evaluate(u => draw(u), frame / 48);
      await page.screenshot({ path: `${process.argv[2]}/${name}-${String(frame).padStart(2, '0')}.png` });
    }
  }
  await browser.close();
})();
JS

# A loop is 1.92 s: exactly 48 video frames and 90 AAC frames, so it repeats with no gap. The fade in is a whole loop too.
# The fade out is 0.64 s: 16 video and 30 AAC frames, from the loop's first frame to black.
# Each clip is encoded between two others and cut out at key frames, because the ends carry the encoder's edges.
encode() { # screen, clip, key frame after the clip, fade (before the conversion, which would tint the dark background)
  podman run --rm -v "$work:/w" -w /w "$FFMPEG" -hide_banner -loglevel error -y \
    -stream_loop 2 -framerate 25 -i "$1-%02d.png" -f lavfi -i anullsrc=r=48000:cl=stereo -t 5.76 \
    -vf "$4scale=out_color_matrix=bt709:out_range=tv,format=yuv420p" \
    -c:v libx264 -profile:v main -level 4.0 -preset veryslow -tune animation -crf 20 -bf 0 -refs 1 -g 48 -keyint_min 1 -force_key_frames "1.92,$3" -sc_threshold 0 -x264-params aud=1 \
    -color_primaries bt709 -color_trc bt709 -colorspace bt709 \
    -c:a aac -profile:a aac_low -b:a 32k -ar 48000 -ac 2 \
    -f hls -hls_time 0.1 -hls_list_size 0 -hls_flags independent_segments -hls_segment_filename "$2-%d.ts" "$2.m3u8"
  cp "$work/$2-1.ts" "$2.ts"
}
for name in starting reconnecting; do
  encode $name $name 3.84 ''
  encode $name $name-in 3.84 fade=in:st=1.92:d=0.36,
  encode $name $name-out 2.56 fade=out:st=1.92:d=0.6,
done
