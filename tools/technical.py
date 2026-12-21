"""Monitoring overlay for the four-node messenger lab."""
import argparse
import asyncio
import json
import ssl
import signal
import subprocess as sp
import yaml
from lab import ROOT, Lab, NAME, CTX, CONTROL, PG, MQ, require, until
from kube import LABEL
from security import HOME, proxy, rollout

DIR = ROOT / "infra/monitoring"
NS = "monitoring"
K = ["kubectl", "--context", CTX, "-n", NS]
CHART = "oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack"
TARGETS = {
    "pg-auth": (PG, "pg-auth", 9187),
    "pg-chat": (PG, "pg-chat", 9187),
    "mq": (MQ, "mq6", 15692),
    "redis": (LABEL, "redis", 9121),
    "waf": (LABEL, "proxy", 9102),
    "haproxy": (LABEL, "proxy", 8405),
    "outbox": (LABEL, "outbox", 9103),
}


def apply(*items):
    sp.run(K + ["apply", "-f", "-"], input=json.dumps(
        dict(apiVersion="v1", kind="List", items=items)), text=True, check=True)


def policy(name, namespace, selector, ingress):
    return dict(apiVersion="networking.k8s.io/v1", kind="NetworkPolicy",
                metadata=dict(name="monitor-"+name, namespace=namespace),
                spec=dict(podSelector=dict(matchLabels=selector),
                          policyTypes=["Ingress"], ingress=ingress))


def configure(c):
    values = yaml.safe_load((DIR / "values.yaml").read_text())
    jobs = []
    peer = dict(namespaceSelector=dict(matchLabels={"kubernetes.io/metadata.name": NS}),
                podSelector=dict(matchLabels={"app.kubernetes.io/name": "prometheus"}))
    for job, (key, value, port) in TARGETS.items():
        c.apply(policy(job, "messenger", {key: value},
                       [{"from": [peer], "ports": [{"port": port}]}]))
        # All container ports on a pod map to one identical scrape target.
        jobs.append(dict(job_name="messenger-"+job,
            kubernetes_sd_configs=[dict(role="pod", namespaces=dict(names=["messenger"]),
                selectors=[dict(role="pod", label=f"{key}={value}")])],
            relabel_configs=[
                dict(source_labels=["__meta_kubernetes_pod_phase"], action="keep", regex="Running"),
                dict(source_labels=["__meta_kubernetes_pod_ip"], regex="(.+)",
                     target_label="__address__", replacement="${1}:"+str(port)),
                dict(source_labels=["__meta_kubernetes_pod_name"], target_label="pod"),
                dict(source_labels=["__meta_kubernetes_pod_label_role"], target_label="pg_role")]))
    values["prometheus"]["prometheusSpec"]["additionalScrapeConfigs"] = jobs
    values["additionalPrometheusRulesMap"] = {
        "messenger": yaml.safe_load((DIR/"alerts.yaml").read_text())["spec"]
    }
    sp.run(["kubectl","--context",CTX,"apply","-f","-"], input=json.dumps(
        dict(apiVersion="v1",kind="Namespace",metadata=dict(name=NS))),text=True,check=True)
    apply(policy("private", NS, {}, [{"from":[dict(podSelector={})]}]))
    for path in sorted((DIR/"dashboards").glob("*.json")):
        apply(dict(apiVersion="v1",kind="ConfigMap",
                   metadata=dict(name="dashboard-"+path.stem,labels={"grafana_dashboard":"1"}),
                   data={path.name:path.read_text()}))
    sp.run(["helm","--kube-context",CTX,"upgrade","--install","mon",CHART,
            "--version","75.15.1","-n",NS,"--wait","--timeout","10m","-f","-"],
           input=json.dumps(values), text=True, check=True)



def update(c, name, container):
    spec = dict(spec=dict(template=dict(spec=dict(containers=[container]))))
    c.call("patch","deployment",name,"--type=strategic","-p",json.dumps(spec))
    rollout(c,name)


