# astrbot_plugin_osu_preview

AstrBot plugin for rendering osu! beatmap previews through the separate
[`osu-preview-renderer`](https://github.com/ZHAO20060708/osu-preview-renderer)
container. The plugin repository contains no osu! client source, beatmaps,
music, videos or third-party skin archives.

## Features

- Beatmap ID, BeatmapSet ID, osu! URL and quoted `.osz` input.
- Star-sorted difficulty lists and numeric selection for quoted archives.
- Nearest-star selection with `sr=4.5`.
- osu!standard, taiko, catch and mania.
- EZ, HR, HD, FL, DT and HT; adjustable DT/HT rates.
- 720p/1080p, 30/60 fps and mania scroll speed.
- `clip`, `start`/`duration` and automatic high-density clips.
- Persistent render cache, serial render queue, status and cancellation.

## Requirements

- A current AstrBot installation.
- The renderer container on the same private container network.
- A shared beatmap directory as shown in `compose.example.yml`.
- Optional NVIDIA CDI support for GPU rendering; CPU fallback is available.

## Installation

Clone this repository into AstrBot's plugin directory:

```bash
cd /path/to/AstrBot/data/plugins
git clone https://github.com/ZHAO20060708/astrbot_plugin_osu_preview.git
```

Add the renderer service from `compose.example.yml`, then recreate or restart
AstrBot. The default internal endpoints are:

```text
OSU_PREVIEW_API_URL=http://osu-previewer:3000/api/record_sync
OSU_PREVIEW_STATUS_URL=http://osu-previewer:3000/api/status
```

Do not expose port 3000 to the internet. The renderer API is designed for a
private Compose network and does not implement authentication.

## Usage

```text
/preview 123456
/preview 123456 mania speed=28 HD,DT=1.25
/preview 123456 sr=4.5 clip=30
/preview 123456 start=01:00 duration=30
/preview 123456 chorus
/preview status
/preview cancel
```

Reply to a QQ message containing an `.osz`:

```text
/preview list
/preview 2 mania speed=30
```

Use `/preview help` for the complete parameter reference.

## Skins

Every ruleset uses lazer's built-in Argon skin by default. No third-party skin
is bundled or downloaded.

To use your own skin:

1. Put the legally obtained `.osk` in the host `custom-skins/` directory.
2. Mount it read-only at `/custom-skins` in the renderer container.
3. In AstrBot's plugin configuration, set `default_skin` to a distinctive part
   of the skin's internal name.
4. Render once. The renderer imports a temporary copy into its persistent lazer
   database and records its checksum to avoid duplicate imports; the mounted
   archive remains unchanged.

An unavailable skin falls back to Argon. Imported skin names and failures are
shown in `podman logs osu-previewer`.

## Persistent files

The plugin stores downloaded/quoted beatmaps, cached videos and difficulty
metadata under:

```text
/AstrBot/data/plugin_data/astrbot_plugin_osu_preview/
```

These runtime files are excluded from Git. Cache retention and maximum size can
be changed in the AstrBot plugin configuration.

## Licence and project status

The plugin code is MIT licensed. The renderer has separate third-party notices
for osu!lazer and its resources. This is an unofficial community project and is
not affiliated with or endorsed by ppy or AstrBot.
