# Advanced Settings

All settings are environment variables. Put them into `.env` (Docker Compose, source), or into `secret` / `env` of the Helm chart.
A variable set in the environment wins over the same key in a `.env` file.

## Env variables

### Required

| Key       | Description                                                             | Example                                            |
|-----------|-------------------------------------------------------------------------|----------------------------------------------------|
| `TOKEN`   | Your bot token. Get it from [@BotFather]                                | `1234567890:A1BCd2EF3gH45IJK6lMN7oPqr8ST9UvWX0Yz0` |
| `MANAGER` | Telegram user ID(s) that can manage the bot. Get it from [@userinfobot] | `1234567890` or `1234567890;987654321` [^1]        |

### API settings

| Key               | Description                                                    | Example                                                             | Default      |
|-------------------|----------------------------------------------------------------|---------------------------------------------------------------------|--------------|
| `API_ID`          | [Your Telegram API ID][telegram_api]                           | `1025907`                                                           | (predefined) |
| `API_HASH`        | [Your Telegram API hash][telegram_api]                         | `452b0359b988148995f22ff0f4229750`                                  | (predefined) |
| `TELEGRAPH_TOKEN` | Telegraph API access token(s). Get [here][telegraph_api]. [^2] | `1a23b456c78de90f1a23b456c78de90f1a23b456c78de90f1a23b456c78d` [^1] |              |

[@BotFather]: https://t.me/BotFather

[@userinfobot]: https://t.me/userinfobot

[telegram_api]: https://core.telegram.org/api/obtaining_api_id

[telegraph_api]: https://api.telegra.ph/createAccount?short_name=RSStT

### Network settings

| Key                         | Description                                           | Example                        | Default                                             |
|-----------------------------|-------------------------------------------------------|--------------------------------|-----------------------------------------------------|
| `T_PROXY`                   | Proxy used to connect to the Telegram API [^3]        | `socks5://172.17.0.1:1080`     |                                                     |
| `R_PROXY`                   | Proxy used to fetch feeds [^3]                        | `socks5://172.17.0.1:1080`     |                                                     |
| `PROXY_BYPASS_PRIVATE`      | Bypass proxy for private IPs or not?                  | `1`                            | `0`                                                 |
| `PROXY_BYPASS_DOMAINS`      | Bypass proxy for listed domains                       | `example.com;example.net` [^1] |                                                     |
| `USER_AGENT`                | User-Agent                                            | `Mozilla/5.0`                  | `RSStT/$VERSION RSS Reader (+https://git.io/RSStT)` |
| `IPV6_PRIOR`                | Enforce fetching feeds over IPv6 firstly or not? [^4] | `1`                            | `0`                                                 |
| `VERIFY_TLS`                | Verify TLS certificate or not?                        | `0`                            | `1`                                                 |
| `TRAFFIC_SAVING`            | Enable network traffic saving mode or not? [^5]       | `1`                            | `0`                                                 |
| `LAZY_MEDIA_VALIDATION`     | Let Telegram DC to validate media or not? [^6] [^16]  | `1`                            | `0`                                                 |
| `HTTP_TIMEOUT`              | HTTP request timeout in seconds                       | `60`                           | `12`                                                |
| `HTTP_CONCURRENCY`          | HTTP request concurrency overall (0=unlimited)        | `0`                            | `1024`                                              |
| `HTTP_CONCURRENCY_PER_HOST` | HTTP request concurrency per host (0=unlimited)       | `0`                            | `16`                                                |
| `HTTP_MAX_LINE_SIZE`        | Maximum allowed size of lines in responses            | `32768`                        | `16384`                                             |
| `HTTP_MAX_FIELD_SIZE`       | Maximum allowed size of header fields in responses    | `32768`                        | `16384`                                             |
| `HTTP_MAX_BODY_SIZE`        | Maximum response size in bytes; bigger responses fail [^14] | `67108864`               | `33554432` (32 MiB)                                 |
| `ALLOW_PRIVATE_NETWORKS`    | Allow feeds on private and local addresses? [^15]     | `1`                            | `0`                                                 |
| `NETWORK_ALLOWLIST`         | Private networks allowed anyway [^1] [^15]            | `192.168.1.10/32,10.0.0.0/24`  |                                                     |

### Misc settings

