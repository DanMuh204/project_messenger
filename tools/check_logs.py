"""Read-only stack checks plus one deliberately unauthenticated request."""
import json
import subprocess as sp
import sys
import time
from urllib.parse import urlencode

from security_logs import K


def query(path):
    endpoint = "/api/v1/namespaces/security-logs/services/http:loki:3100/proxy/"
    return json.loads(sp.check_output(K + ["get", "--raw", endpoint + path]))


def main():
    start = time.time_ns()
    # No credentials. Use the Step 8 HTTPS endpoint.
    from security import tls
    import httpx
    response = httpx.get("https://127.0.0.1:8001/auth/me", verify=tls(), trust_env=False)
    if response.status_code != 401:
        sys.exit(f"Expected anonymous 401, got {response.status_code}")
    for _ in range(30):
        params = urlencode(dict(query='{service="auth",event="me",result="failure"}',
                                start=start, end=time.time_ns()))
        streams = query("loki/api/v1/query_range?" + params)["data"]["result"]
        rules = query("prometheus/api/v1/rules")["data"]["groups"]
        if any(group["name"] == "messenger-security" and len(group["rules"]) == 4
               and all(rule.get("health") == "ok" for rule in group["rules"]) for group in rules):
            for stream in streams:
                for _, line in stream["values"]:
                    event = json.loads(line)
                    if event["status"] == 401 and event["category"] == "security":
                        print("Auth → Alloy → Loki OK. Four alert rules healthy.")
                        return
        time.sleep(4)
    sys.exit("No fresh 401 event or rules not healthy within 120s")


if __name__ == "__main__":
    main()
