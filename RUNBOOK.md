# Runbook: interlink-exporter with Docker Compose

The exporter runs as one container: `python:3.13-slim`, non-root (uid 10001), read-only root filesystem, no capabilities. It listens on port 5405 and serves `/metrics` and `/healthz`. The API key reaches it as a compose secret, so it never appears in the image, the environment or `docker inspect`.

## 1. Prerequisites

- Docker Engine with the compose plugin (`docker compose version`).
- Outbound HTTPS to `portal.inter.link`.
- Inbound TCP 5405 (inter.link ASN) from the Prometheus server only (firewall). Say TCP explicitly: corosync uses UDP 5404-5405.
- An inter.link API key (portal, API keys).

## 2. First deployment

```sh
sudo mkdir -p /opt/interlink-metrics && cd /opt/interlink-metrics
# copy the repo contents here (git clone / rsync of the interlink-metrics directory)

# API key as a secret file. The file holds the bare key on one line.
sudo install -d -m 700 secrets
sudo sh -c 'cat > secrets/interlink_api_key'     # paste the key, Enter, Ctrl-D
sudo chown 10001 secrets/interlink_api_key && sudo chmod 400 secrets/interlink_api_key
```

Do not put a bare-key `.env` in this directory on the production host. Compose reads `.env` in the project directory for variable substitution, and a line without `NAME=` can make it fail. The `.env` is only for running the script directly on a dev box.

Build and start:

```sh
docker compose build
docker compose up -d
```

## 3. Verify

```sh
docker compose ps                          # STATUS shows (healthy) after about 90s
docker compose logs --tail 20              # "inventory: 3 ports, 7 services", "collected N samples ... 0 errors"
curl -s localhost:5405/healthz             # ok, last collection 12s ago, 0 errors
curl -s localhost:5405/metrics | grep -E '^interlink_(port_up|exporter_inventory)'
```

Expected: one `interlink_port_up` per physical port with value `1.0` and `interlink_exporter_collect_errors 0`.

## 4. Prometheus

```yaml
scrape_configs:
  - job_name: interlink
    scrape_interval: 60s
    scrape_timeout: 10s
    static_configs:
      - targets: ['<exporter-host>:5405']
```

Suggested alerts:

```yaml
groups:
  - name: interlink
    rules:
      - alert: InterlinkExporterStale
        expr: time() - interlink_exporter_collect_timestamp_seconds > 300 or up{job="interlink"} == 0
        for: 5m
      - alert: InterlinkExporterFetchErrors
        expr: interlink_exporter_collect_errors > 0
        for: 15m
      - alert: InterlinkPortDown
        expr: interlink_port_up == 0
        for: 2m
      - alert: InterlinkServiceDown
        expr: interlink_service_up == 0
        for: 2m
```

## 5. Operations

| task | command |
|---|---|
| logs | `docker compose logs -f` |
| restart | `docker compose restart` |
| stop | `docker compose down` |
| update | `git pull` (or copy new files), then `docker compose build && docker compose up -d` |
| rollback | `git checkout <previous commit>`, then `docker compose build && docker compose up -d` |
| rotate API key | create a new key in the portal, overwrite `secrets/interlink_api_key`, `docker compose up -d --force-recreate`, check `/healthz`, delete the old key in the portal |
| one-shot debug run | `docker compose run --rm --no-deps interlink-exporter --once` (an ENTRYPOINT arg, prints all metrics and exits) |

New ports or services need no action: the inventory is rescanned every 10 minutes.

## 6. Troubleshooting

- **`/healthz` 503 "no collection yet" for more than 2 minutes**: the first inventory failed. Logs show `inventory refresh failed`. Check outbound HTTPS and the key.
- **`api_requests_total{result="http_401"}` or `http_403`**: the key is wrong, revoked or expired. Rotate it (above).
- **`result="http_429"`**: inter.link is rate limiting. Each cycle makes about 11 requests per port plus 5 per service (68 at the moment). Lower `--workers`, or raise `--interval` by adding `command: ["--interval", "120"]` to the service in `compose.yaml`.
- **`permission denied` on `/run/secrets/interlink_api_key`**: the secret file must be readable by uid 10001 (`chown 10001`).
- **Single series missing for one minute**: a single fetch failed. The series is dropped instead of showing a stale value, and `collect_errors` counts it. It is fine if it comes back on the next cycle.
