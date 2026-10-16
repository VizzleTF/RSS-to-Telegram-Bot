# Deployment Guide

How to install, update, upgrade to 3.0 and monitor the bot with Docker Compose, Helm or from source.
For the shortest path, see the quickstarts in the [README](../README.md). Every setting is listed in [Advanced Settings](advanced-settings.md).

## What you need

- `TOKEN`: message [@BotFather](https://t.me/BotFather), send `/newbot` and copy the token. Nothing else needs to be set in BotFather.
- `MANAGER`: your Telegram user ID. Send any message to [@userinfobot](https://t.me/userinfobot) to get it.
- An amd64 or arm64 machine with about 256 MiB of free memory.

By default only `MANAGER` can use the bot. To open it to everyone, tap 🛠 Admin → 🌍 Open to everyone in the bot, or set `MULTIUSER=1`.

## Docker Compose

The image is `ghcr.io/vizzletf/rss-to-telegram-bot-2`. Tags: `latest` and `X.Y.Z` for releases, `dev` for the development branch, `sha-<commit>` for every build.

### Install

Follow the [README quickstart](../README.md#quickstart-docker-compose). The files end up like this:

```
rsstt/
├── compose.yaml
├── .env          # TOKEN, MANAGER and other settings, see .env.sample
└── config/       # SQLite database and Telegram session, owned by uid 1000
```

The container runs as uid 1000 with a read-only file system. Only `./config` and `/tmp` are writable.

### Update

```sh
docker compose pull
docker compose up -d
```

The bot upgrades its database on start. Back up `config/` before a major version update. Coming from a version before 3.0, read [Upgrade to 3.0](#upgrade-to-30) first.

### Use PostgreSQL

Set `DATABASE_URL` in `.env`:

```sh
DATABASE_URL=postgres://user:password@host:5432/rsstt
```

If the database is on your LAN or on the Docker host, nothing else is needed: the private network block applies to feeds, not to the database.

## Kubernetes (Helm)

The chart is published to `oci://ghcr.io/vizzletf/charts/rss-to-telegram-bot`. It needs Helm 3.18 or newer.

### Install

Follow the [README quickstart](../README.md#quickstart-kubernetes-helm). To keep the token in the chart values instead of a Secret you made:

```sh
helm install rsstt oci://ghcr.io/vizzletf/charts/rss-to-telegram-bot -n rsstt --create-namespace \
  --set secret.TOKEN='123456789:AAE...' --set secret.MANAGER=123456789
```

### What the chart sets up

| Resource | Default | Values |
|---|---|---|
| Deployment | 1 replica, `Recreate` strategy, non-root, read-only root file system | `resources`, `env`, `extraEnv`, `nodeSelector` |
| Secret | Built from `secret`. Skipped when `existingSecret` is set | `secret`, `existingSecret` |
| PersistentVolumeClaim | 1 GiB, kept on `helm uninstall` | `persistence.*` |
| NetworkPolicy | Egress to DNS and the public internet only, no ingress | `networkPolicy.*` |
| Service, ServiceMonitor | Off | `service.enabled`, `serviceMonitor.enabled` |

Values in `env` win over the same keys in the Secret. Pods restart on their own when the chart's Secret changes. When you change an `existingSecret`, run `kubectl rollout restart`.

### Use PostgreSQL

Put `DATABASE_URL` into the Secret and let the NetworkPolicy reach the database.

A database at a fixed private IP:

```yaml
networkPolicy:
  allowedCIDRs: [10.0.0.5/32]
```

A database inside the cluster, for example in namespace `db`:

```yaml
networkPolicy:
  extraEgress:
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: db
      ports:
        - port: 5432
          protocol: TCP
```

### Update and uninstall

Coming from a version before 3.0, read [Upgrade to 3.0](#upgrade-to-30) first.

```sh
helm upgrade rsstt oci://ghcr.io/vizzletf/charts/rss-to-telegram-bot -n rsstt --reuse-values
helm uninstall rsstt -n rsstt  # the PVC stays; delete it by hand to drop the data
```

## Upgrade to 3.0

This applies to fork versions before 3.0 and to the upstream image `rongronggg9/rss-to-telegram`.

### Back up the config folder first

The backup is required. On first start, 3.0 upgrades the Telegram session (`bot.session`, Telethon schema 7 to 8) and the database (migrations 5 to 7 from upstream v2.10.0, 6 and 7 from earlier fork builds). Older versions cannot read them, so the only way back is to restore the backup.

Docker Compose:

```sh
docker compose down
cp -a config config.bak
```

Helm: snapshot the volume if your storage class supports it. Otherwise stop the bot first, since a copy of a running bot's database can be inconsistent, and copy the volume through a temporary pod:

```sh
kubectl -n rsstt scale deploy/rsstt-rss-to-telegram-bot --replicas=0
kubectl -n rsstt run rsstt-backup --image=busybox:1.37 --restart=Never --overrides='{"spec":{"containers":[{"name":"rsstt-backup","image":"busybox:1.37","command":["sleep","3600"],"volumeMounts":[{"name":"config","mountPath":"/config"}]}],"volumes":[{"name":"config","persistentVolumeClaim":{"claimName":"rsstt-rss-to-telegram-bot"}}]}}'
kubectl -n rsstt wait --for=condition=Ready pod/rsstt-backup
kubectl -n rsstt exec rsstt-backup -- tar -C / -cf - config > config.bak.tar
kubectl -n rsstt delete pod rsstt-backup
```

Leave the bot stopped. `helm upgrade` brings it back to one replica.

### What changes

| Change | What to do |
|---|---|
| Only `MANAGER` can use the bot: `MULTIUSER` defaults to `0`, it was `1` | If others use your bot, set `MULTIUSER=1` or tap 🛠 Admin → 🌍 Open to everyone. Until then, guests keep getting posts but cannot manage their subscriptions. On start, the log warns how many subscriptions they have |
| Feeds on private addresses are blocked | Add their networks to `NETWORK_ALLOWLIST`, see [Private networks](advanced-settings.md#private-networks). The log has one ERROR per blocked host. After 100 failed checks a feed is deactivated |
| Subscriptions that required a forum topic but had none are paused (migration 6) | They received nothing before either. Pick a topic in the feed card (📍 Topic) and resume the feed |
| Environment variables win over `.env` | The log line `Ignored in "<path>"` lists the keys of a `.env` file that the environment overrides |
| The container runs as uid 1000, not root | Give old data to uid 1000: `sudo chown -R 1000:1000 config`. On Kubernetes use `fsGroup: 1000`, the chart sets it |
| New files in `config/` get mode 0600, folders 0700 | Run backup tools that read the folder as uid 1000 or root |
| On stop, the bot sends pending posts for up to 5 s and quits after 25 s at most | Allow 30 s to stop. `compose.yaml` sets `stop_grace_period: 30s`, the chart sets `terminationGracePeriodSeconds: 30`. `SIGTERM` now exits with code 0, it was 143 |
| A second bot on the same config folder exits with code 1 | Stop the old container or pod before you start a new one. The chart's `Recreate` strategy does this |
| On first start, and again whenever its profile or command lists change, the bot sets its own About text, description and default admin rights | What you set for them in BotFather is overwritten |

### Move from the fork's old Helm chart (0.1.x)

The new chart rejects the old values (`config.*`, `advancedConfig.*`, `healthCheck`, `replicaCount`), so `--reuse-values` fails. Upgrade with `--reset-values` and pass the settings again:

```sh
helm get values rsstt -n rsstt   # shows what you set in the old chart
helm upgrade rsstt oci://ghcr.io/vizzletf/charts/rss-to-telegram-bot -n rsstt --reset-values \
  --set secret.TOKEN='123456789:AAE...' --set secret.MANAGER=123456789
```

- `config.token`, `config.manager` and `config.telegraphToken` become `secret.TOKEN`, `secret.MANAGER` and `secret.TELEGRAPH_TOKEN`.
- `advancedConfig.databaseUrl`, `apiId`, `apiHash`, `tProxy` and `rProxy` go into `secret` as `DATABASE_URL`, `API_ID`, `API_HASH`, `T_PROXY` and `R_PROXY`.
- `advancedConfig.multiuser`, `cronSecond`, `errorLoggingChat` and `debug` go into `env` as `MULTIUSER`, `CRON_SECOND`, `ERROR_LOGGING_CHAT` and `DEBUG`.

The upgrade removes the old chart's Secret. If you use `existingSecret`, point it at a Secret you created yourself. The PVC keeps its name, so the data stays.

### Move from the upstream image

If you ran `rongronggg9/rss-to-telegram` with Docker Compose, your data keeps working:

1. Stop the bot and back up `config/` as shown above.
2. Give the data to uid 1000:

   ```sh
   sudo chown -R 1000:1000 config
   ```

3. Replace your old `docker-compose.yml` with the new [compose.yaml](../compose.yaml) and move your env variables into `.env`.
4. Start it:

   ```sh
   docker compose up -d
   ```

## Health checks and metrics

The bot serves HTTP on `PORT` (8848 in the image). The probes answer with short JSON that names the failed check. Other paths redirect to the repository.

| Path | 200 when | 503 when |
|---|---|---|
| `/healthz` | Start-up is still running (up to 5 min), or the feed scheduler ticked in the last 180 s. The 180 s clock starts when start-up ends | No tick for 180 s (`stale`), or start-up not finished in 5 min (`stuck`) |
| `/readyz` | Start-up is done, the bot is connected to Telegram and the database answers `SELECT 1` within 2 s | Any of these checks fails |
| `/metrics` | Always. Prometheus text format | Never |

Docker uses `/healthz` for the container health status. The Helm chart uses `/healthz` for the startup and liveness probes and `/readyz` for readiness. To scrape `/metrics` with the Prometheus Operator, set `serviceMonitor.enabled=true`.

### Metrics

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `rsstt_build_info` | gauge | `version` | Always 1 |
| `rsstt_uptime_seconds` | gauge | | Seconds since start |
| `rsstt_subscriptions` | gauge | `state`: `1` active, `0` paused | Subscriptions |
| `rsstt_feeds` | gauge | `state`: `1` active, `0` deactivated | Feeds |
| `rsstt_feed_checks_total` | counter | `result`: `updated`, `not_updated`, `cached`, `empty`, `skipped`, `failed` | Feed checks |
| `rsstt_posts_sent_total` | counter | | Posts delivered |
| `rsstt_posts_failed_total` | counter | `reason`, for example `retry`, `expired`, `blocked` | Failed deliveries. `retry` means the post will be sent again |
| `rsstt_topic_fallback_total` | counter | | Posts sent to General because their forum topic is closed or deleted |
| `rsstt_outbox_pending` | gauge | | Deliveries in the outbox: being sent now or waiting for a retry |
| `rsstt_monitor_events_total`, `rsstt_notifier_events_total` | counter | `event` | Internal task events |
| `rsstt_monitor_in_progress`, `rsstt_notifier_in_progress` | gauge | | Tasks running now |

The subscription and feed counts are cached for 30 s.

## Verify the image signature

Release images and charts are signed with [cosign](https://docs.sigstore.dev/) keyless signing:

```sh
cosign verify ghcr.io/vizzletf/rss-to-telegram-bot-2:latest \
  --certificate-identity-regexp '^https://github.com/VizzleTF/RSS-to-Telegram-Bot-2/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Run from source

You need Python 3.14. To render tables as images (`TABLE_TO_IMAGE=1`), install a CJK font, for example `sudo apt install fonts-wqy-microhei` on Debian or Ubuntu.

```sh
git clone https://github.com/VizzleTF/RSS-to-Telegram-Bot-2.git
cd RSS-to-Telegram-Bot-2
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.sample .env  # then fill in TOKEN and MANAGER
.venv/bin/python -u telegramRSSbot.py
```

The config folder is `./config`. To use another one, pass `-c /path/to/config`. `-h` lists all arguments.
