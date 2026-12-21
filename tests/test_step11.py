import io
import json
import runpy
import unittest
from contextlib import redirect_stdout
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "infra/logging"


class SecurityLogs(unittest.TestCase):
    def test_event_contract(self):
        paths = list((ROOT/"services").glob("*/*/audit_events.py"))
        self.assertEqual(len(paths), 3)
        for path in paths:
            emit = runpy.run_path(str(path))["audit_event"]
            with redirect_stdout(io.StringIO()) as buf:
                emit("access_denied", "failure", status=401)
            entry = json.loads(buf.getvalue())
            self.assertEqual(entry["service"], path.parents[1].name)
            self.assertEqual(entry["category"], "security")
            self.assertEqual(set(entry), {"category", "service", "event", "event_id",
                                          "result", "timestamp", "status"})

    def test_manifests(self):
        items = list(runpy.run_path(str(ROOT/"tools/security_logs.py"))["manifests"]())
        role, = [item for item in items if item["kind"] == "Role"]
        self.assertEqual(role["metadata"]["namespace"], "messenger")
        self.assertEqual({r for rule in role["rules"] for r in rule["resources"]},
                         {"pods", "pods/log"})
        self.assertEqual(sum(i["kind"] == "NetworkPolicy" for i in items), 3)
        dashboard = json.loads((DIR/"dashboard.json").read_text())
        self.assertTrue(all(p["datasource"]["uid"] == "security-loki" for p in dashboard["panels"]))
        self.assertEqual(len(yaml.safe_load((DIR/"rules.yaml").read_text())["groups"][0]["rules"]), 4)


if __name__ == "__main__":
    unittest.main()
