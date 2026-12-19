#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Stefan Funke
"""
interlink_exporter.py - Prometheus exporter for the inter.link portal API.

Python 3.11+, standard library only.

Shows our ports and services as inter.link sees them, from their side of the cable.

  * Inventory (every --inventory-interval, default 600s):
      GET /api/v1/service-component/?include_services=true
    Physical ports are the Port components whose component_type is not "Reuse"
    (a "Reuse" Port is the same physical port booked into another service).
    Each physical port lists the services on it in services[].
  * Metrics (every --interval, default 60s):
      GET /api/v1/metric/service-component/<port id>/<metric>?start=&end=&step=60
      GET /api/v1/metric/service/<service id>/<metric>?start=&end=&step=60
    Bandwidth comes as bits/s and is exported as bytes/s (Prometheus base unit).
    The API returns Prometheus query_range style series ([epoch, "value"] pairs,
    1 minute resolution). The newest non-NaN value of each series is exported.

Direction: "received"/"transmitted" are as named by inter.link, i.e. from THEIR
router's point of view. inter.link receive = what we send to them.

Usage:
  interlink_exporter.py [--listen :5405] [--key-file .env] [--once]
  API key: $INTERLINK_API_KEY, or --key-file (bare key or KEY=value line).
"""
import argparse, json, logging, os, re, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0"
API_BASE = "https://portal.inter.link"
log = logging.getLogger("interlink_exporter")

# (api metric path, exported metric name, help)
PORT_METRICS = [
    ("interface-status", "interlink_port_up", "1 if inter.link reports the port interface up."),
    ("light-levels-received", "interlink_port_optical_receive_power_dbm", "Optical power received by inter.link, per lane."),
    ("light-levels-transmitted", "interlink_port_optical_transmit_power_dbm", "Optical power transmitted by inter.link, per lane."),
    ("throughput-bandwidth-received", "interlink_port_receive_bytes_per_second", "Bytes/s received by inter.link on the port."),
    ("throughput-bandwidth-transmitted", "interlink_port_transmit_bytes_per_second", "Bytes/s transmitted by inter.link on the port."),
    ("throughput-packets-received", "interlink_port_receive_packets_per_second", "Packets/s received by inter.link on the port."),
    ("throughput-packets-transmitted", "interlink_port_transmit_packets_per_second", "Packets/s transmitted by inter.link on the port."),
    ("error-received", "interlink_port_receive_errors_per_second", "Receive errors/s on the inter.link port."),
    ("error-transmitted", "interlink_port_transmit_errors_per_second", "Transmit errors/s on the inter.link port."),
    ("discard-received", "interlink_port_receive_discards_per_second", "Receive discards/s on the inter.link port."),
    ("discard-transmitted", "interlink_port_transmit_discards_per_second", "Transmit discards/s on the inter.link port."),
]
SERVICE_METRICS = [
    ("interface-status", "interlink_service_up", "1 if inter.link reports the service interface up."),
    ("throughput-bandwidth-received", "interlink_service_receive_bytes_per_second", "Bytes/s received by inter.link for the service."),
    ("throughput-bandwidth-transmitted", "interlink_service_transmit_bytes_per_second", "Bytes/s transmitted by inter.link for the service."),
    ("throughput-packets-received", "interlink_service_receive_packets_per_second", "Packets/s received by inter.link for the service."),
    ("throughput-packets-transmitted", "interlink_service_transmit_packets_per_second", "Packets/s transmitted by inter.link for the service."),
]
HELP = {name: h for _, name, h in PORT_METRICS + SERVICE_METRICS}
HELP.update({
    "interlink_port_info": "Physical port inventory, value is always 1.",
    "interlink_port_speed_bytes_per_second": "Physical port speed from the inventory.",
    "interlink_service_info": "Service inventory, value is always 1.",
    "interlink_service_speed_bytes_per_second": "service_speed from the inventory (commit or flat rate).",
})