| Key                           | Description                                                                 | Example                                       | Default                                         |
|-------------------------------|-----------------------------------------------------------------------------|-----------------------------------------------|-------------------------------------------------|
| `ERROR_LOGGING_CHAT`          | Chat (user/channel/group) ID for error logging.                             | `-1001234567890`                              | The first user ID in `MANAGER`                  |
| `MULTIUSER`                   | Let anyone use the bot (`1`) or only `MANAGER` (`0`)? [^16]                 | `1`                                           | `0`                                             |
| `CRON_SECOND`                 | Run the feed monitoring task at the n-th second of each minute? (0-59)      | `30`                                          | `0`                                             |
| `IMG_RELAY_SERVER`            | Media relay server (https://github.com/Rongronggg9/rsstt-img-relay) URL [^17] | `https://wsrv.nl/?url=`                     | `https://rsstt-img-relay.rongrong.workers.dev/` |
| `IMAGES_WESERV_NL`            | https://github.com/weserv/images instance [^17]                             | `https://t0.nl/`                              | `https://wsrv.nl/`                              |
| `DATABASE_URL`                | Database URL [^7]                                                           | `postgres://user:pass@example.com:5432/table` | `sqlite:/path/to/config/db.sqlite3`             |
| `TABLE_TO_IMAGE`              | Convert tables to image (causing higher CPU load) or just drop them?        | `1`                                           | `0`                                             |
| `MANAGER_PRIVILEGED`          | Allow the bot manager to manipulate any users' subscriptions or not? [^8]   | `1`                                           | `0`                                             |
| `NO_UVLOOP`                   | Never enable `uvloop` (even if it is found) or not?                         | `1`                                           | `0`                                             |
| `MULTIPROCESSING`             | Enable multiprocessing (up to `min(3, CPU_COUNT)`) or not? [^9]             | `1`                                           | `0`                                             |
| `EXECUTOR_NICENESS_INCREMENT` | The niceness increment of subprocesses (if `MULTIPROCESSING=1`) and threads | `5`                                           | `2`                                             |
| `DEBUG`                       | Enable debug logging or not?                                                | `1`                                           | `0`                                             |
| `LOG_FORMAT`                  | Log format: `text` or `json` [^18]                                          | `json`                                        | `text`                                          |
| `RICH_MESSAGES`               | Experimental: send posts as Telegram rich messages [^19]                    | `1`                                           | `0`                                             |
| `PORT`                        | Port of the HTTP server with `/healthz`, `/readyz` and `/metrics`           | `9000`                                        | `8848` in the image, off otherwise              |

## Manager options

Manager options are stored in the database. The manager changes them in the bot with 🛠 Admin in the `/start` menu, or with `/set_option`. Values out of range are refused: `minimal_interval` must be at least `1`, `default_interval` at least `minimal_interval`, limits at least `-1`, and `multiuser` and `lazy_media_validation` `0` or `1`.

| Key                          | Description                                                | Example                         | Default                 |
|------------------------------|------------------------------------------------------------|---------------------------------|-------------------------|
| `default_interval`           | Default feed monitoring interval [^10]                     | `15`                            | `10`                    |
| `minimal_interval`           | Minimal feed monitoring interval [^11] [^12]               | `10`                            | `5`                     |
| `user_sub_limit`             | Subscription number limit for ordinary user [^13] [^12]    | `150`                           | `-1` (unlimited)        |
| `channel_or_group_sub_limit` | Subscription number limit for channel or group [^13] [^12] | `150`                           | `-1` (unlimited)        |
| `sub_limit_reached_message`  | Additional message attached to the limit reached warning   | `https://t.me/RSStT_Channel/58` |                         |
| `multiuser`                  | Let anyone use the bot? (🌍 Open to everyone)               | `1`                             | `MULTIUSER`             |
| `lazy_media_validation`      | Let Telegram DC to validate media? [^6]                     | `1`                             | `LAZY_MEDIA_VALIDATION` |

`/set_sub_limit` sets the limit of one user and caps it at `32767`.

## Private networks

By default the bot refuses to fetch anything from an address that is not public: loopback, RFC 1918, link-local, `100.64.0.0/10`, `198.18.0.0/15`, IPv6 ULA, multicast and cloud metadata addresses. So a feed URL cannot reach services in your LAN or cluster. The check uses the IP the bot actually connects to, after DNS and after every redirect.

To use a service in your network, list its networks in `NETWORK_ALLOWLIST`, or set `ALLOW_PRIVATE_NETWORKS=1` to turn the check off:

- a feed or a local RSSHub;
- `IMG_RELAY_SERVER` or `IMAGES_WESERV_NL` that the bot reaches at a private address;
- every feed, if your DNS answers with fake IPs from `198.18.0.0/15`, as Clash or mihomo in fake-ip mode do. List `198.18.0.0/15`, or give the bot a real DNS server.

With the Helm chart, its NetworkPolicy blocks private ranges too: add the same networks to `networkPolicy.allowedCIDRs`.

A refused feed fails with "private network". When `MULTIUSER=1` it fails with "network error" instead, so that users cannot probe your network. The log has one ERROR per host with the blocked IP.

### With a proxy (`R_PROXY`)

A proxy on a private address works without the allowlist. Behind the proxy, the bot can check only what it sees without the proxy's DNS: IP addresses in the URL, `*.localhost`, and names in the local DNS for `socks4://`. For `socks5://`, `socks5h://`, `socks4a://` and `http://` proxies, the proxy resolves names itself, so block private networks in the proxy's own egress firewall.

## Media privacy

By default, the URLs of images and videos in your feeds go to two third-party services:

| Service | Setting | Used for |
|---|---|---|
| rsstt-img-relay (`rsstt-img-relay.rongrong.workers.dev`) | `IMG_RELAY_SERVER` | Media that the bot or Telegram cannot fetch directly, images in Telegraph posts |
| wsrv.nl | `IMAGES_WESERV_NL` | Image size detection, WebP and SVG conversion, a smaller copy of an image that does not fit Telegram's limits |

There is no switch to turn them off. To keep the URLs to yourself, run your own [rsstt-img-relay](https://github.com/Rongronggg9/rsstt-img-relay) and [weserv/images](https://github.com/weserv/images) and point the two settings at them. Telegram downloads media from these URLs too, so your instances must be reachable from the internet.

`LAZY_MEDIA_VALIDATION=1` removes most of the calls, because the bot stops checking media itself. Media that Telegram fails to fetch still goes through these services.

[^1]: Can be a list separated by `;`, `,`, `(space)`, `(linebreak)`, or `(tab)`.
[^2]: Refresh the page every time you get a new token. If you have a lot of subscriptions, make sure to get at least 5 tokens.
[^3]: If you would like to use a proxy in a docker container, but your proxy is in your host machine, the hostname should be `172.17.0.1` (Linux) or `host.docker.internal` (macOS/Windows). Note: your proxy program should also listen to it.
[^4]: Use with caution. Enabling it will enforce the bot to try to fetch feeds over IPv6 (fallback to IPv4 if failed), which may be helpful if your IPv4 address gets banned by some feed providers. If it is disabled (by default), the bot will still try to fetch feeds over IPv4 and IPv6, but there is no clear priority. You should firstly ensure that the bot has IPv6 connectivity, especially if run in docker.
[^5]: Use with caution. May cause media validating and sending slightly unreliable. Meanwhile, effectively disable webpage title detection for `<iframe>` tags, instead, the title will always be URL hostname.
[^6]: Use with caution. Help cut down network traffic further. If enabled, RSStT no longer fetches media and validates it. Effectively disable long-pic detection and partially disable icon detection.
[^7]: Ref: <https://tortoise-orm.readthedocs.io/en/latest/databases.html>. Supported: `sqlite:` and `postgres://` (also written as `postgresql://`, `postgresql+asyncpg://` or `asyncpg://`).
[^8]: Use with caution. If enabled, the bot manager can bypass the permission check before manipulating any users'/channels'/groups' subscriptions. The command format is like `/sub @username`, `/sub +9999999999` (ordinary user) or `/sub -1009999999999` (channel/group). Should only be used temporarily and be disabled after finishing the manipulation. This option is considered safe for bot users since the bot manager can always manipulate their subscriptions by manipulating the database manually.
[^9]: Only valid when there are more than 1 CPU core, otherwise the process count is always `1`. Enabling multiprocessing may help improve the performance on multicore CPUs if there are tons of subscriptions but consumes more memory. If your VPS comes with multiple cores but the performance of each is poor, you may want to enable this feature.
[^10]: After a user subscribes to a feed, the default monitoring interval is applied.
[^11]: The minimal monitoring interval a user can set for a subscription.
[^12]: The bot manager will not be limited by this value.
[^13]: Once reached the limit, no more subscriptions can be created. However, existing subscriptions will not be removed even if reaching the limit. As a bot manager, you can enable `MANAGER_PRIVILEGED` mode to manually unsubscribe their subscriptions.
[^14]: Counted after decompression, so a small compressed response cannot unpack into gigabytes. All downloads running at the same time share a budget of twice this size.
[^15]: See [Private networks](#private-networks).
[^16]: Initial value only. Once the manager changes it in the admin menu of the bot, the stored value wins. See [Manager options](#manager-options).
[^17]: See [Media privacy](#media-privacy).
[^18]: `json` writes one object per line with the fields `ts`, `level`, `logger`, `msg` and `exc`. In both formats, the bot token, Telegraph tokens and passwords in URLs (`scheme://user:password@`) are replaced with `***`. Colors are off when the output is not a terminal.
[^19]: Experimental. In the `auto` send mode, a post that would go to Telegraph or has a table is sent as one rich message. If Telegram refuses it, the post is sent the usual way.
