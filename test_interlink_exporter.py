"""Offline tests: python3 -m unittest test_interlink_exporter"""
import re, unittest
import interlink_exporter as ie


def port(cid, sco, ctype, services):
    return {"response_type": "Port", "id": cid, "sco": sco, "component_type": ctype, "name": f"rack {sco}",
            "location": "BER3-DE", "port_type": "10G-LR (SFP+)", "port_speed_mbps": 10000, "services": services}


def svc(sid_num, vlan, ref=None):
    return {"id": sid_num, "sid": f"SID{sid_num}", "name": f"svc {sid_num}", "status": "Live",
            "product_name": "IP-Access", "service_speed": 1000, "customer_reference": ref,
            "vlans": [{"vlan_type": "Tagged", "vlan_id": vlan}]}


COMPONENTS = [
    {"response_type": "VLAN", "id": 1, "sco": "SCO1", "component_type": "Bundle"},
    port(10, "SCO10", "Bundle", [svc(100, 42), svc(101, 700, 'he said "hi"')]),
    port(11, "SCO11", "Reuse", [svc(101, 700)]),  # same physical port booked into another service
    port(12, "SCO12", "Bundle", [svc(102, 77)]),
]


def series(name, values):
    return {"name": name, "values": values}


class FakeAPI:
    def __init__(self, fail=()):
        self.fail, self.calls, self.requests = set(fail), [], {}

    def components(self):
        return COMPONENTS

    def metric(self, kind, obj_id, metric, seconds=300, step=60, now=None):
        self.calls.append((kind, obj_id, metric))
        if (kind, obj_id, metric) in self.fail:
            raise OSError("boom")
        if metric.startswith("light-levels"):
            return {"data": [series("Channel 0", [[1, "-3.5"]]), series("Channel 1", [[1, "-4.0"]])]}
        return {"data": [series("x", [[1, "5"], [2, "7.5"], [3, "NaN"]])]}


class TestInventory(unittest.TestCase):
    def test_physical_ports_and_services(self):
        ports, services = ie.parse_inventory(COMPONENTS)
        self.assertEqual([p["sco"] for p in ports], ["SCO10", "SCO12"])
        self.assertEqual([(s["sid"], s["port"], s["vlan"]) for s in services],
                         [("SID100", "SCO10", "42"), ("SID101", "SCO10", "700"), ("SID102", "SCO12", "77")])


class TestLatest(unittest.TestCase):
    def test_skips_nan_and_labels_channels(self):
        self.assertEqual(ie.latest_values({"data": [series("x", [[1, "1"], [2, "NaN"]])]}), [({}, 1.0)])
        self.assertEqual(ie.latest_values({"data": [series("Channel 3", [[1, "-2"]])]}), [({"channel": "3"}, -2.0)])
        self.assertEqual(ie.latest_values({"data": [series("x", [])]}), [])
        self.assertEqual(ie.latest_values({}), [])

    def test_multiple_unnamed_series(self):
        got = ie.latest_values({"data": [series("a", [[1, "1"]]), series("b", [[1, "2"]])]})
        self.assertEqual(got, [({"series": "a"}, 1.0), ({"series": "b"}, 2.0)])


class TestExporter(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI(fail={("service", 102, "interface-status")})
        self.exp = ie.Exporter(self.api, workers=2)
        self.exp.refresh_inventory()
        self.exp.collect(now=1_800_000_000)

    def test_job_count(self):
        self.assertEqual(len(self.api.calls), 2 * len(ie.PORT_METRICS) + 3 * len(ie.SERVICE_METRICS))
        self.assertEqual(self.exp.stats["collect_errors"], 1)

    def test_render(self):
        out = self.exp.render()
        self.assertIn('interlink_port_receive_bytes_per_second{port="SCO10"} 0.9375', out)
        self.assertIn('interlink_port_optical_receive_power_dbm{port="SCO12",channel="1"} -4.0', out)
        self.assertIn('interlink_service_up{service="SID100",port="SCO10"} 7.5', out)
        self.assertNotIn('interlink_service_up{service="SID102"', out)  # failed fetch is dropped, not stale
        self.assertIn('customer_reference="he said \\"hi\\""', out)
        self.assertIn("interlink_exporter_collect_errors 1", out)

    def test_healthy(self):
        ts = self.exp.stats["collect_ts"]
        self.assertTrue(self.exp.healthy(now=ts + 60)[0])
        self.assertFalse(self.exp.healthy(now=ts + 181)[0])
        self.assertFalse(ie.Exporter(self.api).healthy()[0])

    def test_families_contiguous(self):
        names = [re.match(r"[a-z_]+", l).group(0) for l in self.exp.render().splitlines() if not l.startswith("#")]
        blocks = [n for i, n in enumerate(names) if i == 0 or names[i - 1] != n]
        self.assertEqual(len(blocks), len(set(blocks)))


class TestKey(unittest.TestCase):
    def test_bare_and_assignment(self):
        import os, tempfile
        os.environ.pop("INTERLINK_API_KEY", None)
        for content, want in [("abc.def\n", "abc.def"), ("# c\nINTERLINK_API_KEY='xyz'\n", "xyz")]:
            with tempfile.NamedTemporaryFile("w", delete=False) as f:
                f.write(content)
            self.assertEqual(ie.read_key(key_file=f.name), want)
            os.unlink(f.name)


if __name__ == "__main__":
    unittest.main()
