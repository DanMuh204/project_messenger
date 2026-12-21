"""Install the replicated stack only in the Step 6 kind lab."""

import base64
import copy
import re
from kube import documents, LABEL
from lab import PG, MQ, CONTROL, ORIGIN, require

DB = {PG: "pg6"}
BUS = {MQ: "mq6"}
APP = lambda role: {"app.kubernetes.io/part-of": "messenger", LABEL: role}


def policies(api_ips):
    rules = documents("infra/k8s/network-policies/policies.yaml")
    by_name = {p["metadata"]["name"]: p["spec"] for p in rules}
    dns = copy.deepcopy(by_name["allow-migrate"]["egress"][-1])
    for p in rules:
        spec = p["spec"]
        for selector in [spec["podSelector"]] + [
            peer["podSelector"]
            for e in spec.get("egress", [])
            for peer in e["to"]
            if "podSelector" in peer
        ]:
            role = selector.get("matchLabels", {}).get(LABEL)
            if role in ("postgres", "rabbitmq"):
                selector["matchLabels"] = DB if role == "postgres" else BUS
    for role, match, ports, ns, management in [
        ("postgres", DB, [5432, 8000], "cnpg-system", [8000, 9187]),
        ("rabbitmq", BUS, [4369, 25672, 6000, 5672], "rabbitmq-system", [15672, 15692]),
    ]:
        s = by_name["allow-" + role]
        peer = {"podSelector": {"matchLabels": match}}
        tcp = [{"port": p, "protocol": "TCP"} for p in ports]
        s["ingress"].extend(
            [
                {"from": [peer], "ports": tcp},
                {
                    "from": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {"kubernetes.io/metadata.name": ns}
                            }
                        }
                    ],
                    "ports": [{"port": p} for p in management],
                },
            ]
        )
        s["egress"] = [
            dns,
            {"to": [peer], "ports": tcp},
            {
                "to": [{"ipBlock": {"cidr": ip + "/32"}} for ip in sorted(api_ips)],
                "ports": [{"port": 443}, {"port": 6443}],
            },
        ]
    backup = copy.deepcopy(
        next(p for p in rules if p["metadata"]["name"] == "allow-migrate")
    )
    backup["metadata"]["name"] = "allow-backup"
    backup["spec"]["podSelector"]["matchLabels"] = APP("backup")
    by_name["allow-postgres"]["ingress"].append(
        {
            "from": [{"podSelector": {"matchLabels": APP("backup")}}],
            "ports": [{"port": 5432}],
        }
    )
    return rules + [backup]


def workloads(tag, digest):
    apps = documents("infra/k8s/base/apps.yaml")
    for app in apps:
        pod = app["spec"]["template"]
        # The crash experiment can temporarily remove every endpoint on a victim
        # worker. Keep single-instance HTTP clients outside those three workers.
        pod["spec"]["nodeSelector"] = {"kubernetes.io/hostname": CONTROL}
        pod["spec"]["tolerations"] = [
            {
                "key": "node-role.kubernetes.io/control-plane",
                "operator": "Exists",
                "effect": "NoSchedule",
            }
        ]
        if app["metadata"]["name"] in ("auth", "chat"):
            probe = pod["spec"]["containers"][0]["readinessProbe"]
            probe.update(periodSeconds=2, failureThreshold=2)
        if app["metadata"]["name"] == "proxy":
            pod["metadata"]["annotations"] = {"messenger/config-hash": digest}
        for container in pod["spec"]["containers"]:
            container["image"] = container["image"].replace(":step5", ":" + tag)
            env = {x["name"]: x for x in container.get("env", [])}
            for key, value in [
                ("PGHOST", "pg6-rw"),
                ("APP_ORIGIN", ORIGIN),
                ("RABBITMQ_HOST", "mq6"),
            ]:
                if key in env:
                    env[key]["value"] = value
            if "RABBITMQ_HOST" in env:
                container["env"].append(
                    {"name": "MESSENGER_QUEUE_TYPE", "value": "quorum"}
                )
    return apps


def bootstrap(c):
    def password(name):
        token = base64.b64decode(c.get("secret", name)["data"]["password"]).decode()
        require(
            re.fullmatch("[A-Za-z0-9_-]{30,}", token), "Unexpected credential format"
        )
        return token

    pod = "mq6-server-0"
    if "messenger" not in c.mq(pod, "list_vhosts", "name").split():
        c.mq(pod, "add_vhost", "messenger")
    if "messenger" not in c.mq(pod, "list_users").split():
        c.call(
            "exec",
            "-i",
            pod,
            "-c",
            "rabbitmq",
            "--",
            "sh",
            "-ec",
            'read -r pw; rabbitmqctl add_user messenger "$pw"',
            input=password("broker") + "\n",
        )
    c.mq(pod, "set_permissions", "-p", "messenger", "messenger", ".*", ".*", ".*")
