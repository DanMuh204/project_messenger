"""Resumable installation and maintenance with local, cluster-bound state."""

import json
import os
import signal
import socket
import subprocess as sp
import sys
import time

import httpx
from components import change, target, DEPLOY, CUSTOM
from install import migrate, provision
from lab import NAME, CONTROL, WORKERS, CTX, Lab, until, require, ROOT
from databases import primary, checkpoint, ready
from security import tls, ORIGIN
from balancing import deploy, rollout

NODES = [CONTROL, *sorted(WORKERS)]
PORTS = [3000, 9090, 9093]
ORDER = [
    "proxy",
    "chat",
    "auth",
    "outbox",
    "delivery",
    "consumer",
    "redis",
    "rabbitmq",
    "pg-auth",
    "pg-chat",
]


def tool(name, *args):
    sp.check_call([sys.executable, str(ROOT / "tools" / (name + ".py")), *args])


def node_ids():
    result = {}
    for node in NODES:
        uid, label = sp.check_output(
            [
                "docker",
                "inspect",
                "--format",
                '{{.Id}} {{index .Config.Labels "io.x-k8s.kind.cluster"}}',
                node,
            ],
            text=True,
        ).split()
        require(label == NAME, "Unexpected kind node")
        result[node] = uid
    return result


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def live():
    try:
        return (
            httpx.get(
                ORIGIN + "/hello", verify=tls(), trust_env=False, timeout=4
            ).status_code
            == 200
        )
    except httpx.HTTPError:
        return False


