"""HTTPS and RBAC overlay for the local Step 7 lab."""

import argparse, base64, hashlib, ipaddress, json, os, re, secrets, ssl, subprocess, tempfile
import httpx
from argon2 import PasswordHasher
from balancing import pods, rollout
from databases import primary, ready
from lab import Lab, NAME, CONTROL, WORKERS, ROOT, require, until
from kube import configmap
from certificates import HOME, issue, save

ORIGIN = "https://127.0.0.1:8001"
DIR = ROOT / "infra/step8"


def tls():
    return ssl.create_default_context(cafile=str(HOME / "ca.pem"))


def configuration(dns, mode):
    cfg = (ROOT / "infra/step7/haproxy.cfg").read_text().replace("__CLUSTER_DNS__", dns)
    block = "    http-request deny deny_status 403 if { src -f /usr/local/etc/haproxy/blocked-ips.lst }"
    if mode == "forwarded-demo":
        block += """
    http-request deny deny_status 403 if { req.hdr_cnt(x-forwarded-for) gt 1 }
    http-request deny deny_status 403 if { req.hdr_ip(x-forwarded-for) -f /usr/local/etc/haproxy/blocked-ips.lst }"""
    block += "\n    http-request del-header X-Forwarded-For"
    bind = " ssl crt /run/tls/server.pem ssl-min-ver TLSv1.2"
    return (
        cfg.replace("bind :8000", "bind :8000" + bind + "\n" + block)
        .replace("bind 127.0.0.1:8404", "bind 127.0.0.1:8404" + bind)
        .replace("/auth/ /users/", "/auth/ /users/ /admin/")
        .replace(
            "/auth/login /auth/register",
            "/auth/login /auth/register /auth/change-password",
        )
    )


def secret(c, name, key, raw):
    c.apply(
        dict(
            apiVersion="v1",
            kind="Secret",
            metadata=dict(name=name, namespace="messenger"),
            data={key: base64.b64encode(raw).decode()},
        )
    )


def patch(c, app, container, sidecars=(), **spec):
    c.call(
        "patch",
        "deployment",
        app,
        "--type=strategic",
        "-p",
        json.dumps(
            {
                "spec": {
                    "template": {
                        "spec": dict(spec, containers=[dict(name=app, **container), *sidecars])
                    }
                }
            }
        ),
    )
    rollout(c, app)


def filtered(cfg):
    # Keep the original per-login protection on the public socket.
    start = cfg.index("    http-response set-header")
    if "frontend metrics" in cfg:
        raise ValueError("Duplicate metrics frontend")
    return cfg[:start] + """    http-request deny deny_status 404 if { path /metrics }
    http-request set-header X-Waf-Source %[src]
    default_backend inspection

backend inspection
    server waf 127.0.0.1:18081

frontend inspected
    bind 127.0.0.1:18082
    no log
    acl ws path /ws
    acl auth path_beg /auth/ /users/ /admin/
""" + cfg[start:]


def proxy(c, mode, waf_image=None):
    if not waf_image:
        spec = c.get("deployment", "proxy")["spec"]["template"]["spec"]
        waf_image = next((x["image"] for x in spec["containers"] if x["name"] == "waf"), None)
    dns = c.get("service", "kube-dns", "-n", "kube-system")["spec"]["clusterIP"]
    cfg = configuration(dns, mode)
    sidecars = []
    if waf_image:
        cfg = filtered(cfg).replace("option httplog", 'log-format "%ci %ST %B %Tt"')
        if any(x["name"] == "waf" and x.get("ports") for x in
               c.get("deployment", "proxy")["spec"]["template"]["spec"]["containers"]):
            cfg += """
frontend metrics
    bind :8405
    no log
    http-request use-service prometheus-exporter if { path /metrics }
    http-request deny
"""
        sidecars.append(dict(
            name="waf", image=waf_image, imagePullPolicy="IfNotPresent",
            securityContext=dict(runAsNonRoot=True, readOnlyRootFilesystem=True,
                                 allowPrivilegeEscalation=False, capabilities=dict(drop=["ALL"])),
            resources=dict(requests=dict(cpu="30m", memory="32Mi"),
                           limits=dict(cpu="500m", memory="256Mi")),
        ))
    blocked = "".join(
        str(ipaddress.ip_network(x.strip())) + "\n"
        for x in (DIR / "blocked-ips.lst").read_text().splitlines()
        if x.strip()
    )
    bundle = (HOME / "server.pem").read_bytes()
    digest = hashlib.sha256(cfg.encode() + blocked.encode() + bundle).hexdigest()[:12]
    with tempfile.TemporaryDirectory(dir=HOME) as tmp:
        from pathlib import Path

        path = Path(tmp)
        (path / "server.pem").write_bytes(bundle)
        (path / "blocked-ips.lst").write_text(blocked)
        (path / "check.cfg").write_text(
            cfg.replace("/run/tls/", "/cfg/").replace(
                "/usr/local/etc/haproxy/", "/cfg/"
            )
        )
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--user",
                "0",
                "-v",
                str(path) + ":/cfg:ro",
                "haproxy:3.2-alpine",
                "haproxy",
                "-c",
                "-f",
                "/cfg/check.cfg",
            ],
            check=True,
        )
    secret(c, "proxy-tls", "server.pem", bundle)
    c.apply(
        configmap(
            "proxy-security",
            {"haproxy.cfg": cfg, "blocked-ips.lst": blocked, "mode": mode},
        )
    )
    patch(
        c,
        "proxy",
        dict(
            volumeMounts=[dict(name="tls", mountPath="/run/tls", readOnly=True)],
            env=[dict(name="CONFIG_REVISION", value=digest)],
        ),
        sidecars=sidecars,
        volumes=[
            dict(name="tls", secret=dict(secretName="proxy-tls")),
            dict(name="config", configMap=dict(name="proxy-security")),
        ],
    )

    def live():
        try:
            with httpx.Client(verify=tls(), trust_env=False) as client:
                return client.get(ORIGIN + "/hello").status_code == 200
        except httpx.HTTPError:
            return False

    until(live, 90, "HTTPS ready")


