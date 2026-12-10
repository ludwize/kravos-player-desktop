# Džuboks for Fedora

Desktop companion of the Android app [Džuboks](https://github.com/ludwize/kravos-player): it plays MP3 and FLAC
straight from Google Drive folders.

- **Library from Drive:** tags are read with HTTP Range requests (ID3v1/v2.2–2.4, FLAC Vorbis comments, Xing/VBRI
  durations) without downloading songs. Old ex-YU rips in Windows-1250 are detected automatically. Covers come from
  `cover.jpg` / `folder.jpg` / `front.*`, or from embedded art when a folder has no image.
- **Playback:** GStreamer `playbin` with gapless transitions, queue, shuffle/repeat, and the queue position restored
  on start. MPRIS works too, so media keys, GNOME's media controls and `playerctl` all control it.
- **Streaming cache:** each song is written to an LRU cache while it plays, and the next song is prefetched.
- **Offline downloads:** albums, folders or single songs are kept until you remove them, and they play without
  internet.
- **Chromecast:** the cast button sends the queue or a radio station to a Chromecast or a speaker group, with
  cover art on the TV. You can switch back to "This computer" and it continues at the same spot.
- **Internet radio:** the radio-browser.info directory, country filter, quality filter, favourites, and your own
  stream URLs (.pls/.m3u/HLS). Now-playing titles come from ICY metadata.

## Install

Each push to `main` builds a noarch RPM in a Fedora container and publishes it as a GitHub release:

```sh
sudo dnf install https://github.com/ludwize/kravos-player-desktop/releases/download/vX.Y.Z/dzuboks-X.Y.Z-1.fcNN.noarch.rpm
```

After that, Džuboks updates itself. It checks GitHub at start and every 6 hours (also *Main menu → Check for
Updates*). When there is a new version, click **Update** in the notice. The app downloads the RPM, checks its SHA-256
against the release and installs it with `pkexec dnf install`, using Fedora's normal password prompt. Then it offers
**Restart**.

Run from a checkout:

```sh
sudo dnf install python3-gobject python3-requests gtk4 libadwaita libsecret libsoup3 glib-networking \
    gstreamer1-plugins-good gstreamer1-plugins-bad-free gstreamer1-plugin-libav
./bin/dzuboks
```

## Google Drive access (once)

The app uses your own OAuth client from the same Google Cloud project as the Android app.

1. Google Cloud Console → *APIs & Services → Credentials → Create credentials → OAuth client ID*.
2. Choose *Application type: **Desktop app***, give it a name (e.g. "Džuboks desktop") and download the JSON.
3. In Džuboks, choose **Open client_secret.json…** and then **Sign in with Google**. The browser opens and
   the app receives the answer on `127.0.0.1`. The flow uses a loopback redirect with PKCE.
4. Choose your music folders. You can pick from *My Drive* and *Shared with me*.

The scope is `drive.readonly`, so the app never changes anything on Drive. The refresh token goes to the GNOME
Keyring (Secret Service). Only when no keyring is available does it fall back to a `0600` file in
`~/.config/kravos-player/`.

> **7-day sign-out:** while the OAuth consent screen is in *Testing*, Google expires refresh tokens after 7 days.
> To stay signed in, set the consent screen to *In production*. It can stay unverified for personal use: Google
> then shows an "unverified app" warning once at sign-in.

## Chromecast

1. The Chromecast and the computer must be on the same network (Wi-Fi or cable, same router).
2. Install the library. The RPM recommends it, but not every Fedora release ships it:
   ```sh
   sudo dnf install python3-chromecast     # if dnf doesn't find it:
   pip install --user pychromecast
   ```
3. The Chromecast fetches songs from this computer on TCP port **47870**. Fedora Workstation's default firewall
   zone already allows ports 1025–65535. With a stricter zone, open the port:
   ```sh
   sudo firewall-cmd --permanent --add-port=47870/tcp && sudo firewall-cmd --reload
   ```
   Discovery uses mDNS (UDP 5353), which Workstation also allows.

Notes: songs are played one after another on the TV, but not gapless. Plain-HTTP radio stations go through the
computer, because Chromecasts only accept HTTPS. Closing Džuboks stops casting, because the music comes from this
computer.

## Files

| What | Where |
|---|---|
| Settings, OAuth client | `~/.config/kravos-player/settings.json` |
| Library database | `~/.local/share/kravos-player/library.db` |
| Offline downloads | `~/.local/share/kravos-player/offline/` |
| Album art | `~/.local/share/kravos-player/art/` |
| Streaming cache | `~/.cache/kravos-player/stream/` |

## Development

```sh
python3 -m pytest -q tests      # tag reader, proxy/cache, downloads, gapless playback through GStreamer
DZUBOKS_DEBUG=1 ./bin/dzuboks
```

How playback works: GStreamer plays `http://127.0.0.1:<port>/<secret>/t/<fileId>` from a small loopback server
(`proxy.py`). That server answers from the offline copy if there is one, then from the cache. Otherwise it streams
from Drive with the bearer token and writes the file to the cache at the same time. Range requests work in all
three cases, so seeking and gapless preloading behave like local files.

Tempo and pitch (practice mode) are planned for a later version. They are a matter of adding `scaletempo`/`pitch`
to the playbin audio filter.
