# Beamos brand pack

This directory is the Beamos brand pack. The brand rules are in `BRAND_GUIDELINES.md`.

The files directly in `svg/`, `png/`, `favicon/` and `tokens/` are the originals. Do not edit them. They stay unchanged.

The files below are derived from the originals. Some are used by the app.

## Derived files

| File | Made from | Why |
| --- | --- | --- |
| `derived/beamos-logo-dark.svg` | `svg/beamos-logo-dark.svg` | The word BEAMOS is now an outlined shape, not live text. Live text uses the font on the reader's machine. Where Montserrat is missing, the browser picks another font. The outlined shape always looks the same. |
| `derived/beamos-logo-dark-bg-transparent.svg` | `svg/beamos-logo-dark-bg-transparent.svg` | Same outlining as above. |
| `derived/beamos-logo-light-bg.svg` | `svg/beamos-logo-light-bg.svg` | Same outlining as above. |
| `derived/beamos-logo-dark-512.png` | `derived/beamos-logo-dark.svg` | Opaque 512 by 512 PNG. The original `png/beamos-logo-dark-*.png` files show the fallback font, so use these instead. |
| `derived/beamos-logo-dark-1024.png` | `derived/beamos-logo-dark.svg` | Opaque 1024 by 1024 PNG. Same reason as above. |
| `web/beamos_web/static/apple-touch-icon.png` | `svg/beamos-icon-app-dark.svg` with the corner radius removed | 180 by 180, RGB, no alpha. iOS applies its own rounded mask, so a transparent corner shows as black. The square full-bleed background (`#0B0E15`) avoids that. The original `favicon/apple-touch-icon.png` has transparent corners. |
| `web/beamos_web/static/montserrat.woff2` | Montserrat variable font, see below | Subset of Montserrat, weights 700 to 800. |
| `web/beamos_web/static/inter.woff2` | Inter variable font, see below | Subset of Inter, weights 400 to 600. |
| `web/beamos_web/static/montserrat-OFL.txt`, `web/beamos_web/static/inter-OFL.txt` | Upstream licence files, copied unchanged | Licence for the two font subsets. |
| `web/beamos_web/static/favicon.ico` | `favicon/favicon.ico` | Copied byte for byte. Contains 16, 32 and 48 pixel sizes. |
| `web/beamos_web/static/android-chrome-192x192.png`, `web/beamos_web/static/android-chrome-512x512.png` | `favicon/` of the same names | Copied byte for byte. |
| `web/beamos_web/static/beamos-icon-top.svg` | `svg/beamos-icon-top.svg` | Copied byte for byte. |
| `desktop/app/icons/tray-template.png` | The shapes of `svg/beamos-icon-top.svg`, all in black, without the background | 44 by 44, transparent, with the viewBox `40 20 471 471`. macOS uses only its shape for the menu bar icon and chooses the colour. |
| `firetv/res/mipmap-xhdpi/icon.png` | `svg/beamos-icon-app-dark.svg` with the corner radius removed | 160 by 160, no transparency. |
| `firetv/res/drawable-xhdpi/banner.png` | The mark and the word of `derived/beamos-logo-dark-bg-transparent.svg`, side by side on `#0B0E15` | 320 by 180, the size that Android TV asks for. |

## Fonts

Both fonts come from the google/fonts repository. Both are under the SIL Open Font License 1.1. The licence files sit beside the fonts.

### Montserrat

- Source: https://raw.githubusercontent.com/google/fonts/main/ofl/montserrat/Montserrat%5Bwght%5D.ttf
- Version (name ID 5): `Version 9.000`
- Source sha256: `0f7b311b2f3279e4eef9b2f968bcdbab6e28f4daeb1f049f4f278a902bcd82f7`
- Axis kept: `wght` 700 to 800 (the subset is fixed to this range)
- Licence source: https://raw.githubusercontent.com/google/fonts/main/ofl/montserrat/OFL.txt (sha256 `8b7141c03fa4f8d44e6345d5d4931709290f0f67875e452e95ac1fd3a027802e`)

### Inter

- Source: https://raw.githubusercontent.com/google/fonts/main/ofl/inter/Inter%5Bopsz,wght%5D.ttf
- Version (name ID 5): `Version 4.001;git-66647c0bb`
- Source sha256: `29160a80ff49ddcab2c97711247e08b1fab27a484a329ce8b813d820dc559031`
- Axes kept: `opsz` fixed at 14, `wght` 400 to 600
- Licence source: https://raw.githubusercontent.com/google/fonts/main/ofl/inter/OFL.txt (sha256 `5b9321a4298cfeb6b34354164a1c3afc3db114569984c502b9b35d988fd58c57`)

### Rebuild

Install the tools once: `pip install fonttools brotli`.

Download the two `.ttf` files and the two `OFL.txt` files from the URLs above. Then run these two steps in the same folder.

Step 1 limits the variable axes. Step 2 subsets the glyphs and writes WOFF2.

```sh
fonttools varLib.instancer "Montserrat[wght].ttf" wght=700:800 -o montserrat-wght700-800.ttf
fonttools varLib.instancer "Inter[opsz,wght].ttf" opsz=14 wght=400:600 -o inter-opsz14-wght400-600.ttf

UNI="U+0020-007E,U+00A0-017F,U+0192,U+0218-021B,U+02C6,U+02DA,U+02DC,U+1E9E,U+2010-2015,U+2018-201E,U+2020-2022,U+2026,U+2030,U+2039,U+203A,U+20AC,U+2122,U+2190-2193,U+2212,U+2215,U+00D7"
FEAT="kern,mark,mkmk,ccmp,locl,calt,tnum,liga"
pyftsubset montserrat-wght700-800.ttf --flavor=woff2 --layout-features="$FEAT" --unicodes="$UNI" --output-file=montserrat.woff2
pyftsubset inter-opsz14-wght400-600.ttf --flavor=woff2 --layout-features="$FEAT" --unicodes="$UNI" --output-file=inter.woff2
```

Check the result: the `fvar` table of each `.woff2` should show the axis ranges above. Inter should list the `tnum` feature.

## Rules for the derived logos

The outlined wordmark is drawn at Montserrat ExtraBold (weight 800) at font size 68, with 8 units of letter spacing after each letter. The wordmark was shaped with kerning on (HarfBuzz) from the static wght 800 instance. It is centred on x = 256 with its baseline at y = 446. Each file's `<svg>` element has `role="img"` and `aria-label="Beamos"`.
