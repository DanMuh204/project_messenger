"""Run against an idle lab. Does not change the stored policy."""
import time
import httpx
from security import ORIGIN, tls, require


def rules(client):
    for value, rule in [
        ("1 UNION SELECT 1,2,3", "sqli"),
        ("<script>alert(1)</script>", "xss"),
    ]:
        for response in (
            client.get("/hello", params={"q": value}),
            client.post("/auth/login", json={"username": value}),
        ):
            require(response.status_code == 403 and response.headers.get("x-waf-rule") == rule,
                    f"{rule}: {response.status_code}, {response.headers.get('x-waf-rule')}")
    require(client.get("/hello", params={"q": "Добрый день"}).status_code == 200, "False positive")
    print("SQLi, XSS, clean query OK")


def admin_checks(client, other):
    url = "/admin/waf"
    def change(n):
        return client.put(url, json={"rate_limit": n})

    require(other.get(url).status_code == 403, "User read policy")
    require(other.put(url, json={"rate_limit": 50}).status_code == 403, "User changed policy")
    require(client.get(url).json()["rate_limit"] == 100, "Default")
    for n in (0, 10001, True, 2.5, "12"):
        require(change(n).status_code == 422, "Invalid limit accepted")
    require(change(120).status_code == 200, "Update")
    time.sleep(3)
    require(client.get(url).json()["rate_limit"] == 120, "Policy read")
    require(client.get("/admin/audit").json()[0]["action"] == "waf:100->120", "Missing audit")
    from security import Lab, rollout
    lab = Lab()
    lab.verify()
    lab.call("rollout", "restart", "deployment/auth")
    rollout(lab, "auth")
    time.sleep(10)
    require(client.get(url).json()["rate_limit"] == 120, "Lost after restart")
    time.sleep(62)
    for i in range(101):
        require(client.get("/hello").status_code == 200, f"Live policy failed at {i+1}")
    require(change(100).status_code == 200, "Restore")
    time.sleep(3)
    require(client.get("/hello").status_code == 429, "Live decrease")
    time.sleep(62)


def boundary(n=100):
    with httpx.Client(base_url=ORIGIN, verify=tls(), trust_env=False) as client:
        rules(client)
        time.sleep(62)
        for i in range(n):
            response = client.get("/hello", headers={"X-Forwarded-For": f"198.51.100.{i+1}"})
            require(response.status_code == 200, f"Unexpected response at {i+1}: {response.status_code}")
        result = client.get("/hello")
        require(result.status_code == 429 and result.headers.get("x-waf-rule") == "rate", "Limit")
        time.sleep(62)
        require(client.get("/hello").status_code == 200, "Window did not expire")
        print(f"{n} allowed, next denied, expiry OK")


if __name__ == "__main__":
    boundary()