def deploy(c):
    current = c.get("deployment","proxy")["spec"]["template"]["spec"]["containers"]
    require(any(x["name"]=="waf" for x in current), "Install Step 9 WAF first")
    tag = sp.check_output(["git","rev-parse","--short=12","HEAD"],cwd=ROOT,text=True).strip()
    images = {}
    for app in ("chat","waf"):
        image = f"messenger-{app}:s10-{tag}"
        sp.check_call(["docker","build","-t",image,str(ROOT/"services"/app)])
        sp.check_call(["kind","load","docker-image","--name",NAME,"--nodes",CONTROL,image])
        images[app]=image
    update(c,"outbox",dict(name="outbox",image=images["chat"],
                          env=[dict(name="OUTBOX_METRICS",value="1")]))
    update(c,"redis",dict(name="exporter",image="oliver006/redis_exporter:v1.74.0",
                         args=["--redis.addr=redis://127.0.0.1:6379"],
                         resources=dict(limits=dict(memory="96Mi",cpu="150m"))))
    update(c,"proxy",dict(name="waf",image=images["waf"],
                          ports=[dict(containerPort=9102,name="waf-metrics")]))
    proxy(c,c.get("configmap","proxy-security")["data"]["mode"],images["waf"])
    configure(c)


def scale(count):
    for kind in ("prometheus", "alertmanager"):
        sp.check_call(K+["patch",kind,resource(kind),"--type=merge","-p",
                         json.dumps({"spec":{"replicas":count}})])
    for name in ("grafana","kube-state-metrics"):
        sp.check_call(K+["scale","deployment","-l","app.kubernetes.io/name="+name,
                         "--replicas="+str(count)])
    for name in ("prometheus","alertmanager","grafana","kube-state-metrics"):
        selector="app.kubernetes.io/name="+name
        if count:
            until(lambda: sp.check_output(K+["get","pods","-l",selector,"-o","name"]).strip(),
                  180,"start "+name,3)
            sp.check_call(K+["wait","pod","-l",selector,"--for=condition=Ready","--timeout=240s"])
        else:
            until(lambda: not sp.check_output(K+["get","pods","-l",selector,"-o","name"]).strip(),
                  180,"stop "+name,3)


def resource(kind):
    return sp.check_output(K+["get",kind,"-o","jsonpath={.items[0].metadata.name}"],text=True)


async def bridge(reader, writer, port):
    async def copy(src,dst):
        while chunk := await src.read(65536):
            dst.write(chunk)
            await dst.drain()
    try:
        upstream, out = await asyncio.open_connection("127.0.0.1",port)
        try:
            tasks = [asyncio.create_task(copy(reader,out)),asyncio.create_task(copy(upstream,writer))]
            done,pending = await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
        finally:
            out.close()
    except OSError:
        pass
    finally:
        writer.close()


async def drain(stream):
    while await stream.read(4096):
        pass


async def access():
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(HOME/"server.pem")
    shutdown = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, shutdown.set)
    processes=[]
    servers=[]
    try:
        for port,service,target in [(3000,"mon-grafana",80),(9090,"prometheus-operated",9090)]:
            proc=await asyncio.create_subprocess_exec(*K,"port-forward","--address=127.0.0.1",
                "svc/"+service,":"+str(target),stdout=asyncio.subprocess.PIPE)
            processes.append(proc)
            line=(await proc.stdout.readline()).decode()
            local=int(line.split(" ->")[0].split(":")[-1])
            asyncio.create_task(drain(proc.stdout))
            servers.append(await asyncio.start_server(
                lambda r,w,p=local: bridge(r,w,p),"127.0.0.1",port,ssl=ctx))
            print(f"https://127.0.0.1:{port}",flush=True)
        await asyncio.wait([asyncio.create_task(shutdown.wait())] + [asyncio.create_task(p.wait()) for p in processes],
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        for server in servers:
            server.close()
        for p in processes:
            if p.returncode is None:
                p.terminate()
        for p in processes:
            try:
                await asyncio.wait_for(p.wait(), 5)
            except asyncio.TimeoutError:
                p.kill()
                await p.wait()


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=["deploy","status","access","stop","start"])
    action=parser.parse_args().action
    lab=Lab()
    lab.verify()
    if action=="deploy":
        deploy(lab)
    elif action=="status":
        sp.check_call(K+["get","pods,pvc,prometheus,alertmanager"])
    elif action=="access":
        try:
            asyncio.run(access())
        except KeyboardInterrupt:
            pass
    else:
        scale(int(action=="start"))
