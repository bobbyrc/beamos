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
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
  for (const [name, text] of [['starting', 'Starting stream'], ['reconnecting', 'Reconnecting…']]) {
    for (const [level, beam] of [['dim', 0.3], ['lit', 1]]) {
      await page.goto(`file://${process.cwd()}/screen.html?text=${encodeURIComponent(text)}&beam=${beam}`);
      await page.evaluate(() => document.fonts.ready);
      await page.screenshot({ path: `${process.argv[2]}/${name}-${level}.png` });
    }
  }
  await browser.close();
})();
JS

# The bar's pulse takes 3.84 s, which is two segments. 1.92 s is exactly 48 video frames and 90 AAC frames, so the
# loop has no gap. Three loops are encoded and the middle one is kept: the first and last carry the encoder's edges.
for name in starting reconnecting; do
  podman run --rm -v "$work:/w" -w /w "$FFMPEG" -hide_banner -loglevel error -y \
    -loop 1 -framerate 25 -i $name-dim.png -loop 1 -framerate 25 -i $name-lit.png -f lavfi -i anullsrc=r=48000:cl=stereo -t 11.52 \
    -filter_complex "[0]format=gbrp[a];[1]format=gbrp[b];[a][b]blend=all_expr='A+(B-A)*(0.5-0.5*cos(2*PI*T/3.84))',scale=out_color_matrix=bt709:out_range=tv,format=yuv420p[v]" \
    -map '[v]' -map 2:a \
    -c:v libx264 -profile:v main -level 4.0 -preset veryslow -tune stillimage -crf 20 -bf 0 -refs 1 -g 48 -keyint_min 48 -sc_threshold 0 -x264-params aud=1 \
    -color_primaries bt709 -color_trc bt709 -colorspace bt709 \
    -c:a aac -profile:a aac_low -b:a 32k -ar 48000 -ac 2 \
    -f hls -hls_time 1.92 -hls_list_size 0 -hls_flags independent_segments -hls_segment_filename "$name-%d.ts" $name.m3u8
  cp "$work/$name-2.ts" $name-0.ts
  cp "$work/$name-3.ts" $name-1.ts
done