def read_key(env="INTERLINK_API_KEY", key_file=None):
    if os.environ.get(env):
        return os.environ[env].strip()
    if key_file and os.path.exists(key_file):
        for line in open(key_file, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            return line.split("=", 1)[1].strip().strip("'\"") if "=" in line else line
    raise SystemExit(f"no API key: set ${env} or pass --key-file")


class API:
    def __init__(self, key, base=API_BASE, timeout=20):
        self.key, self.base, self.timeout = key, base.rstrip("/"), timeout
        self.lock = threading.Lock()
        self.requests = {}  # result -> count

    def _count(self, result):
        with self.lock:
            self.requests[result] = self.requests.get(result, 0) + 1

    def get(self, path, params=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={
            "X-API-Key": self.key, "Accept": "application/json", "User-Agent": f"interlink-exporter/{VERSION}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            self._count(f"http_{e.code}")
            raise
        except Exception:
            self._count("error")
            raise
        self._count("ok")
        return data

    def components(self):
        return self.get("/api/v1/service-component/", {"include_services": "true"})

    def metric(self, kind, obj_id, metric, seconds=300, step=60, now=None):
        end = now or time.time()
        fmt = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return self.get(f"/api/v1/metric/{kind}/{obj_id}/{metric}",
                        {"start": fmt(end - seconds), "end": fmt(end), "step": step})


# ---------------------------------------------------------------- inventory
def parse_inventory(components):
    """Physical ports and the services on them, from the service-component list."""
    ports, services = [], {}
    for c in components:
        if c.get("response_type") != "Port" or c.get("component_type") == "Reuse":
            continue
        port = {"id": c["id"], "sco": c["sco"], "name": c.get("name") or "",
                "location": c.get("location") or "", "port_type": c.get("port_type") or "",
                "speed_mbps": c.get("port_speed_mbps")}
        ports.append(port)
        for s in c.get("services") or []:
            if s["id"] in services:
                continue
            services[s["id"]] = {
                "id": s["id"], "sid": s["sid"], "port": port["sco"], "name": s.get("name") or "",
                "product": s.get("product_name") or "", "status": s.get("status") or "",
                "customer_reference": s.get("customer_reference") or "",
                "vlan": ",".join(str(v["vlan_id"]) for v in s.get("vlans") or [] if v.get("vlan_id") is not None),
                "speed_mbps": s.get("service_speed"), "location": port["location"]}
    ports.sort(key=lambda p: p["sco"])
    return ports, sorted(services.values(), key=lambda s: s["sid"])


# ---------------------------------------------------------------- samples
def latest_values(resp):
    """[(extra_labels, value)] with the newest non-NaN value per series."""
    series = (resp or {}).get("data") or []
    out = []
    for s in series:
        val = None
        for _, v in reversed(s.get("values") or []):
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if f == f:  # not NaN
                val = f
                break
        if val is None:
            continue
        name = s.get("name") or ""
        m = re.fullmatch(r"Channel (\d+)", name)
        labels = {"channel": m.group(1)} if m else ({"series": name} if len(series) > 1 else {})
        out.append((labels, val))
    return out


class Exporter:
    def __init__(self, api, interval=60, inventory_interval=600, workers=4, window=300):
        self.api, self.interval, self.inventory_interval = api, interval, inventory_interval
        self.workers, self.window = workers, window
        self.ports, self.services = [], []
        self.samples = []  # [(metric, labels, value)]
        self.stats = {"inventory_ts": 0, "collect_ts": 0, "collect_duration": 0, "collect_errors": 0}
        self.lock = threading.Lock()

    def refresh_inventory(self):
        ports, services = parse_inventory(self.api.components())
        if not ports:
            raise RuntimeError("inventory returned no physical ports")
        with self.lock:
            self.ports, self.services = ports, services
            self.stats["inventory_ts"] = time.time()
        log.info("inventory: %d ports, %d services", len(ports), len(services))

    def jobs(self):
        for p in self.ports:
            for path, name, _ in PORT_METRICS:
                yield "service-component", p["id"], path, name, {"port": p["sco"]}
        for s in self.services:
            for path, name, _ in SERVICE_METRICS:
                yield "service", s["id"], path, name, {"service": s["sid"], "port": s["port"]}

    def collect(self, now=None):
        t0 = time.monotonic()
        now = now or time.time()
        errors = 0

        def run(job):
            kind, obj_id, path, name, labels = job
            try:
                resp = self.api.metric(kind, obj_id, path, seconds=self.window, now=now)
                scale = 1 / 8 if name.endswith("_bytes_per_second") else 1  # API delivers bits/s
                return [(name, {**labels, **extra}, v * scale) for extra, v in latest_values(resp)], None
            except Exception as e:
                return [], f"{kind}/{obj_id}/{path}: {e}"

        samples = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for got, err in pool.map(run, list(self.jobs())):
                samples.extend(got)
                if err:
                    errors += 1
                    log.warning("fetch failed %s", err)
        samples += self.inventory_samples()
        with self.lock:
            self.samples = samples
            self.stats.update(collect_ts=time.time(), collect_duration=time.monotonic() - t0, collect_errors=errors)
        return samples

    def inventory_samples(self):
        out = []
        for p in self.ports:
            out.append(("interlink_port_info", {"port": p["sco"], "port_id": str(p["id"]), "name": p["name"],
                                                "location": p["location"], "port_type": p["port_type"]}, 1))
            if p["speed_mbps"] is not None:
                out.append(("interlink_port_speed_bytes_per_second", {"port": p["sco"]}, p["speed_mbps"] * 1e6 / 8))
        for s in self.services:
            out.append(("interlink_service_info", {
                "service": s["sid"], "service_id": str(s["id"]), "port": s["port"], "name": s["name"],
                "product": s["product"], "status": s["status"], "customer_reference": s["customer_reference"],
                "vlan": s["vlan"], "location": s["location"]}, 1))
            if s["speed_mbps"] is not None:
                out.append(("interlink_service_speed_bytes_per_second", {"service": s["sid"], "port": s["port"]},
                            s["speed_mbps"] * 1e6 / 8))
        return out

    def healthy(self, now=None):
        """Healthy while the last collection is younger than 3 intervals."""
        age = (now or time.time()) - self.stats["collect_ts"]
        if not self.stats["collect_ts"]:
            return False, "no collection yet"
        if age > 3 * self.interval:
            return False, f"last collection {age:.0f}s ago"
        return True, f"ok, last collection {age:.0f}s ago, {self.stats['collect_errors']} errors"

    def run_forever(self, stop=None):
        stop = stop or threading.Event()
        next_inventory = 0
        while not stop.is_set():
            t0 = time.monotonic()
            if t0 >= next_inventory:
                try:
                    self.refresh_inventory()
                    next_inventory = t0 + self.inventory_interval
                except Exception as e:
                    log.error("inventory refresh failed: %s", e)
                    next_inventory = t0 + 60  # keep the old inventory, retry soon
            if self.ports:
                self.collect()
                s = self.stats
                log.info("collected %d samples in %.1fs, %d errors", len(self.samples), s["collect_duration"], s["collect_errors"])
            stop.wait(max(1, self.interval - (time.monotonic() - t0)))

    def render(self):
        with self.lock:
            samples, stats, nports, nsvc = list(self.samples), dict(self.stats), len(self.ports), len(self.services)
        reqs = dict(self.api.requests)
        families = {}  # each metric family must be contiguous in the exposition format
        for name, labels, value in samples:
            families.setdefault(name, []).append(fmt_sample(name, labels, value))
        lines = []
        for name, rows in families.items():
            lines += [f"# HELP {name} {HELP.get(name, name)}", f"# TYPE {name} gauge", *rows]
        own = [
            ("interlink_exporter_inventory_ports", "gauge", "Physical ports in the inventory.", [({}, nports)]),
            ("interlink_exporter_inventory_services", "gauge", "Services in the inventory.", [({}, nsvc)]),
            ("interlink_exporter_inventory_timestamp_seconds", "gauge", "Last successful inventory refresh.", [({}, stats["inventory_ts"])]),
            ("interlink_exporter_collect_timestamp_seconds", "gauge", "End of the last metric collection.", [({}, stats["collect_ts"])]),
            ("interlink_exporter_collect_duration_seconds", "gauge", "Duration of the last metric collection.", [({}, stats["collect_duration"])]),
            ("interlink_exporter_collect_errors", "gauge", "Failed metric fetches in the last collection.", [({}, stats["collect_errors"])]),
            ("interlink_exporter_api_requests_total", "counter", "API requests by result.", [({"result": k}, v) for k, v in sorted(reqs.items())]),
        ]
        for name, typ, help_, vals in own:
            lines += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}"]
            lines += [fmt_sample(name, l, v) for l, v in vals]
        return "\n".join(lines) + "\n"


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def fmt_sample(name, labels, value):
    lab = ",".join(f'{k}="{esc(v)}"' for k, v in labels.items())
    return f"{name}{{{lab}}} {value!r}" if lab else f"{name} {value!r}"


# ---------------------------------------------------------------- http
def serve(exporter, host, port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] == "/metrics":
                body, ctype = exporter.render().encode(), "text/plain; version=0.0.4; charset=utf-8"
            elif self.path == "/healthz":
                ok, msg = exporter.healthy()
                body = (msg + "\n").encode()
                self.send_response(200 if ok else 503)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            elif self.path == "/":
                body, ctype = b'<html><body><h1>inter.link exporter</h1><a href="/metrics">metrics</a></body></html>', "text/html"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer((host, port), Handler)
    log.info("listening on %s:%d", host or "*", port)
    httpd.serve_forever()


def main():
    ap = argparse.ArgumentParser(description="Prometheus exporter for the inter.link portal API")
    ap.add_argument("--listen", default=":5405", help="host:port (default :5405)")
    ap.add_argument("--key-file", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    ap.add_argument("--interval", type=int, default=60, help="metric collection interval, seconds")
    ap.add_argument("--inventory-interval", type=int, default=600, help="inventory rescan interval, seconds")
    ap.add_argument("--workers", type=int, default=4, help="parallel API requests")
    ap.add_argument("--once", action="store_true", help="collect once, print metrics, exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    exp = Exporter(API(read_key(key_file=a.key_file)), a.interval, a.inventory_interval, a.workers)
    if a.once:
        exp.refresh_inventory()
        exp.collect()
        print(exp.render(), end="")
        return
    host, _, port = a.listen.rpartition(":")
    threading.Thread(target=exp.run_forever, daemon=True).start()
    serve(exp, host, int(port))


if __name__ == "__main__":
    main()
