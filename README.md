# WaveChat Server

[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

The server half of [WaveChat](https://github.com/CodeW4VE/WaveChat): pictures and
GIFs in the Minecraft chat, screenshots sent from the game, private messages
that follow players between servers, custom emotes and, optionally, music.

Discord is optional. Uploads, private messages, emotes and music work without
it; only the chat bridge needs a bot.

[Guide](https://docs.w4ve.xyz/guide/wavechat/run-your-own.html) · [Discord](https://discord.gg/keyy8As)

## Installation

You need a machine you control (a VPS or a dedicated server) and
[w4ve](https://github.com/CodeW4VE/w4ve). Shared hosts like Aternos or
Shockbyte cannot run this.

```sh
w4ve install wavechat-server        # or the path of a .w4ve you have
```

It asks for its settings during the installation. Then:

```sh
w4ve http nginx | sudo tee /etc/nginx/snippets/wavechat.conf >/dev/null
# in the server { } of your https address, add:  include snippets/wavechat.conf;
sudo nginx -t && sudo systemctl reload nginx
w4ve run
```

With Caddy, `w4ve http caddy` writes the whole site block.

The installer asks for:

| It asks | Why |
|---|---|
| **Public address** | where your players' clients fetch from. Needs a DNS record pointing at this machine |
| Only whitelisted players | on by default: a real Minecraft account **and** being on your whitelist |
| Music | **off** by default: it needs yt-dlp and ffmpeg and a cache measured in gigabytes |
| Discord bot token | optional. Without it there is simply no bridge |

With the token, it lists your Discord servers, channels and roles by name, so
there are no ids to copy.

### Python packages

w4ve offers to prepare the hub's own Python environment during the
configuration. To do it later, run `w4ve prepare wavechat-hub`.

### How players find it

**Either** a DNS record, which installs nothing on the Minecraft server:

```
_wavechat.play.example.com.   TXT   "hub=https://chat.example.com"
```

**Or** the same WaveChat jar in that server's `mods/`, with one line in the
`config/wavechat/wavechat-server.json` it writes on first boot:

```json
"hub": "https://chat.example.com"
```

Either one is enough. The DNS record installs less; the jar is for when the
name is not yours to change, which is a bare IP or a host that owns the domain.
Anybody with neither can still type `/wc hub https://chat.example.com` once.

### When something is wrong

`w4ve doctor` first: it checks the Python packages against the interpreter the
service will really use, whether the settings have been answered, whether the
disk is inside its ceiling, and whether the routes made it into a web server.

Then `https://your-address/health`, which says what the hub itself thinks is
wrong, in words, and keeps answering while it is wrong.

## Changing settings

Everything lives in your `w4ve.toml`, with the help text written above each
line as a comment. Open it and edit it, with the server running:

```toml
[settings.wavechat-server]
# Music jams
# Listening together. Each player fetches the song on their own computer,
# so this machine only passes a few bytes around and keeps no songs.
music = true
# Keep songs on this server
# A fallback for players whose computer cannot fetch a song. Off by default
# on purpose: it needs yt-dlp and ffmpeg here, and a cache measured in
# gigabytes. Jams work without it.
music_cache = false
```

Or from the command line:

```sh
w4ve configure wavechat-server            # only what is missing
w4ve configure wavechat-server --all      # go through everything again
w4ve configure wavechat-server --show     # what is set (never prints secrets)
w4ve configure wavechat-server --set music_cache=yes
```

The Discord token is **not** in that file. It lives in `w4ve/secrets.json`,
mode 600, and nothing else ever writes it anywhere.

## Disk usage

```sh
w4ve storage             # how full each one is
w4ve storage --purge     # make room now
```

| Folder | Ceiling | Rule |
|---|---|---|
| `w4ve/storage/wavechat/media` | 1 GB | deleted after 7 days |
| `w4ve/storage/wavechat/music` | 2 GB | oldest **unplayed** first, so a song people listen to survives |
| `w4ve/storage/wavechat/emotes` | 256 MB | kept |

The guardian keeps them inside those lines by itself. Change any of it in the
`[storage.*]` blocks of your `w4ve.toml`.

**Taking the piece out never deletes your data.** `w4ve remove` says where it
left it.

## Repository layout

```
hub/            the service: one process, one thing to install
  main.py       mounts the halves, answers /hello and /health
  config.py     every answer, from the environment or from config.json
  upload.py     images, screenshots, private messages, friends
  music.py      turning a link into something the game can play
  emotes.py     publishing your community's emotes from Discord
  bridge.py     the Discord bridge, optional and off without a token
  guardian.py   talking to the W4VE guardian, which already owns the server
piece/          the .w4ve manifest and its build script
tools/          checks that run without a server: test_hub, test_bridge, test_dms
```

### The `/hello` endpoint

```json
{
  "software": "wavechat-hub",
  "capabilities": {"upload": true, "dm": true, "music": true, "music_no_cache": true, "discord": false},
  "endpoints": {"upload": "/v1/api/upload", "media": "/v1/media/"}
}
```

The client asks the server it joined for these addresses, so the same mod works
on any server.

## Building the package

```sh
python3 piece/build.py                                   # just the server half
python3 piece/build.py --client ../WaveMotes/build/libs  # carrying the client jars
```

With `--client`, the package carries **every** client jar (one per Minecraft
version) and the install writes a `latest.json` beside them with each one's
sha256. Serve that folder and the mod checks its own version with nothing
uploaded by hand.

## License

[MIT](LICENSE)
