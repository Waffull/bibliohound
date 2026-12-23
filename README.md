<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo-on-dark.svg">
    <img src="docs/images/logo-on-light.svg" width="420" alt="BiblioHound">
  </picture>
</p>
<h1 align="center">BiblioHound</h1>
<p align="center">Your reading lists, ebook library, and downloads in one place.</p>

BiblioHound is a fork of [Dewarr](https://github.com/logabell/dewarr) by logabell. Thank you, logabell, for all the work that went into Dewarr, and for correcting a number of things along the way. BiblioHound would not exist without it.

![BiblioHound For you page](docs/images/for-you.png)

> [!IMPORTANT]
> **This version is about ebooks.** Finding, matching, downloading, and importing ebooks has been reworked and tested on a live library. **Audiobooks have not had those fixes.** The audiobook features are still here, but expect more wrong matches, held imports, and manual work. Quick add offers ebooks only for now.

## How it is built

The changes in this fork are written with Claude Code, Anthropic's AI coding tool. I decide what gets built and how it should behave, test it on my own live library, and decide what is released. If AI-written code is not for you, I understand, and I would rather you know up front. How it is tested, and what the tests do not cover, is in [Testing methodology](docs/TESTING-METHODOLOGY.md).

## Features

- **Library integration** — connect Grimmory or Audiobookshelf, see what you own, and import completed downloads into verified library folders.
- **Chapterized M4B** (audiobooks, not reworked in this version) — merge a multi-file MP3 download into one audiobook, with a chapter per file, before library import. The download itself stays unchanged.
- **Goodreads sync** — follow shelves, import CSV exports, and check for new books automatically.
- **Author and series follows** — monitor future books with reviewed back-catalog selection, filters, exclusions, and release-day acquisition.
- **Hardcover sync** — track your lists and lists you follow, including private lists your account can access.
- **Custom Goodreads lists** — add public lists, track changes, and pin them to your discovery page.
- **For you** — personalize shelves with followed lists, recommendations, trending books, and new releases.
- **Auto download** — find and select eligible releases using list policies and approved import routes.
- **Download priorities** — rank sources and formats, apply size and seed preferences, and control download capacity.
- **Book discovery** — browse collections, awards, authors, and series.
- **Download sources** — connect MyAnonamouse, Prowlarr, and AudiobookBay; send transfers to qBittorrent.
- **Notifications** — personal and installation alerts through Discord, ntfy, Apprise, and JSON webhooks, with discovery digests. [Setup and payload documentation](docs/NOTIFICATIONS.md).
- **Shared library** — individual accounts, reading lists, permissions, and download activity.
- **Self-hosted** — Docker, PostgreSQL, and an MIT license.

Early release. Automatic downloads are off by default. Goodreads RSS imports can be partial; CSV import fills historical gaps. See [reading accounts](docs/READING-ACCOUNTS.md) for sync behavior.

## Quick start

Run **BiblioHound + PostgreSQL**. BiblioHound handles migrations and background jobs automatically. No Git, Python, setup script, or `.env` file is required.

`latest` tracks stable releases; use a version tag such as `1.0.0` to pin a release, or `1.0` to get its fixes only. The optional `edge` tag follows checked builds of main.

**Already running Dewarr?** Do not copy these examples: follow [Coming from Dewarr](#coming-from-dewarr) below.

Choose an option below. Set both database passwords to the same value. For access from another computer, change `PUBLIC_URL` to `http://your-server:8000`.

<details open>
<summary><strong>Docker Compose — recommended</strong></summary>

Save this as `compose.yaml`. Adjust `PUID`, `PGID`, and the folders to match your server.

```yaml
name: bibliohound

services:
  bibliohound:
    image: ghcr.io/waffull/bibliohound:latest
    environment:
      PUID: 1000
      PGID: 1000
      TZ: Etc/UTC
      PUBLIC_URL: http://localhost:8000
      DB_HOST: postgres
      DB_NAME: bibliohound
      DB_USER: bibliohound
      DB_PASSWORD: change-me
    volumes:
      - ./config:/config
      - ./data:/data
    ports:
      - "8000:8000"
    depends_on:
      postgres:
        condition: service_healthy
    restart: unless-stopped
    stop_grace_period: 35s

  postgres:
    image: postgres:18
    environment:
      POSTGRES_DB: bibliohound
      POSTGRES_USER: bibliohound
      POSTGRES_PASSWORD: change-me
    volumes:
      - postgres:/var/lib/postgresql
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U bibliohound -d bibliohound"]
      interval: 5s
      timeout: 5s
      retries: 12
    restart: unless-stopped

volumes:
  postgres:
```

```sh
mkdir -p config data
docker compose up -d
```

</details>

<details>
<summary><strong>Docker CLI — download the Compose file</strong></summary>

```sh
mkdir bibliohound
cd bibliohound
curl -fsSL https://raw.githubusercontent.com/Waffull/bibliohound/main/compose.yaml -o compose.yaml
```

Edit the passwords, `PUBLIC_URL`, and folder paths in `compose.yaml`, then start:

```sh
mkdir -p config data
docker compose up -d
```

</details>

<details>
<summary><strong>Docker run — without Compose</strong></summary>

Change both `change-me` passwords to the same value before running these commands.

```sh
mkdir -p config data
docker network create bibliohound
docker volume create bibliohound-postgres

docker run -d \
  --name bibliohound-postgres \
  --network bibliohound \
  -e POSTGRES_DB=bibliohound \
  -e POSTGRES_USER=bibliohound \
  -e POSTGRES_PASSWORD=change-me \
  -v bibliohound-postgres:/var/lib/postgresql \
  --restart unless-stopped \
  postgres:18

docker run -d \
  --name bibliohound \
  --network bibliohound \
  -e PUID=1000 \
  -e PGID=1000 \
  -e TZ=Etc/UTC \
  -e PUBLIC_URL=http://localhost:8000 \
  -e DB_HOST=bibliohound-postgres \
  -e DB_NAME=bibliohound \
  -e DB_USER=bibliohound \
  -e DB_PASSWORD=change-me \
  -p 8000:8000 \
  -v "$PWD/config:/config" \
  -v "$PWD/data:/data" \
  --stop-timeout 35 \
  --restart unless-stopped \
  ghcr.io/waffull/bibliohound:latest
```

Already have PostgreSQL? Skip its container and use your existing database host, name, user, and password in the BiblioHound command.

</details>

Open [localhost:8000](http://localhost:8000), or your server's address, and create your first account. Connect Audiobookshelf or Grimmory, Goodreads, Hardcover, and download clients in **Settings**.

Before creating a Hardcover token, enable `read:catalog`, `read:me:content`, `read:lists`, `read:library:public`, `read:users`, and `write:lists`. [Create a token with those scopes selected](https://hardcover.app/account/api/keys/new?scope=read:catalog+read:me:content+read:lists+read:library:public+read:users+write:lists). The Metadata setup screen lists what each scope is for. Details are in [reading accounts](docs/READING-ACCOUNTS.md). To let Authentik, Pocket ID, or Authelia manage later sign-ins, see [OpenID Connect](docs/OIDC.md). To let a household sign in with Plex, see [Plex sign-in](docs/PLEX.md).

BiblioHound creates its encryption key in `/config` on first start. Keep that folder and the PostgreSQL volume when updating.

[Settings, folders, backups, and upgrades](docs/DOCKER.md) · [Metadata and discovery sources](docs/METADATA-SOURCES.md) · [Download clients](docs/DOWNLOAD-CLIENTS.md) · [MAM proxy setup](docs/MAM-PROXY.md) · [Request quotas](docs/REQUEST-QUOTAS.md) · [Contributing](docs/DEVELOPMENT.md)

## Coming from Dewarr

Your accounts, sign-in providers, books and settings carry over. **Keep your existing compose file or `docker run` command exactly as it is, including every `dewarr` name** (service, containers, network, volume, database and user). Change only the image. The Quick start examples above use new names, so with them BiblioHound would start with an empty database instead of yours.

This was tested from Dewarr v0.3.9. On an older version, update Dewarr to v0.3.9 first.

**1. Back up `config` and PostgreSQL.** Use the commands in [Backups](docs/DOCKER.md#backups), with `dewarr` where they say `bibliohound`.

**2. Change the image and start.**

<details open>
<summary><strong>Docker Compose</strong></summary>

In your `compose.yaml`, replace the Dewarr image line with this one, and change nothing else:

```yaml
    image: ghcr.io/waffull/bibliohound:latest
```

Use `1.0.0` instead of `latest` to stay on this release. Then, in the folder of your `compose.yaml`:

```sh
docker compose pull
docker compose up -d
```

</details>

<details>
<summary><strong>Docker run</strong></summary>

Remove only the `dewarr` container. Leave the `dewarr-postgres` container, its volume and the `dewarr` network alone; your `config` folder stays too.

```sh
docker pull ghcr.io/waffull/bibliohound:latest
docker stop dewarr
docker rm dewarr
```

Then run the `docker run` command you started Dewarr with again, from the same folder, still with `--name dewarr` and all your own values. Change only its last line, the image:

```sh
  ghcr.io/waffull/bibliohound:latest
```

Use `1.0.0` instead of `latest` to stay on this release.

</details>

**Going back to Dewarr v0.3.9:** put the old image back, `ghcr.io/logabell/dewarr:v0.3.9`, and repeat step 2 with it. BiblioHound 1.0.0 uses the same database layout as Dewarr v0.3.9. Tested directly after the switch: the account, book, settings, sign-in provider, encryption key and open session were all intact. Going back after longer use, or to another Dewarr version, was not tested; keep the backup.

## Screenshots

Actual BiblioHound UI captured with an isolated demo account; the plain covers are the app's own placeholders. Connected services and library contents depend on your setup.

### Browse books
![Browse discovery shelves](docs/images/browse.png)

### Reading accounts
![Goodreads and Hardcover connections](docs/images/reading-accounts.png)

### Download preferences
![Download preferences and priorities](docs/images/download-preferences.png)

### Library connections
![Library settings](docs/images/library-settings.png)

## Updates

```sh
docker compose pull
docker compose up -d
```

Back up `config` and PostgreSQL first. BiblioHound applies database migrations automatically. [Backup instructions](docs/DOCKER.md#backups).

## Why a fork?

I run this for family and friends, and I wanted one thing above all: someone asks for a book, and the book shows up in the library without anyone having to step in. Getting there meant changing how books are identified, searched for and imported, all at once. Those parts depend on each other, so the changes grew too large and too opinionated to hand over as a few small fixes. The next steps, a new workflow and a new design, go further still. A fork lets BiblioHound go its own way and leaves Dewarr free to go its own.

### What changed

- **Identifying books:** titles and authors are matched however they are written: initials, abbreviations, name order, subtitles, series labels. Summaries, samples, single parts and different books with similar titles are refused.
- **Searching:** a search starts wide and narrows down, and stops once the right book is clearly found. Requests with no match are searched again automatically.
- **Series:** a book's place in its series is looked up in more than one source.
- **Importing:** finished downloads are prepared in a separate staging folder, moved into the library when ready, and retried when something was only temporarily wrong.
- **Downloads:** each release goes to the right client for its type, torrent or Usenet.
- **Collections:** a request for a collection becomes one request per book.
- **Administration:** requests can be retried, approved or removed, and their releases rejected, one at a time or all together, and the app says in plain English what happened and why.

### What is next

- A new design and a simpler workflow, built from the ground up
- Clearer names for each stage of a request
- Audiobooks brought up to the same level as ebooks, and a single switch to turn either one off

### For Dewarr

The fixes to how books are identified are available to Dewarr, and I am glad to prepare them as pull requests.

Please report BiblioHound problems here, not to Dewarr.

## Contributors

Thanks to [@Porthorion](https://github.com/Porthorion) for contributing AudiobookBay fixes through [#42](https://github.com/logabell/dewarr/pull/42), [#43](https://github.com/logabell/dewarr/pull/43), and [#44](https://github.com/logabell/dewarr/pull/44): retrying capitalized searches, matching series-numbered releases, and linking completed downloads to their catalog books. Their changes were adapted with additional identity safeguards in [16879ba](https://github.com/logabell/dewarr/commit/16879bac26137d6e9548ecefd0532a0d544c2dc2) and shipped in [v0.3.5](https://github.com/logabell/dewarr/releases/tag/v0.3.5).

See also [all commit contributors](https://github.com/logabell/dewarr/graphs/contributors) and the contributor acknowledgments in the Dewarr [release notes](https://github.com/logabell/dewarr/releases).

## License

[MIT](LICENSE). Third-party libraries and assets retain their own licenses; see [notices](docs/notices/).
