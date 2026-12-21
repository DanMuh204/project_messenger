"""Reversible maintenance operations for one verified local cluster."""

import json
from kube import LABEL
from lab import PG, require, until
from databases import KIN, ready

DEPLOY = {
    n: "messenger" for n in "auth chat delivery outbox consumer redis proxy".split()
}
DEPLOY.update(grafana="monitoring", alloy="security-logs", loki="security-logs")
CUSTOM = ("prometheus", "alertmanager")
NAMES = sorted([*DEPLOY, *CUSTOM, "pg-auth", "pg-chat", "rabbitmq"])


def target(c, name, instance=None, role=None):
    require(name in NAMES, "Unknown component")
    require(role is None or name.startswith("pg-"), "Role only for PostgreSQL")
    require(not (role and instance), "Choose role or instance")
    if instance is not None:
        limit = {"chat": 2, "rabbitmq": 3, "pg-chat": 2, "pg-auth": 2}.get(name, 0)
        require(1 <= instance <= limit, "Invalid instance (numbering starts at 1)")
    item = dict(name=name, instance=instance, role=role)
    if name.startswith("pg-"):
        cluster = c.get(KIN, name)
        flags = cluster["metadata"].get("annotations", {})
        require(
            not flags.get("cnpg.io/fencedInstances")
            and flags.get("cnpg.io/hibernation") != "on",
            "Cluster already in maintenance",
        )
        require(ready(c, name[3:]), "Both replicas must be synchronized")
        pods = sorted(
            p["metadata"]["name"] for p in c.get("pods", "-l", PG + "=" + name)["items"]
        )
        require(len(pods) == 2, "Wait for two PostgreSQL pods")
        primary = cluster["status"]["currentPrimary"]
        require(primary in pods, "Primary changing")
        if role:
            item["pod"] = (
                primary if role == "primary" else next(p for p in pods if p != primary)
            )
        elif instance:
            item["pod"] = pods[instance - 1]
    elif name == "rabbitmq":
        item["pods"] = [
            "mq6-server-" + str(i) for i in ([instance - 1] if instance else range(3))
        ]
        require(
            c.get("sts", "mq6-server")["status"].get("readyReplicas") == 3,
            "RabbitMQ degraded",
        )
    else:
        ns = DEPLOY.get(name, "monitoring")
        kind = name if name in CUSTOM else "deployment"
        if name in CUSTOM:
            (resource,) = c.get(kind, "-n", ns)["items"]
        else:
            resource = c.get(
                kind, "mon-grafana" if name == "grafana" else name, "-n", ns
            )
        count = resource["spec"].get("replicas", 1)
        require(count > 0, "Already scaled to zero")
        item.update(
            ns=ns, resource=kind + "/" + resource["metadata"]["name"], count=count
        )
        if instance:
            pods = sorted(
                p["metadata"]["name"]
                for p in c.get("pod", "-l", LABEL + "=chat")["items"]
            )
            require(
                len(pods) == count == 2
                and resource["status"].get("readyReplicas") == 2,
                "Wait for both Chat pods",
            )
            item["pod"] = pods[instance - 1]
    return item


def change(c, item, on):
    name = item["name"]
    if name.startswith("pg-"):
        key = "cnpg.io/fencedInstances" if "pod" in item else "cnpg.io/hibernation"
        value = json.dumps([item["pod"]]) if "pod" in item else "on"
        old = c.get(KIN, name)["metadata"].get("annotations", {}).get(key)
        if not on or old is not None:
            c.call(
                "annotate", KIN, name, key + ("-" if on else "=" + value), "--overwrite"
            )
        if on:
            until(lambda: ready(c, name[3:]), 480, "synchronous standby", 4)
        elif "pod" in item:
            c.call(
                "wait",
                "pod/" + item["pod"],
                "--for=condition=Ready=false",
                "--timeout=180s",
            )
        else:
            until(
                lambda: not c.get("pods", "-l", PG + "=" + name)["items"],
                300,
                "hibernation",
                3,
            )
    elif name == "rabbitmq":
        pods = item["pods"]
        if not item["instance"]:
            count = 3 if on else 0
            c.call(
                "patch",
                "rabbitmqcluster/mq6",
                "--type=merge",
                "-p",
                json.dumps({"spec": {"replicas": count}}),
            )

            def scaled():
                sts = c.get("sts", "mq6-server")
                return (
                    sts["spec"]["replicas"] == count
                    and sts["status"].get("readyReplicas", 0) == count
                    and len(c.get("pods", "-l", "app.kubernetes.io/name=mq6")["items"])
                    == count
                )

            until(scaled, 480, "RabbitMQ", 4)
            return
        for pod in pods:
            c.call(
                "exec",
                pod,
                "-c",
                "rabbitmq",
                "--",
                "rabbitmqctl",
                "start_app" if on else "stop_app",
                timeout=180,
            )
        for pod in pods:
            c.call(
                "wait",
                "pod/" + pod,
                "--for=condition=Ready=" + str(on).lower(),
                "--timeout=240s",
            )
        if on:
            until(
                lambda: all(len(q["online"]) == 3 for q in c.queues().values()),
                240,
                "queue membership",
                4,
            )
    else:
        ns, resource = item["ns"], item["resource"]
        count = item["count"] if on else int(bool(item["instance"]))
        if not on and item["instance"]:
            c.call(
                "annotate",
                "pod/" + item["pod"],
                "controller.kubernetes.io/pod-deletion-cost=-1000",
                "--overwrite",
            )
        c.call(
            "patch",
            resource,
            "-n",
            ns,
            "--type=merge",
            "-p",
            json.dumps({"spec": {"replicas": count}}),
        )
        if name in CUSTOM:

            def settled():
                pods = c.get("pods", "-n", ns, "-l", "app.kubernetes.io/name=" + name)[
                    "items"
                ]
                return len(pods) == count and all(
                    any(
                        x["type"] == "Ready" and x["status"] == "True"
                        for x in p.get("status", {}).get("conditions", [])
                    )
                    for p in pods
                )

            until(settled, 300, name, 3)
        else:
            c.call("rollout", "status", resource, "-n", ns, "--timeout=300s")
            if not on and item["instance"]:
                until(
                    lambda: (
                        not c.call(
                            "get",
                            "pod/" + item["pod"],
                            "--ignore-not-found",
                            "-o",
                            "name",
                        ).stdout.strip()
                    ),
                    60,
                    "Check Chat pod selection and run enable chat",
                )
