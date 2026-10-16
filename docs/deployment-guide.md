# Deployment Guide

How to install, update and run the bot with Docker Compose, Helm or from source.
For the shortest path, see the quickstarts in the [README](../README.md). Every setting is listed in [Advanced Settings](advanced-settings.md).

## What you need

- `TOKEN`: message [@BotFather](https://t.me/BotFather), send `/newbot` and copy the token.
  To use the bot in inline mode, also send `/setinline` and pick a placeholder text.
- `MANAGER`: your Telegram user ID. Send any message to [@userinfobot](https://t.me/userinfobot) to get it.
- An amd64 or arm64 machine with about 256 MiB of free memory.

By default only `MANAGER` can use the bot. Set `MULTIUSER=1` to open it to everyone.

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

The bot upgrades its database on start. Back up `config/` before a major version update.

### Move from the upstream image

If you ran `rongronggg9/rss-to-telegram`, your data keeps working. The new image runs as a non-root user, so fix the owner of the data first:

1. Stop the bot and back up the data:

   ```sh
   docker compose down
   cp -a config config.bak
   ```

2. Give the data to uid 1000:

   ```sh
   sudo chown -R 1000:1000 config
   ```

3. Download the new [compose.yaml](../compose.yaml) next to the old file and move your env variables into `.env`.
   The old default was `MULTIUSER=1`. Add `MULTIUSER=1` to `.env` if other people use your bot.

4. Start it:

   ```sh
   docker compose up -d
   ```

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

```sh
helm upgrade rsstt oci://ghcr.io/vizzletf/charts/rss-to-telegram-bot -n rsstt --reuse-values
helm uninstall rsstt -n rsstt  # the PVC stays; delete it by hand to drop the data
```

## Health checks and metrics

The bot serves HTTP on `PORT` (8848 in the image):

| Path | Returns 200 when |
|---|---|
| `/healthz` | The event loop and the feed scheduler are alive |
| `/readyz` | The bot is connected to Telegram, the database answers and start-up is done |
| `/metrics` | Always. Prometheus text format |

Docker uses `/healthz` for the container health status. The Helm chart uses `/healthz` for the startup and liveness probes and `/readyz` for readiness.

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
