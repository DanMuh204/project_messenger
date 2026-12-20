#!/usr/bin/env python3
"""Deploy to dedicated kind-messenger-step5. Never deletes clusters, PVCs or Secrets."""
import base64
import hashlib
import json
import secrets
from pathlib import Path
from kube import ROOT, configmap, documents
from migration_sql import migration_sql

SECRET_NAMES = ('postgres-admin','chat-db','auth-db','broker','auth-private','auth-internal')


def apply_policies(cluster, mode):
    current = cluster.get('networkpolicy')['items']
    foreign = [p['metadata']['name'] for p in current
               if p['metadata'].get('labels',{}).get('messenger-step') != '5']
    if foreign:
        raise RuntimeError('Unexpected policies in lab namespace: '+', '.join(foreign))
    if mode == 'baseline':
        if current:
            raise RuntimeError('Baseline is only allowed before any policies exist. Do not weaken a running deployment.')
    else:
        cluster.apply(documents('infra/k8s/network-policies/policies.yaml'))


def prepare_secrets(cluster, output):
    found = {s['metadata']['name']:s for s in cluster.get('secrets')['items']
             if s['metadata']['name'] in SECRET_NAMES}
    public = cluster.call('get','configmap','auth-public','-o','json',check=False)
    if found:
        if set(found) != set(SECRET_NAMES) or public.returncode:
            raise RuntimeError('Partial credentials found. Restore missing Secrets/public key; refusing to rotate credentials.')
        required = {'auth-private':'auth-private.pem','auth-internal':'internal-auth.secret'}
        for name in SECRET_NAMES:
            if required.get(name,'password') not in found[name].get('data',{}):
                raise RuntimeError('Credential format mismatch: '+name)
        # Preserve all credentials on repeat runs; export an identical recovery bundle locally.
        from cryptography.hazmat.primitives import serialization
        key = serialization.load_pem_private_key(base64.b64decode(found['auth-private']['data']['auth-private.pem']),None)
        expected = key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        cm = json.loads(public.stdout)
        if cm['data']['auth-public.pem'] != expected:
            raise RuntimeError('Auth public/private keys do not match')
        bundle = [*found.values(), cm]
    else:
        # Existing PVCs without credentials must never be silently initialized with new passwords.
        if cluster.get('pvc')['items'] or not public.returncode:
            raise RuntimeError('Existing data/public key without complete Secrets: restore credentials before deploying')
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        values = {name:{'password':secrets.token_urlsafe(32)} for name in SECRET_NAMES[:4]}
        values['auth-private']={'auth-private.pem':key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode()}
        values['auth-internal']={'internal-auth.secret':secrets.token_urlsafe(48)}
        bundle = [{'apiVersion':'v1','kind':'Secret','metadata':{'name':name,'namespace':'messenger'},
                   'type':'Opaque','data':{k:base64.b64encode(v.encode()).decode() for k,v in data.items()}}
                  for name,data in values.items()]
        bundle.append(configmap('auth-public',{'auth-public.pem':key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo).decode()}))
    # Strip server fields from recovery export. Never print or commit this bundle.
    clean = []
    for obj in bundle:
        clean.append({k:v for k,v in obj.items() if k in ('apiVersion','kind','data','type')})
        clean[-1]['metadata']={'name':obj['metadata']['name'],'namespace':'messenger'}
    clean.sort(key=lambda obj: (obj['kind'],obj['metadata']['name']))
    output.mkdir(mode=0o700,parents=True,exist_ok=True)
    output.chmod(0o700)
    dest=output/'credentials.json'
    if dest.exists():
        previous = json.loads(dest.read_text())
        if previous != {'apiVersion':'v1','kind':'List','items':clean}:
            raise RuntimeError('Local recovery bundle belongs to different credentials; archive it securely before proceeding')
    # Open with 0600 before writing bytes, including on first creation.
    import os
    with os.fdopen(os.open(dest,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600),'w') as f:
        os.chmod(dest,0o600)
        json.dump({'apiVersion':'v1','kind':'List','items':clean},f,indent=2)
    if not found:
        cluster.apply(clean)


def configs(cluster):
    dns=cluster.get('service','kube-dns','-n','kube-system')['spec']['clusterIP']
    proxy=(ROOT/'infra/haproxy/haproxy-k8s.cfg').read_text().replace('__CLUSTER_DNS__',dns)
    sql={}
    for name in ('001_chat_core.sql','002_dialogs.sql','auth/001_auth.sql'):
        content=(ROOT/'infra/postgres/migrations'/name).read_text()
        key=('auth-' if name.startswith('auth/') else 'chat-')+Path(name).name
        sql[key]=migration_sql(name,content)
    cluster.apply([configmap('haproxy-k8s',{'haproxy.cfg':proxy}),
                   configmap('postgres-init',{'01-databases.sql':(ROOT/'infra/postgres/init/01-databases.sql').read_text()}),
                   configmap('migrations-step5',sql)])
    return hashlib.sha256(proxy.encode()).hexdigest()


