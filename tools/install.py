"""Fresh deployment directly onto two independent CloudNativePG clusters."""

import base64
import secrets
import subprocess as sp
from credentials import configs, prepare_secrets
from workloads import bootstrap, policies, workloads
from migration_sql import migration_sql
from kube import ROOT, documents
from lab import NAME, CONTROL, require, until
from databases import (
    DOMAINS,
    apps,
    clusters,
    split_policies,
    split_cron,
    primary,
    ready,
    password,
)
from balancing import rollout


def database(c, domain):
    pod = primary(c, domain)
    db, role = domain + "_db", domain + "_app"
    reader = "reader-" + domain
    if not c.call(
        "get", "secret", reader, "--ignore-not-found", "-o", "name"
    ).stdout.strip():
        c.apply(
            dict(
                apiVersion="v1",
                kind="Secret",
                metadata=dict(name=reader, namespace="messenger"),
                data=dict(
                    password=base64.b64encode(
                        secrets.token_urlsafe(32).encode()
                    ).decode()
                ),
            )
        )
    for user, key in [(role, domain + "-db"), ("step6_reader", reader)]:
        if c.sql(f"SELECT 1 FROM pg_roles WHERE rolname='{user}'", pod=pod) != "1":
            pw = password(c, key)
            c.sql(f"CREATE ROLE {user} LOGIN PASSWORD '{pw}'", pod=pod)
    if c.sql(f"SELECT 1 FROM pg_database WHERE datname='{db}'", pod=pod) != "1":
        c.sql(f"CREATE DATABASE {db} OWNER {role}", pod=pod)
    c.sql(f"REVOKE ALL ON DATABASE {db} FROM PUBLIC", pod=pod)


def migrate(c):
    root = ROOT / "infra/postgres/migrations"
    for d in DOMAINS:
        db, pod = d + "_db", primary(c, d)
        folder = root / "auth" if d == "auth" else root
        for path in sorted(folder.glob("*.sql")):
            name = path.relative_to(root).as_posix()
            print(d, name)
            sql = migration_sql(name, path.read_text())
            print(c.sql(f"SET ROLE {d}_app;\n" + sql, db, pod))
        c.sql(
            f"GRANT CONNECT ON DATABASE {db} TO step6_reader; "
            "GRANT USAGE ON SCHEMA public TO step6_reader; "
            "GRANT SELECT ON ALL TABLES IN SCHEMA public TO step6_reader; "
            "GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO step6_reader;",
            db,
            pod,
        )


def provision(c):
    c.verify()
    c.apply(documents("infra/k8s/base/namespace.yaml"))
    api = c.get("service", "kubernetes", "-n", "default")["spec"]["clusterIP"]
    slices = c.get(
        "endpointslices", "-n", "default", "-l", "kubernetes.io/service-name=kubernetes"
    )
    ips = {api} | {
        ip
        for item in slices["items"]
        for ep in item["endpoints"]
        for ip in ep["addresses"]
    }
    require(len(ips) > 1, "No Kubernetes API endpoints")
    rules = {r["metadata"]["name"]: r for r in policies(ips)}
    rules.pop("allow-postgres")
    rules.update({r["metadata"]["name"]: r for r in split_policies(ips)})
    c.apply(list(rules.values()))
    prepare_secrets(c, ROOT / "dev-secrets/step6")
    digest = configs(c)
    c.apply(
        [
            s
            for s in documents("infra/k8s/base/services.yaml")
            if s["metadata"]["name"] in ("auth", "chat", "delivery", "proxy", "redis")
        ]
    )
    c.apply(
        [
            d
            for d in documents("infra/k8s/base/infrastructure.yaml")
            if d["kind"] == "Deployment"
        ]
    )
    resources = [*clusters(), documents("infra/step6/clusters.yaml")[1]]
    until(lambda: c.apply(resources) is None, 120, "operator admission")
    tag = sp.check_output(["git", "rev-parse", "--short=12", "HEAD"], text=True).strip()
    for app in ("chat", "auth", "delivery"):
        image = f"messenger-{app}:{tag}"
        sp.check_call(["docker", "build", "-t", image, str(ROOT / "services" / app)])
        sp.check_call(
            ["kind", "load", "docker-image", "--name", NAME, "--nodes", CONTROL, image]
        )
    for d in DOMAINS:
        until(lambda: ready(c, d), 600, "standby " + d, 5)
        database(c, d)
    migrate(c)
    until(
        lambda: c.get("sts", "mq6-server")["status"].get("readyReplicas") == 3,
        600,
        "RabbitMQ",
        5,
    )
    bootstrap(c)
    c.apply(split_cron(tag))
    items = {a["metadata"]["name"]: a for a in workloads(tag, digest)}
    items.update({a["metadata"]["name"]: a for a in apps(tag)})
    c.apply(list(items.values()))
    for app in ["redis", *items]:
        rollout(c, app)
