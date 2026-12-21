"""Install the security logging overlay after Step 10."""
import hashlib
import json
from pathlib import Path
import subprocess as sp
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "infra/logging"
NAME = "messenger-step6"
NS = "security-logs"
K = ["kubectl", "--context", "kind-" + NAME]
APPS = {"auth": "auth", "chat": "chat", "delivery": "delivery", "proxy": "waf"}


def manifests():
    yield dict(apiVersion="v1", kind="Namespace", metadata=dict(name=NS))
    for name, file in (("loki", "loki.yaml"), ("security-rules", "rules.yaml"),
                       ("alloy", "config.alloy")):
        yield dict(apiVersion="v1", kind="ConfigMap", metadata=dict(name=name, namespace=NS),
                   data={file: (DIR/file).read_text()})
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(DIR.iterdir()) if p.is_file()))
    for item in yaml.safe_load_all((DIR/"stack.yaml").read_text()):
        if item["kind"] == "Deployment":
            item["spec"]["template"]["metadata"]["annotations"] = {"config-hash": digest.hexdigest()}
        yield item
    yield dict(apiVersion="v1", kind="ConfigMap",
               metadata=dict(name="security-dashboard", namespace="monitoring",
                             labels={"grafana_dashboard": "1"}),
               data={"security.json": (DIR/"dashboard.json").read_text()})


def deploy():
    sp.check_call(K + ["-n", "monitoring", "get", "deployment/mon-grafana"])
    tag = sp.check_output(["git", "rev-parse", "--short=12", "HEAD"], cwd=ROOT, text=True).strip()
    images = {}
    for app in APPS.values():
        image = f"messenger-{app}:s11-{tag}"
        sp.check_call(["docker", "build", "-t", image, str(ROOT/"services"/app)])
        images[app] = image
    sp.check_call(["kind", "load", "docker-image", "--name", NAME, *images.values()])
    for item in manifests():
        sp.run(K + ["apply", "-f", "-"], input=json.dumps(item), text=True, check=True)
    for service in ("loki", "alloy"):
        sp.check_call(K + ["-n", NS, "rollout", "status", "deployment/"+service, "--timeout=5m"])
    for deployment, app in APPS.items():
        cmd = K + ["-n", "messenger"]
        sp.check_call(cmd + ["set", "image", "deployment/"+deployment, app+"="+images[app]])
        sp.check_call(cmd + ["rollout", "status", "deployment/"+deployment, "--timeout=5m"])


if __name__ == "__main__":
    if sys.argv[1:] == ["render"]:
        print(yaml.safe_dump_all(manifests()))
    elif sys.argv[1:] == ["deploy"]:
        deploy()
    else:
        sys.exit("Usage: python tools/security_logs.py render|deploy")
