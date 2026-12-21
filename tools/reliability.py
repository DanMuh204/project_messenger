import asyncio
from types import SimpleNamespace
from lab import ORIGIN, REPORTS, require


def smoke(c, split=False):
    import smoke_tests

    async def execute(*cmd):
        if cmd[:3] == ("exec", "-T", "postgres"):
            pod = (
                c.get("clusters.postgresql.cnpg.io", "pg-chat")["status"][
                    "currentPrimary"
                ]
                if split
                else c.primary()
            )
            return c.call("exec", pod, "-c", "postgres", "--", *cmd[3:]).stdout
        require(cmd[0] == "logs", "Unsupported operation")
        return c.call("logs", "deployment/consumer", "--tail=1000").stdout

    args = SimpleNamespace(base_url=ORIGIN, output=REPORTS / "smoke.json")
    asyncio.run(smoke_tests.run(args, execute))
    checks = [
        ("chat", "pg6-rw", 5432, True),
        ("delivery", "mq6", 5672, True),
        ("delivery", "pg6-rw", 5432, False),
        ("chat", "mq6", 5672, False),
    ]
    if split:
        checks = checks[1::2] + [
            (app, "pg-" + d + "-rw", 5432, app in allowed)
            for d, allowed in [("auth", {"auth"}), ("chat", {"chat", "outbox"})]
            for app in ("auth", "chat", "outbox", "delivery")
        ]
    for app, host, port, allowed in checks:
        code = f"""import socket
addr=socket.gethostbyname('{host}')
try:
    socket.create_connection((addr,{port}),timeout=3).close()
    print('connected')
except TimeoutError:
    print('timeout')"""
        answer = c.call(
            "exec", "deployment/" + app, "--", "python", "-c", code
        ).stdout.strip()
        require(
            answer == ("connected" if allowed else "timeout"),
            f"Network failure {app} -> {host}",
        )
        print(app, host, answer)
