<p align="center">
<img src="docs/resources/RSStT_icon.svg" alt="RSS to Telegram Bot" width="100">
</p>
<h1 align="center">RSS to Telegram Bot</h1>

<p align="center"><b>Your own bot that delivers RSS and Atom feeds to Telegram</b></p>

The bot checks your feeds and posts new entries to Telegram, keeping formatting, images and video.
It posts to a private chat, a group, a channel or a single topic of a forum group.
You manage subscriptions in the chat with commands and buttons.

This is a maintained fork of [RSS to Telegram Bot by Rongronggg9][upstream].
It adds forum topic support, runs as a personal bot by default and ships a hardened container image and a Helm chart.

<table>
    <tr>
        <td><img src="docs/resources/example5.png" alt="Screenshot"></td>
        <td rowspan="2"><img src="docs/resources/example7.png" alt="Screenshot"></td>
        <td rowspan="2"><img src="docs/resources/example8.png" alt="Screenshot"></td>
    </tr>
    <tr>
        <td><img src="docs/resources/example6.png" alt="Screenshot"></td>
    </tr>
</table>

## Before you start

You need two values for any install:

- **TOKEN**: message [@BotFather](https://t.me/BotFather), send `/newbot` and copy the token.
- **MANAGER**: your Telegram user ID. Send any message to [@userinfobot](https://t.me/userinfobot) to get it.

## Quickstart: Docker Compose

1. Download the compose file and create the config folder:

   ```sh
   mkdir -p rsstt/config && cd rsstt
   curl -fsSLO https://raw.githubusercontent.com/VizzleTF/RSS-to-Telegram-Bot-2/dev/compose.yaml
   ```

2. Put your values into `.env`:

   ```sh
   printf 'TOKEN=%s\nMANAGER=%s\n' '123456789:AAE...' '123456789' > .env
   ```

3. Start the bot, then open it in Telegram and send `/start`:

   ```sh
   docker compose up -d
   ```

The bot runs as user 1000 and keeps its data in `./config`. If `docker compose logs` shows a permission error, run `sudo chown -R 1000:1000 config`.

## Quickstart: Kubernetes (Helm)

1. Store your values in a Secret:

   ```sh
   kubectl create namespace rsstt
   kubectl -n rsstt create secret generic rsstt \
     --from-literal=TOKEN='123456789:AAE...' --from-literal=MANAGER='123456789'
   ```

2. Install the chart:

   ```sh
   helm install rsstt oci://ghcr.io/vizzletf/charts/rss-to-telegram-bot -n rsstt --set existingSecret=rsstt
   ```

3. Open the bot in Telegram and send `/start`.

The chart creates a 1 GiB volume for the SQLite database and a NetworkPolicy that only allows the internet.
All chart options are in [values.yaml](charts/rss-to-telegram-bot/values.yaml).

## Using the bot

Send `/start`. The bot opens a menu, and everything below is done with its buttons.

- **Add a feed.** Send the bot a link to a feed or to a website. It shows a preview with the latest entries and asks where to post: your DMs, a connected channel or group, or a new one. One tap subscribes.
- **Connect a channel or group.** Tap 📣 Channels & groups → ➕ Channel or ➕ Group (on the first start: 📣 Connect a channel or 👥 Connect a group) and choose the chat in Telegram's own chat picker. Telegram makes the bot an admin with the rights it needs, so you do not add it by hand.
- **Post into forum topics.** After you subscribe in a group with topics, choose a topic for the feed or create a new one with buttons. Inside a topic, send `/menu` and tap 📍 New feeds → here or ➕ Add a feed here.
- **Change a feed.** 📰 My feeds opens a card for each feed: pause, unsubscribe, topic, title, hashtags, interval, sound and 🎨 Formatting. 🧰 All feeds at once sets defaults, moves feeds into one topic, exports and imports OPML.
- **Run the bot (manager only).** 🛠 Admin opens the bot to everyone or makes it personal again, and sets the default and minimal interval, subscription limits and who may use the bot. In personal mode, when someone else writes to the bot, you get a request with ✅ Allow and 🚫 Block.

If the bot loses its rights in a chat or is removed, it pauses that chat's feeds and tells you. It never leaves a chat on its own.

The old commands (`/sub`, `/set`, `/set_option` and the rest) still work. `/help` lists the main ones (`/set_option` only for the manager). `/set_title`, `/set_interval`, `/set_hashtags`, `/set_topic`, `/set_default_topic` and `/set_sub_limit` work too, but `/help` does not show them.

You do not need to change anything in BotFather: inline mode (`/setinline`) is not used, and privacy mode can stay on. On first start, and again whenever its profile or command lists change, the bot sets its own description, About text and default admin rights, replacing what you set in BotFather.

## Documentation

| Page | What is in it |
|---|---|
| [Deployment guide](docs/deployment-guide.md) | Updating, upgrading to 3.0, PostgreSQL, health checks and metrics, running from source |
| [Advanced settings](docs/advanced-settings.md) | Every environment variable |
| [Formatting settings](docs/formatting-settings.md) | How posts look: hashtags, titles, media |
| [FAQ](docs/FAQ.md) | Common questions |
| [Changelog](docs/CHANGELOG.md) | What changed in each version |

## Credits and license

The bot is written by [Rongrong][upstream] and contributors. This fork is maintained by [VizzleTF](https://github.com/VizzleTF).

Licensed under [AGPL-3.0-or-later](LICENSE). If you host a modified copy, make its source code available to the bot's users.

[upstream]: https://github.com/Rongronggg9/RSS-to-Telegram-Bot
