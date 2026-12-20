"""Security checks. The bootstrap test is only for fresh, disposable CI accounts."""

import argparse
import os
import secrets
import ssl
from uuid import uuid4
import httpx
from security import HOME, ORIGIN, Lab, require, tls
from balancing import pods


def rbac(client, other, initial, admin_name="admin"):
    def post(c, path, body, code=200):
        result = c.post(path, json=body)
        require(
            result.status_code == code, f"{path}: {result.status_code}, expected {code}"
        )
        return result

    def login(c, account):
        result = post(c, "/auth/login", account)
        require("Secure" in result.headers["set-cookie"], "Cookie not secure")
        c.headers["Authorization"] = "Bearer " + result.json()["access_token"]

    admin = dict(username=admin_name, password=initial)
    post(client, "/auth/login", admin, 403)
    password = secrets.token_urlsafe(24)
    post(client, "/auth/change-password", dict(**admin, new_password=password))
    admin["password"] = password
    login(client, admin)
    uid = client.get("/auth/me").json()["user_id"]
    post(client, f"/admin/users/{uid}/block", {}, 409)
    account = dict(
        username="test" + uuid4().hex[:10], password=secrets.token_urlsafe(24)
    )
    post(other, "/auth/register", dict(**account, role="admin"), 422)
    user = post(client, "/admin/users", dict(**account, role="user"), 201).json()
    password = secrets.token_urlsafe(24)
    post(other, "/auth/change-password", dict(**account, new_password=password))
    account["password"] = password
    login(other, account)
    if os.getenv("CHECK_WAF"):
        from check_waf import admin_checks
        admin_checks(client, other)
    path = "/admin/users/" + user["user_id"]
    require(other.get("/admin/users").status_code == 403, "RBAC bypass")
    require(
        client.patch(path + "/role", json={"role": "admin"}).status_code == 200,
        "promotion",
    )
    post(other, "/auth/refresh", {}, 401)
    login(other, account)
    require(other.get("/admin/users").status_code == 200, "admin access")
    require(
        client.patch(path + "/role", json={"role": "user"}).status_code == 200,
        "demotion",
    )
    require(
        other.get("/admin/users").status_code == 200, "Existing JWT lifetime changed"
    )
    post(other, "/auth/refresh", {}, 401)
    login(other, account)
    require(other.get("/admin/users").status_code == 403, "stale permissions")
    post(client, path + "/logout", {})
    post(other, "/auth/refresh", {}, 401)
    post(client, path + "/block", {})
    post(other, "/auth/login", account, 401)
    post(client, path + "/unblock", {})
    post(client, path + "/reset-password", {"password": secrets.token_urlsafe(24)})
    post(other, "/auth/login", account, 401)
    require(len(client.get("/admin/audit").json()) >= 7, "Missing audit entries")
    print(
        "RBAC, last administrator, temporary password, signed roles, refresh revocation OK"
    )


def check(bootstrap=False):
    from websockets.sync.client import connect
    from websockets.exceptions import InvalidStatus

    lab = Lab()
    lab.verify()
    demo = lab.get("configmap", "proxy-security")["data"]["mode"] == "forwarded-demo"

    def session():
        return httpx.Client(
            base_url=ORIGIN,
            verify=tls(),
            trust_env=False,
            headers={"Origin": ORIGIN, "X-CSRF-Protection": "1"},
        )

    with session() as a, session() as b:
        if bootstrap:
            require(
                os.getenv("GITHUB_ACTIONS") == "true",
                "Bootstrap test restricted to ephemeral CI",
            )
            rbac(a, b, (HOME / "initial-password").read_text())
        blocked = {"X-Forwarded-For": "192.0.2.44"}
        require(
            a.get("/hello", headers=blocked).status_code == (403 if demo else 200),
            "ACL mismatch",
        )
        require(
            a.get("/admin/users", headers=blocked).status_code
            == (403 if demo else (200 if bootstrap else 401)),
            "ACL admin",
        )
        require(
            a.get("/hello", headers={"X-Forwarded-For": "192.0.2.45"}).status_code
            == 200,
            "Allowed client",
        )
        hits = {a.get("/hello").headers["x-served-by"] for _ in range(12)}
        require(len(hits) == 2 and hits == set(pods(lab)), "TLS balance")
        try:
            httpx.get("http://127.0.0.1:8001/hello", trust_env=False).raise_for_status()
        except httpx.HTTPError:
            pass
        else:
            raise RuntimeError("Plain HTTP accepted")
        try:
            httpx.get(
                ORIGIN + "/hello",
                verify=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
                trust_env=False,
            )
        except httpx.ConnectError:
            pass
        else:
            raise RuntimeError("Untrusted certificate accepted")
        url = "wss://127.0.0.1:8001/ws"
        if demo:
            try:
                with connect(
                    url,
                    ssl=tls(),
                    origin=ORIGIN,
                    proxy=None,
                    additional_headers=blocked,
                ):
                    raise RuntimeError("Denied WS accepted")
            except InvalidStatus as exc:
                require(exc.response.status_code == 403, "WS ACL")
        creds = {
            "username": "check" + uuid4().hex[:10],
            "password": secrets.token_urlsafe(24),
        }
        b.post("/auth/register", json=creds).raise_for_status()
        token = (
            b.post("/auth/login", json=creds).raise_for_status().json()["access_token"]
        )
        import json

        with connect(url, ssl=tls(), origin=ORIGIN, proxy=None) as ws:
            ws.send(json.dumps(dict(type="auth", access_token=token)))
            require(json.loads(ws.recv(timeout=8))["type"] == "ready", "WS auth")
        print("HTTPS, ACL, WSS and Chat balance OK", hits)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bootstrap-ci", action="store_true")
    check(parser.parse_args().bootstrap_ci)
