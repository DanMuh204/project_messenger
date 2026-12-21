"""Step 7 overlay, exclusively on the split kind lab."""
import argparse
import hashlib
import json
import subprocess
from collections import Counter

import httpx
from kube import ROOT, LABEL, configmap
from lab import Lab, NAME, WORKERS, ORIGIN, require, until
from databases import ready

SELECT = LABEL+'=chat'


def manifests(c, tag):
    from databases import apps
    from workloads import workloads
    chat = next(a for a in apps(tag) if a['metadata']['name']=='chat')
    spec = chat['spec']
    spec.update(replicas=2, strategy=dict(type='RollingUpdate',
                rollingUpdate=dict(maxSurge=1,maxUnavailable=0)))
    pod = spec['template']['spec']
    pod.pop('nodeSelector')
    pod.pop('tolerations')
    pod['affinity'] = {'podAntiAffinity':{'requiredDuringSchedulingIgnoredDuringExecution':[
        {'labelSelector':spec['selector'],'topologyKey':'kubernetes.io/hostname'}]},
        'nodeAffinity':{'requiredDuringSchedulingIgnoredDuringExecution':{'nodeSelectorTerms':[
            {'matchExpressions':[{'key':'kubernetes.io/hostname','operator':'In','values':sorted(WORKERS)}]}]}}}
    service = dict(apiVersion='v1',kind='Service',metadata=dict(name='chat-headless',namespace='messenger'),
                   spec=dict(clusterIP='None', selector=spec['selector']['matchLabels'],
                             ports=[dict(port=8000,targetPort=8000,name='http')]))
    dns = c.get('service','kube-dns','-n','kube-system')['spec']['clusterIP']
    cfg = (ROOT/'infra/step7/haproxy.cfg').read_text().replace('__CLUSTER_DNS__',dns)
    proxy = next(a for a in workloads(tag,hashlib.sha256(cfg.encode()).hexdigest())
                 if a['metadata']['name']=='proxy')
    proxy['spec']['template']['spec']['volumes'][0]['configMap']['name']='haproxy-step7'
    return [service,chat,configmap('haproxy-step7',{'haproxy.cfg':cfg}),proxy]


def deploy(c):
    for d in ('auth','chat'):
        require(ready(c,d), 'Complete Step 6.5 first')
    image = c.get('deployment','chat')['spec']['template']['spec']['containers'][0]['image']
    require(image.startswith('messenger-chat:'), 'Unexpected local image')
    tag = image.split(':')[1]
    if subprocess.run(['docker','image','inspect',image],stdout=subprocess.DEVNULL).returncode:
        subprocess.run(['docker','build','-t',image,str(ROOT/'services/chat')],check=True)
    for node in sorted(WORKERS):
        subprocess.run(['kind','load','docker-image','--name',NAME,'--nodes',node,image],check=True)
    objects = manifests(c,tag)
    c.apply(objects[:2])
    rollout(c,'chat')
    c.apply(objects[2:])
    rollout(c,'proxy')


def rollout(c,app):
    c.call('rollout','status','deployment/'+app,'--timeout=240s')


def pods(c):
    return {p['status']['podIP']:(p['metadata']['name'],p['spec']['nodeName'])
            for p in c.get('pods','-l',SELECT)['items']
            if not p['metadata'].get('deletionTimestamp') and
            any(x['type']=='Ready' and x['status']=='True' for x in p['status'].get('conditions',[]))}


def sample(n):
    hits = Counter()
    with httpx.Client(base_url=ORIGIN,trust_env=False,verify=__import__("security").tls() if ORIGIN.startswith("https:") else True,timeout=3) as client:
        for _ in range(n):
            response = client.get('/hello',headers={'Connection':'close'})
            if response.status_code==200 and response.json().get('service')=='chat':
                hits[response.headers.get('x-served-by','unknown')] += 1
    return hits


def balance(c,n):
    def synced():
        current = pods(c)
        try:
            return len(current)==n and set(sample(8))==set(current) and current
        except httpx.HTTPError:
            return False
    current = until(synced,100,'DNS and HAProxy convergence',2)
    require(len({v[1] for v in current.values()} & WORKERS)==n,'Bad placement')
    hits = sample(300)
    print('BALANCE',json.dumps(dict(pods=current,hits=hits)),flush=True)
    require(sum(hits.values())==300 and set(hits)==set(current)
            and all(abs(v/300-1/n)<=0.05 for v in hits.values()),'Unbalanced responses')
    return current


def network(c):
    for name,_ in pods(c).values():
        for host,port,allow in [('pg-chat-rw',5432,True),('redis',6379,True),('auth',8000,True),
                                ('pg-auth-rw',5432,False),('mq6',5672,False)]:
            code = f"""import socket
ip=socket.gethostbyname('{host}')
try:
    socket.create_connection((ip,{port}),timeout=2).close()
    print('yes')
except TimeoutError:
    print('no')"""
            result=c.call('exec',name,'--','python','-c',code).stdout.strip()
            require(result==('yes' if allow else 'no'),name+' -> '+host)
        print(name,'network OK')


def scale(c,n):
    c.call('scale','deployment/chat','--replicas='+str(n))
    rollout(c,'chat')
    return balance(c,n)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['deploy','check','one','two'])
    action=parser.parse_args().action
    import os
    if os.getenv("STEP8_TLS")=="1":
        from security import ORIGIN, HOME
        import balancing
        balancing.ORIGIN=ORIGIN
        os.environ["SSL_CERT_FILE"]=str(HOME/"ca.pem")
    lab=Lab()
    lab.verify()
    if action=="deploy" and lab.call("get","configmap","proxy-security","--ignore-not-found","-o","name").stdout.strip():
        raise SystemExit("Use security.py deploy on the TLS lab")
    if action=='deploy':
        deploy(lab)
    if action in ('one','two'):
        scale(lab,1 if action=='one' else 2)
    else:
        balance(lab,2)
        network(lab)
