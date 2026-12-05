# 🦖 Kaiju

**One-click quality upgrades (and downgrades) for Radarr.**

Pick a movie, hit **Upgrade**, and Kaiju does the rest: switches it to your upgrade profile, optionally moves it to another root folder (say, a 4K library), starts a search, then watches the download until the target quality is imported. If something gets stuck, Kaiju steps in or tells you.

It looks and feels like the *arr apps (dark theme, poster grid, Activity queue, Interactive Search, Settings, System), and it follows Radarr's own rules instead of inventing new ones.

![Movies](docs/movies.png)

| Movie details | Settings | First-run setup |
|---|---|---|
| ![Movie details](docs/movie.png) | ![Settings](docs/settings.png) | ![Setup wizard](docs/wizard.png) |

## What it does

- **Upgrade in one click**, or select a whole collection and upgrade it at once.
- **Follows Radarr:** the target is your profile's cutoff, release choice uses your custom-format scores, torrents use each indexer's minimum seeders, and protocol preference follows your delay profile. Kaiju's own release rules are optional extras.
- **Babysits the download** and shows it in an *arr-style queue with progress, status and history.
- **Steps in when Radarr doesn't grab** (for example when a delay profile is holding a release), after a wait you choose.
- **Fails over between usenet and torrents** when downloads on one protocol keep failing or come back incomplete.
- **Pushes blocked imports** past rejections it's allowed to override.
- **Fixes the DV false positive:** UHD Blu-ray remuxes always carry an HDR10 base layer, so a "DV (w/o HDR fallback)" rejection on a remux is wrong. Kaiju can ignore it, for remux targets only.
- **Tells you when something needs a look** (stalled download, blocked import, nothing acceptable) via ntfy, Discord or a webhook.
- **Interactive Search** for any upgrade, with Radarr's rejection reasons, and a "grab anyway" when you know better.
- **Downgrades too:** swap a 90 GB remux for a 1080p encode to reclaim space, or for a version your devices play. Radarr usually won't do this on its own; Kaiju grabs and imports the replacement, and the current file stays playable until then. Bulk downgrades show the space you'd reclaim, System shows the space freed so far, and Movies → Filter → **Downgrade candidates** suggests big files worth shrinking.

Every behaviour can be switched off. With "Grab When Radarr Doesn't" off, Kaiju only changes the profile, starts the search and watches.

## Quick start

```yaml
services:
  kaiju:
    image: ghcr.io/blue-snoopy/kaiju:latest
    container_name: kaiju
    user: "1000:1000"
    volumes:
      - ./config:/config
    ports:
      - 7887:7887
    restart: unless-stopped
```

```sh
docker compose up -d
```

Images are built for `linux/amd64` and `linux/arm64` (e.g. Raspberry Pi). To build it yourself instead: `docker build -t kaiju .`

Open `http://<host>:7887`. The setup wizard asks for:

1. **Radarr URL and API key** (Radarr → Settings → General).
2. **The upgrade profile.** Create one in Radarr first, e.g. "Ultra-HD (Upgrade)" with Remux-2160p as the cutoff.
3. **Optionally, a root folder** to move upgraded movies to.

## Before you start: set up Radarr

Kaiju doesn't decide what a good release is; Radarr does. For good results:

- An **upgrade profile** whose cutoff (Upgrade Until) is the quality you want.
- **Custom-format scores** for what you want to avoid (LQ groups, 3D, BR-DISK, wrong language). [TRaSH Guides](https://trash-guides.info/Radarr/) and [Recyclarr](https://recyclarr.dev/) make this easy.
- If you use both usenet and torrents, a **delay profile** with your preferred protocol.

## Configuration

Everything is in the web UI under **Settings**, stored in `/config/kaiju.db`. Export and Import (toolbar) save or restore all settings except secrets.

| Page | What's there |
|---|---|
| Upgrading | Quality profile, target quality (default: profile cutoff), root folder (default: keep current), move files, monitor, search on upgrade |
| Downgrading | Downgrade profile (Off by default), target quality, root folder, move files, and the rules for Downgrade candidates (minimum file size, file age) |
| Babysitting | Grab when Radarr doesn't, wait times, protocol failover, pushing blocked imports, stall detection |
| Releases | Preferred protocol (default: same as Radarr), minimum seeders (default: same as Radarr), DV override, optional extra rules (advanced) |
| Connect | ntfy, Discord, generic webhook, and which events notify |
| General | Radarr connection, folder mappings, authentication, check interval |

Environment variables (all optional):

| Variable | Default | Purpose |
|---|---|---|
| `RADARR_URL`, `RADARR_API_KEY` | | First-run Radarr connection (the wizard is skipped for that step) |
| `KAIJU_PROFILE_ID` | | First-run upgrade profile id |
| `KAIJU_URL_BASE` | | Serve under a sub-path, e.g. `/kaiju` |
| `KAIJU_PORT` | `7887` | Port inside the container |
| `KAIJU_DATA` | `/config` | Where the database lives |
| `KAIJU_PUBLIC_URL` | | Link opened from notifications |

### Moving to another root folder

Radarr moves the files. Kaiju only creates the movie's folder first (Radarr refuses a path that doesn't exist), so it helps if Kaiju can see the root folder:

