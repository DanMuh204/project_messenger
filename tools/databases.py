"""Split database manifests and backup configuration."""

import base64
import copy
import re

from workloads import policies, workloads, DB
from kube import LABEL, documents
from lab import PG, require
import backups as backup

KIN = "clusters.postgresql.cnpg.io"
DOMAINS = {
    "auth": ("users", "refresh_sessions"),
    "chat": ("dialogs", "messages", "outbox_events"),
}
WRITERS = ("proxy", "chat", "auth", "outbox")


def clusters():
    for domain in DOMAINS:
        pg = documents("infra/step6/clusters.yaml")[0]
        pg["metadata"]["name"] = "pg-" + domain
        pg["spec"]["instances"] = 2
        # With a single standby, prefer availability during replica rebuild.
        pg["spec"]["postgresql"]["synchronous"] = dict(
            method="any", number=1, dataDurability="preferred"
        )
        yield pg


def split_policies(ips):
    rules = policies(ips)
    original = next(p for p in rules if p["metadata"]["name"] == "allow-postgres")
    for domain in DOMAINS:
        target = {PG: "pg-" + domain}
        allowed = {"auth"} if domain == "auth" else {"chat", "outbox"}
        policy = copy.deepcopy(original)
        policy["metadata"]["name"] = "allow-pg-" + domain
        spec = policy["spec"]
        spec["podSelector"]["matchLabels"] = target
        spec["ingress"] = [
            rule
            for rule in spec["ingress"]
            if all(
                peer.get("podSelector", {}).get("matchLabels", {}).get(LABEL)
                in allowed | {"backup", None}
                for peer in rule["from"]
            )
        ]
        for direction, key in [("ingress", "from"), ("egress", "to")]:
            for rule in spec[direction]:
                for peer in rule[key]:
                    if peer.get("podSelector", {}).get("matchLabels") == DB:
                        peer["podSelector"]["matchLabels"] = target
        yield policy
    for policy in rules:
        role = policy["spec"]["podSelector"].get("matchLabels", {}).get(LABEL)
        if role in {"auth", "chat", "outbox", "backup"}:
            domains = (
                list(DOMAINS)
                if role == "backup"
                else ["auth" if role == "auth" else "chat"]
            )
            for rule in policy["spec"]["egress"]:
                if any(
                    p.get("podSelector", {}).get("matchLabels") == DB
                    for p in rule["to"]
                ):
                    rule["to"] = [
                        {"podSelector": {"matchLabels": {PG: "pg-" + d}}}
                        for d in domains
                    ]
            yield policy


def apps(tag):
    for item in workloads(tag, ""):
        role = item["metadata"]["name"]
        if role in ("chat", "auth", "outbox"):
            container = item["spec"]["template"]["spec"]["containers"][0]
            host = next(e for e in container["env"] if e["name"] == "PGHOST")
            host["value"] = "pg-auth-rw" if role == "auth" else "pg-chat-rw"
            yield item


def primary(c, d):
    return c.get(KIN, "pg-" + d)["status"]["currentPrimary"]


def ready(c, d):
    pg = c.get(KIN, "pg-" + d)["status"]
    return (
        pg.get("readyInstances") == 2
        and c.sql(
            "SELECT count(*) FROM pg_stat_replication WHERE state='streaming' "
            "AND sync_state IN ('sync','quorum')",
            pod=primary(c, d),
        )
        == "1"
    )


def password(c, name):
    value = base64.b64decode(c.get("secret", name)["data"]["password"]).decode()
    require(re.fullmatch("[A-Za-z0-9_-]{30,}", value), "Unexpected secret format")
    return value


def counts(c, d, pod):
    return [
        c.sql("SELECT count(*) FROM " + table, d + "_db", pod) for table in DOMAINS[d]
    ]


def split_cron(tag):
    cron = backup.cron(tag)
    container = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
    env = [e for e in container["env"] if e["name"] not in ("PGHOST", "PGPASSWORD")]
    for d in DOMAINS:
        env.append(
            dict(
                name=d.upper() + "_PASSWORD",
                valueFrom=dict(secretKeyRef=dict(name="reader-" + d, key="password")),
            )
        )
    container["env"] = env
    script = container["command"][2]
    require(script.count("    pg_dump ") == 1, "Unexpected backup command")
    container["command"][2] = script.replace(
        "    pg_dump ",
        """    case "$db" in
        auth) export PGHOST=pg-auth-rw PGPASSWORD="$AUTH_PASSWORD" ;;
        chat) export PGHOST=pg-chat-rw PGPASSWORD="$CHAT_PASSWORD" ;;
    esac
    pg_dump """,
    )
    return cron


def checkpoint(c):
    path = backup.create(c)
    print("Verified isolated restore:", backup.restore(path))
    return path