class Manager:
    def __init__(self, home):
        self.home = home
        self.file = home / "state.json"
        self.state = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.off = self.state.setdefault("disabled", {})
        self.c = Lab()

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.file)

    def verify(self):
        self.c.verify()
        uid = self.c.get("namespace", "messenger")["metadata"]["uid"]
        require(self.state.get("uid", uid) == uid, "Different namespace UID")
        self.state["uid"] = uid
        self.save()

    def tunnels(self, start):
        commands = {
            "metrics": (
                [sys.executable, str(ROOT / "tools/technical.py"), "access"],
                PORTS[:2],
            ),
            "alerts": (
                [
                    "kubectl",
                    "--context",
                    CTX,
                    "-n",
                    "monitoring",
                    "port-forward",
                    "--address=127.0.0.1",
                    "svc/alertmanager-operated",
                    "9093:9093",
                ],
                PORTS[2:],
            ),
        }
        for key, (cmd, ports) in commands.items():
            pid = self.state.get(key)

            def owned():
                if not pid:
                    return False
                ps = sp.run(
                    ["ps", "-ww", "-p", str(pid), "-o", "command="],
                    capture_output=True,
                    text=True,
                )
                return ps.returncode == 0 and " ".join(cmd[1:]) in ps.stdout

            if owned():
                if start and all(map(listening, ports)):
                    continue
                os.kill(pid, signal.SIGTERM)
                until(lambda: not owned(), 20, "stop " + key)
            self.state.pop(key, None)
            self.save()
            if start:
                require(
                    not any(map(listening, ports)),
                    f"Ports {ports} occupied. Close previous port forwards.",
                )
                with (self.home / (key + ".log")).open("a") as log:
                    p = sp.Popen(
                        cmd,
                        start_new_session=True,
                        stdin=sp.DEVNULL,
                        stdout=log,
                        stderr=log,
                    )
                self.state[key] = p.pid
                self.save()
                until(
                    lambda: p.poll() is None and all(map(listening, ports)),
                    30,
                    "see " + str(log.name),
                )
        if start:
            print(
                ORIGIN,
                "https://127.0.0.1:3000 https://127.0.0.1:9090 http://127.0.0.1:9093",
            )

    def install(self):
        c = self.c
        clusters = sp.check_output(["kind", "get", "clusters"], text=True).split()
        if "phase" not in self.state:
            require(
                NAME not in clusters,
                "Existing cluster. Use status to inspect it. Install will not overwrite it.",
            )
            for p in [8001, *PORTS]:
                require(not listening(p), f"Port {p} busy")
            self.state["phase"] = 0
            self.save()
        if not self.state["phase"]:
            if NAME not in clusters:
                tool("cluster_setup")
            else:
                c.verify()
                require(
                    not c.call(
                        "get", "ns", "messenger", "--ignore-not-found", "-o", "name"
                    ).stdout.strip(),
                    "Existing application detected",
                )
                tool("cluster_setup", "--resume")
            self.state.update(nodes=node_ids(), phase=1)
            self.save()
        require(node_ids() == self.state["nodes"], "Different Docker nodes")
        require(
            not self.off and not self.state.get("stopped"),
            "Run start or enable --all first",
        )
        c.verify()
        stages = [
            ("PostgreSQL, RabbitMQ, services", lambda: provision(c)),
            ("HAProxy", lambda: deploy(c)),
            ("TLS + RBAC", lambda: tool("security", "deploy", "--mode", "source")),
            ("WAF", lambda: tool("security", "deploy", "--waf")),
            ("Backup", lambda: checkpoint(c)),
            ("Monitoring", lambda: tool("technical", "deploy")),
            ("Security logs", lambda: tool("security_logs", "deploy")),
        ]
        for i, (label, action) in enumerate(stages, 1):
            if self.state["phase"] > i:
                continue
            print("Installing", label, flush=True)
            with (self.home / "install.log").open("a") as log:
                print(time.ctime(), label, file=log)
            action()
            self.state["phase"] = i + 1
            self.save()
        self.verify()
        until(live, 120, "HTTPS")
        self.tunnels(True)
        print(
            "admin: ~/.messenger-step8/initial-password   CA: ~/.messenger-step8/ca.pem"
        )

    def disable(self, name, instance=None, role=None, auto=False):
        require(name not in self.off, "Already disabled. Use enable first.")
        item = target(self.c, name, instance, role)
        item.update(auto=auto, pending=True)
        self.off[name] = item
        self.save()
        change(self.c, item, False)
        item["pending"] = False
        self.save()
        print("Disabled", item)

    def enable(self, name, instance=None, role=None):
        require(name in self.off, "Not disabled by this CLI")
        item = self.off[name]
        require(
            instance in (None, item["instance"]) and role in (None, item["role"]),
            "Different selection",
        )
        change(self.c, item, True)
        del self.off[name]
        self.save()
        print("Enabled", name)

    def stop(self):
        c = self.c
        require(
            not any(n in ORDER and not v["auto"] for n, v in self.off.items()),
            "Run enable --all before full shutdown so the backup and drain can finish",
        )
        self.tunnels(False)
        for name in ORDER:
            if name in self.off:
                require(
                    not self.off[name]["pending"],
                    "Incomplete stop. Run start to recover.",
                )
                continue
            if name == "outbox":
                until(
                    lambda: (
                        c.sql(
                            "SELECT count(*) FROM outbox_events WHERE published_at IS NULL",
                            "chat_db",
                            primary(c, "chat"),
                        )
                        == "0"
                    ),
                    180,
                    "drain Outbox",
                    3,
                )
                checkpoint(c)
            self.disable(name, auto=True)
        self.state["stopped"] = True
        self.save()
        sp.check_call(["docker", "stop", "-t", "90", *reversed(NODES)])

    def start(self):
        for node in NODES:
            if (
                sp.check_output(
                    ["docker", "inspect", "--format", "{{.State.Running}}", node],
                    text=True,
                ).strip()
                == "true"
            ):
                continue
            sp.check_call(["docker", "start", node])
        until(lambda: self.c.verify() is None, 240, "Kubernetes", 4)
        self.c.call("wait", "node", "--all", "--for=condition=Ready", "--timeout=300s")
        self.verify()
        for name in reversed(ORDER):
            if self.off.get(name, {}).get("auto"):
                self.enable(name)
        self.state["stopped"] = False
        self.save()
        if not self.off:
            for d in ["auth", "chat"]:
                until(lambda: ready(self.c, d), 480, "replication " + d, 4)
            for name in ORDER[:7]:
                rollout(self.c, name)
            until(live, 180, "HTTPS", 3)
            self.tunnels(True)

    def status(self, name):
        print("Disabled:", self.off)
        if self.state.get("stopped"):
            print("Stopped or partially stopped. Run start.")
            return
        self.c.verify()
        for ns in (
            ["messenger", "monitoring", "security-logs"]
            if not name
            else [DEPLOY.get(name, "monitoring" if name in CUSTOM else "messenger")]
        ):
            res = self.c.call("get", "pods", "-n", ns, "-o", "wide").stdout
            print(ns)
            print(
                "\n".join(
                    line
                    for line in res.splitlines()
                    if not name
                    or line.startswith("NAME")
                    or ("mq6" if name == "rabbitmq" else name) in line.split()[0]
                )
            )
        for d in ["auth", "chat"]:
            if name in (None, "pg-" + d) and "pg-" + d not in self.off:
                print(d, primary(self.c, d), "sync:", ready(self.c, d))
        if not name:
            print("HTTPS", live(), "Monitoring ports", {p: listening(p) for p in PORTS})


def dispatch(a, home):
    m = Manager(home)
    cmd = a.command
    if cmd == "disabled":
        print(json.dumps(m.off, indent=2))
        return
    if cmd == "install":
        return m.install()
    if cmd == "status":
        return m.status(a.name)
    if "nodes" not in m.state:
        # Attach only to a fully deployed local lab with the expected resources.
        m.c.verify()
        m.c.get("deployment", "alloy", "-n", "security-logs")
        m.c.get("deployment", "proxy")
        m.state.update(nodes=node_ids(), phase=8)
        m.verify()
    require(node_ids() == m.state["nodes"], "Different Docker nodes")
    if cmd == "start":
        return m.start()
    m.verify()
    if cmd == "stop":
        m.stop()
    elif cmd == "restart":
        if a.name:
            m.disable(a.name)
            m.enable(a.name)
        else:
            m.stop()
            m.start()
    elif cmd == "enable":
        for name in reversed(list(m.off)) if a.all else [a.name]:
            m.enable(name, a.instance, a.role)
    elif cmd == "disable":
        m.disable(a.name, a.instance, a.role)
    elif cmd == "migrate":
        migrate(m.c)
    elif cmd == "backup":
        checkpoint(m.c)
    elif cmd == "monitoring":
        m.tunnels(True)
    elif cmd == "check":
        m.tunnels(True)
        tool("security", "smoke")
        tool("check_metrics")
        tool("check_logs")