- mount it at the **same path** Radarr uses, or
- mount it anywhere and add a **Folder Mapping** (Settings → General): Radarr path → Kaiju path.

The container user must be able to create folders there.

### Authentication

**None** is the default, for use behind a reverse proxy that handles login (Authelia, Authentik, Tinyauth, Cloudflare Access…). Choose **Basic** in Settings → General to have Kaiju ask for a username and password itself. Don't expose Kaiju to the internet without one of the two: it holds your Radarr API key.

## How an upgrade works

1. **Upgrade:** Kaiju sets the movie's quality profile (and path, if moving), makes sure it's monitored, and asks Radarr to search.
2. **Waiting:** Radarr grabs as usual. If nothing is grabbed within *Wait Before Grabbing*, Kaiju searches itself and grabs the best release Radarr would accept, ignoring only the rejections it's allowed to override.
3. **Downloading:** Kaiju follows Radarr's queue. Failed downloads are counted per protocol; with failover on, Kaiju's picks switch to the other protocol.
4. **Importing:** if Radarr blocks the import only for overridable reasons, Kaiju runs a manual import.
5. **Done:** when the file on disk reaches the target quality. With nothing usable or a stalled download, the upgrade is marked **Needs a look** and you're notified once.

### Downgrades

Radarr only replaces a file with one it ranks *higher*. With most profiles, switching a 4K movie to a 1080p profile does nothing, because the 4K file already beats the cutoff. (If your profile lists 4K qualities *below* 1080p, as Recyclarr-made profiles can, Radarr does see the 1080p as an upgrade and may grab and import it by itself. Kaiju handles both cases.) So a downgrade works a little differently:

1. Kaiju switches the movie to your **downgrade profile** (and root folder, if set).
2. It searches right away and grabs the best release that fits the target, overriding only Radarr's "existing file is better" rejections. Your other rules (custom-format scores, seeders, extra rules) still apply.
3. If Radarr refuses to import it ("Not an upgrade for existing movie file"), Kaiju runs the import itself. Radarr replaces the old file and sends it to its recycle bin, if you have one set.
4. Done when the file on disk is the downgrade target; Kaiju records how much space it freed.

Turn it on under **Settings → Downgrading** by picking a profile, e.g. your normal 1080p profile. Kaiju compares qualities using Radarr's own quality ranking, so profiles reordered by tools like Recyclarr work fine.

Stopping an upgrade in Kaiju only stops tracking. Radarr keeps the profile, so switch it back in Radarr if you want to abandon it.

## Development

```sh
pip install -r requirements.txt
KAIJU_DATA=./config uvicorn app:app --reload --port 7887
```

Backend: FastAPI (`app.py`, settings schema at the top). Frontend: one dependency-free page (`static/index.html`).

## License

Kaiju is free software, licensed under the [GNU General Public License v3.0](LICENSE) (the same license as Radarr). You can use, study, share and change it; if you distribute a modified version, it must be under the same license.

## Legal use

Kaiju is a management tool for **media you are legally entitled to**: for example films you own and have the right to copy for personal use where your law allows it, public-domain and openly licensed works, or content your provider licenses to you.

- Kaiju does not host, index, link to or download any content itself. It only tells your own Radarr instance what to do.
- You are responsible for how you use it, and for complying with the laws of your country and the terms of any indexers, providers or services you connect.
- The project does not support or condone copyright infringement, and issues or requests aimed at obtaining infringing content will be closed.

## Disclaimer

Kaiju is provided as-is, without warranty of any kind. It is not affiliated with Radarr or the Servarr project.
