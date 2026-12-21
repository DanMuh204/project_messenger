"""Live checks through the local TLS bridges. Run technical.py access first."""
import base64
import os
import subprocess as sp
import httpx
from technical import K, DIR, TARGETS
from security import ORIGIN, tls, require, until
from check_waf import rules

names = ["messenger_waf_"+s for s in ("requests_total","blocked_total","rate_limit","tracked_ips")]
names += ["messenger_outbox_"+s for s in ("pending_events","oldest_event_age_seconds",
          "published_total","publish_errors_total","circuit_breaker_state","backpressure_active")]


def query(expr):
    r = prom.get("/api/v1/query", params={"query":expr})
    require(r.status_code==200, expr)
    return r.json()["data"]["result"]


def ready():
    try:
        counts = {x["metric"]["job"]:int(x["value"][1]) for x in
                  query('sum by(job) (up{job=~"messenger-.*"})')}
        expected={"messenger-"+k:{"pg-auth":2,"pg-chat":2,"mq":3}.get(k,1) for k in TARGETS}
        print(counts,flush=True)
        return (counts==expected and all(query(n) for n in names)
                and len(query("node_uname_info"))>=4 and query("kube_node_info")
                and query("container_cpu_usage_seconds_total") and query("redis_up == 1")
                and query("haproxy_frontend_current_sessions") and query("rabbitmq_build_info")
                and query("cnpg_collector_up"))
    except httpx.HTTPError:
        return False


if __name__=="__main__":
    with httpx.Client(base_url="https://127.0.0.1:9090",verify=tls(),trust_env=False) as prom:
        until(ready,240,"metrics coverage",10)
        if "BEFORE_STOP" in os.environ:
            timestamp=int(os.environ["BEFORE_STOP"])
            require(query(f"messenger_waf_rate_limit @ {timestamp}"), "Lost historical data")
            print("Persistent Prometheus history OK")
        def alert_rules():
            groups = prom.get("/api/v1/rules").raise_for_status().json()["data"]["groups"]
            return any(g["name"]=="messenger" and len(g["rules"])==10
                       and all(rule["health"]=="ok" for rule in g["rules"]) for g in groups)
        until(alert_rules,180,"Alert rules loaded and evaluated",5)
        with httpx.Client(base_url=ORIGIN,verify=tls(),trust_env=False) as app:
            require(app.get("/metrics").status_code in (403,404), "Public metrics")
            before=float(query('sum(messenger_waf_blocked_total{reason="xss"})')[0]["value"][1])
            rules(app)
            until(lambda:float(query('sum(messenger_waf_blocked_total{reason="xss"})')[0]["value"][1])>before,60,"WAF increment")
        password=base64.b64decode(sp.check_output(K+["get","secret","mon-grafana","-o","jsonpath={.data.admin-password}"])).decode()
        with httpx.Client(base_url="https://127.0.0.1:3000",verify=tls(),trust_env=False) as grafana:
            require(grafana.get("/api/search").status_code==401,"Anonymous Grafana")
            for path in (DIR/"dashboards").glob("*.json"):
                dashboard=grafana.get("/api/dashboards/uid/messenger-"+path.stem,auth=("admin",password)).raise_for_status().json()["dashboard"]
                for panel in dashboard["panels"]:
                    if not query(panel["targets"][0]["expr"]):
                        print("No samples:",panel["title"])
                        if panel["title"]=="Диски, свободно байт":
                            raise RuntimeError("Missing filesystem samples")
        print("11 targets, infrastructure, ten custom metrics, WAF, alerts and dashboards OK")
