# interlink-metrics

Prometheus exporter for the inter.link portal API. It shows our physical ports and every service on them as inter.link sees them, from their side of the cable: interface status, optical levels, throughput, errors and discards.

- Every 10 minutes it rescans the inventory (ports and the services on each port), so new or removed ports and services show up without config changes.
- Every 60 seconds it fetches the latest value of every metric and serves it on `/metrics`.

Python 3.11+, standard library only.

## Install on a new host

For production with Docker Compose see [RUNBOOK.md](RUNBOOK.md). Without Docker:

1. Copy the directory to `/opt/interlink-metrics`.
2. Put the API key in `/opt/interlink-metrics/.env`, either as the bare key or as `INTERLINK_API_KEY=...`. Make it readable only by the service user:
   ```
   useradd --system --no-create-home interlink-exporter
   chown interlink-exporter: /opt/interlink-metrics/.env && chmod 600 /opt/interlink-metrics/.env
   ```
3. Test once. This runs one full collection and prints the metrics:
   ```
   sudo -u interlink-exporter python3 /opt/interlink-metrics/interlink_exporter.py --once --key-file /opt/interlink-metrics/.env
   ```
4. Install and start the service:
   ```
   cp interlink-exporter.service /etc/systemd/system/
   systemctl daemon-reload && systemctl enable --now interlink-exporter
   curl -s localhost:5405/metrics | head
   ```
5. Add it to Prometheus:
   ```yaml
   - job_name: interlink
     scrape_interval: 60s
     static_configs:
       - targets: ['exporter-host:5405']
   ```

## Options

| option | default | |
|---|---|---|
| `--listen` | `:5405` | listen address |
| `--key-file` | `.env` next to the script | used if `$INTERLINK_API_KEY` is not set |
| `--interval` | 60 | metric collection, seconds |
| `--inventory-interval` | 600 | inventory rescan, seconds |
| `--workers` | 4 | parallel API requests |
| `--once` | | collect once, print, exit |

## Metrics

Direction is inter.link's: `receive` is what their router receives, i.e. what we send. Throughput is in bytes/s. The API delivers bits/s (as the portal shows), computed from a byte counter, so dividing by 8 gives back their exact byte rate. In Grafana use the "bytes/sec(SI)" unit, or multiply by 8 for bits.

Per physical port (label `port`, e.g. `SCO12971`):

- `interlink_port_info{port,port_id,name,location,port_type}`
- `interlink_port_speed_bytes_per_second`
- `interlink_port_up`
- `interlink_port_optical_{receive,transmit}_power_dbm{channel}`
- `interlink_port_{receive,transmit}_bytes_per_second`
- `interlink_port_{receive,transmit}_packets_per_second`
- `interlink_port_{receive,transmit}_errors_per_second`
- `interlink_port_{receive,transmit}_discards_per_second`

Per service (labels `service`, e.g. `SID1758`, and `port`):

- `interlink_service_info{service,service_id,port,name,product,status,customer_reference,vlan,location}`
- `interlink_service_speed_bytes_per_second`
- `interlink_service_up`
- `interlink_service_{receive,transmit}_bytes_per_second`
- `interlink_service_{receive,transmit}_packets_per_second`

A live sample of the output is in [sample_metrics.prom](sample_metrics.prom). `/healthz` returns 200 while the last collection is younger than 3 intervals, else 503.

Exporter health: `interlink_exporter_inventory_{ports,services,timestamp_seconds}`, `interlink_exporter_collect_{timestamp_seconds,duration_seconds,errors}`, `interlink_exporter_api_requests_total{result}`.

Example queries:

```
# port utilisation in percent
100 * interlink_port_receive_bytes_per_second / interlink_port_speed_bytes_per_second
# traffic per service with its customer reference
interlink_service_receive_bytes_per_second * on(service) group_left(customer_reference) interlink_service_info
# exporter has not collected for 5 minutes
time() - interlink_exporter_collect_timestamp_seconds > 300
```

## Tests

```
python3 -m unittest test_interlink_exporter
```

## Grafana

Import `grafana-dashboard.json` (Dashboards, New, Import) and pick the Prometheus data source. Everything is driven by the inventory metrics:

- Variables `port` (from `interlink_port_info`) and `service` (from `interlink_service_info`, filtered by port), both multi-select with All.
- Overview: port and service status, exporter health, status history (flaps), port and service inventory tables.
- One row per port, repeated: throughput (rx up, tx down), throughput per service with product and customer reference, utilisation, packets, optical power per lane, errors and discards.
- One row per service, repeated: throughput, packets, utilisation as % of the service speed, status.

New ports and services appear on their own after the next inventory scan. Throughput is shown in bits/s (`bytes * 8`). To change the dashboard, edit `make_dashboard.py` and run `python3 make_dashboard.py grafana-dashboard.json`.

## License
* SPDX-License-Identifier: BSD-3-Clause
* Copyright (c) 2026 Your Name
* This project is licensed under the BSD 3-Clause License. See the [LICENSE](LICENSE) file for details.