def bootstrap(c, name):
    pod = primary(c, "auth")

    def sql(q):
        return c.sql(q, "auth_db", pod)

    if sql("SELECT count(*) FROM users WHERE role='admin' AND is_active") != "0":
        return
    require(re.fullmatch("[a-z0-9_]{3,32}", name), "Invalid bootstrap username")
    require(
        not sql(f"SELECT 1 FROM users WHERE username='{name}'"),
        "Name occupied, choose --admin",
    )
    password = secrets.token_urlsafe(24)
    hashed = PasswordHasher().hash(password)
    save("initial-password", password.encode())
    secret(c, "admin-bootstrap", "password", password.encode())
    sql(f"""INSERT INTO users(user_id,username,password_hash,role,must_change_password)
          VALUES(gen_random_uuid(),'{name}','{hashed}','admin',true)""")
    print("Temporary password:", HOME / "initial-password")


def deploy(c, mode, name, waf=False):
    require(
        len(pods(c)) == 2 and all(ready(c, d) for d in ("auth", "chat")),
        "Step 7 required",
    )
    if waf:
        current = c.get("configmap", "proxy-security")["data"]
        require("ssl crt" in current["haproxy.cfg"], "Deploy Step 8 TLS first")
        mode = mode or current["mode"]
    issue("issue")
    tag = (
        "s8-"
        + subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"], cwd=ROOT, text=True
        ).strip()
    )
    builds = [("chat", WORKERS), ("auth", [CONTROL])]
    if waf:
        builds.append(("waf", [CONTROL]))
    for app, nodes in builds:
        image = f"messenger-{app}:{tag}"
        subprocess.run(
            ["docker", "build", "-t", image, str(ROOT / "services" / app)], check=True
        )
        for node in nodes:
            subprocess.run(
                [
                    "kind",
                    "load",
                    "docker-image",
                    "--name",
                    NAME,
                    "--nodes",
                    node,
                    image,
                ],
                check=True,
            )
    bootstrap(c, name)
    # Switch the entry point before enabling any administrative operation.
    if not waf:
        proxy(c, mode)
    for app in ["delivery", "auth", "chat"]:
        container = {}
        if app != "delivery":
            container["image"] = f"messenger-{app}:{tag}"
        if app != "chat":
            env = {"APP_ORIGIN": ORIGIN}
            if app == "auth":
                env.update(
                    COOKIE_SECURE="true", MESSENGER_RBAC="1", ACCESS_TOKEN_SECONDS="900"
                )
            container["env"] = [dict(name=k, value=v) for k, v in env.items()]
        patch(c, app, container)
    if waf:
        proxy(c, mode, "messenger-waf:" + tag)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "action",
        choices=["deploy", "issue", "rotate", "revoke", "acl", "cleanup", "smoke"],
    )
    p.add_argument("--waf", action="store_true")
    p.add_argument("--admin", default="admin")
    p.add_argument("--mode", choices=["source", "forwarded-demo"])
    args = p.parse_args()
    os.umask(0o077)
    if args.action == "smoke":
        import reliability, lab

        os.environ["SSL_CERT_FILE"] = str(HOME / "ca.pem")
        reliability.ORIGIN = ORIGIN
        lab.REPORTS.mkdir(exist_ok=True)
        lab = Lab()
        lab.verify()
        reliability.smoke(lab, split=True)
        raise SystemExit
    if args.action == "issue":
        issue("issue")
    else:
        c = Lab()
        c.verify()
        if args.action == "deploy":
            deploy(c, args.mode if args.waf else args.mode or "source", args.admin, args.waf)
        elif args.action == "cleanup":
            require(
                c.sql(
                    "SELECT count(*) FROM users WHERE role='admin' AND is_active AND NOT must_change_password",
                    "auth_db",
                    primary(c, "auth"),
                )
                != "0",
                "Change initial password first",
            )
            c.call("delete", "secret", "admin-bootstrap", "--ignore-not-found")
            (HOME / "initial-password").unlink(missing_ok=True)
        else:
            mode = args.mode or c.get("configmap", "proxy-security")["data"]["mode"]
            if args.action != "acl":
                issue(args.action)
            proxy(c, mode)
