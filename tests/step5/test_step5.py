"""Offline contract checks. They do not prove CNI enforcement or a live deployment."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tools'))
from kube import Cluster, documents, run, LABEL
from credentials import apply_policies, prepare_secrets, configs
from check_step5 import expectation, probe


def require_service_links_disabled(spec):
    # Defaulting an omitted key to False is a false positive:
    # Kubernetes defaults enableServiceLinks to True.
    if spec.get('enableServiceLinks') is not False:
        raise AssertionError('enableServiceLinks must be explicitly false')


def selected(labels,selector):
    return all(labels.get(k)==v for k,v in selector.get('matchLabels',{}).items())


def allows(policies,src,dst,port,direction):
    component=src if direction=='egress' else dst
    target=dst if direction=='egress' else src
    own={LABEL:component,'app.kubernetes.io/part-of':'messenger'}
    other={LABEL:target,'app.kubernetes.io/part-of':'messenger'}
    rules=[p['spec'] for p in policies if selected(own,p['spec']['podSelector']) and direction.capitalize() in p['spec']['policyTypes']]
    if not rules:return True
    for spec in rules:
        for rule in spec.get(direction,[]):
            if not any(p['port']==port and p.get('protocol','TCP')=='TCP' for p in rule.get('ports',[])):
                continue
            peers=rule.get('to' if direction=='egress' else 'from')
            if peers is None:return True
            if any('namespaceSelector' not in peer and selected(other,peer.get('podSelector',{})) for peer in peers):
                return True
    return False


class Contracts(unittest.TestCase):
    def setUp(self):
        self.policies=documents('infra/k8s/network-policies/policies.yaml')
        self.apps=documents('infra/k8s/base/apps.yaml')

    def test_all_pairs_match_independent_architecture_matrix(self):
        expected={('proxy','auth',8000),('proxy','chat',8000),('proxy','delivery',8000),
            ('chat','auth',8000),('chat','postgres',5432),('chat','redis',6379),
            ('auth','postgres',5432),('outbox','postgres',5432),('outbox','redis',6379),
            ('outbox','rabbitmq',5672),('consumer','rabbitmq',5672),('delivery','rabbitmq',5672),('migrate','postgres',5432)}
        components=['auth','chat','outbox','consumer','delivery','proxy','postgres','redis','rabbitmq','migrate','unknown']
        for src in components:
            for dst in components:
                for port in [8000,5432,6379,5672,15672,443]:
                    actual=allows(self.policies,src,dst,port,'egress') and allows(self.policies,src,dst,port,'ingress')
                    self.assertEqual(actual,(src,dst,port) in expected,(src,dst,port))

    def test_dns_is_scoped_and_both_protocols(self):
        for p in self.policies:
            for rule in p['spec'].get('egress',[]):
                for peer in rule.get('to',[]):
                    if 'namespaceSelector' in peer:
                        self.assertEqual(peer['namespaceSelector']['matchLabels'],{'kubernetes.io/metadata.name':'kube-system'})
                        self.assertEqual(peer['podSelector']['matchLabels'],{'k8s-app':'kube-dns'})
                        self.assertEqual({(x['port'],x['protocol']) for x in rule['ports']},{(53,'UDP'),(53,'TCP')})

    def test_workload_identity_and_singleton_updates(self):
        self.assertEqual(len(self.apps),6)
        for app in self.apps:
            self.assertEqual(app['spec']['replicas'],1)
            self.assertEqual(app['spec']['strategy']['type'],'Recreate')
            self.assertFalse(app['spec']['template']['spec']['automountServiceAccountToken'])
            self.assertEqual(app['spec']['selector']['matchLabels'],app['spec']['template']['metadata']['labels'])

    def test_secrets_are_least_privilege(self):
        for app in self.apps:
            name=app['metadata']['name']
            pod=app['spec']['template']['spec']
            refs={v['secret']['secretName'] for v in pod.get('volumes',[]) if 'secret' in v}
            self.assertEqual('auth-private' in refs,name=='auth')
            self.assertEqual('auth-internal' in refs,name in ('auth','chat'))
            env={x['name'] for x in pod['containers'][0].get('env',[])}
            self.assertEqual('PGPASSWORD' in env,name in ('auth','chat','outbox'))
            self.assertEqual('RABBITMQ_PASSWORD' in env,name in ('delivery','outbox','consumer'))

    def test_persistent_services_and_only_one_public_port(self):
        resources=documents('infra/k8s/base/infrastructure.yaml')
        self.assertEqual({r['metadata']['name'] for r in resources if r['kind']=='StatefulSet'},{'postgres','rabbitmq'})
        for r in resources:
            if r['kind']=='StatefulSet':self.assertTrue(r['spec']['volumeClaimTemplates'])
        services=documents('infra/k8s/base/services.yaml')
        self.assertEqual([s['metadata']['name'] for s in services if s['spec'].get('type')=='NodePort'],['proxy'])
        config=documents('infra/cluster/kind.yaml')[0]
        mapping=config['nodes'][0]['extraPortMappings'][0]
        self.assertEqual(mapping,{'containerPort':30080,'hostPort':8000,'listenAddress':'127.0.0.1','protocol':'TCP'})
        self.assertTrue(config['networking']['disableDefaultCNI'])

    def test_probes_match_real_routes(self):
        for app in self.apps:
            if app['metadata']['name'] in ('auth','chat','delivery'):
                c=app['spec']['template']['spec']['containers'][0]
                self.assertEqual(c['readinessProbe']['httpGet']['path'],'/health/ready')
                self.assertEqual(c['livenessProbe']['httpGet']['path'],'/health/live')

    def test_migration_job_is_bounded_and_separate(self):
        job=documents('infra/k8s/jobs/migrate.yaml')[0]
        self.assertEqual(job['spec']['activeDeadlineSeconds'],300)
        pod=job['spec']['template']
        self.assertEqual(pod['metadata']['labels'][LABEL],'migrate')
        self.assertFalse(pod['spec']['automountServiceAccountToken'])
        command=pod['spec']['containers'][0]['command'][-1]
        self.assertIn('ON_ERROR_STOP=1',command)
        self.assertIn('-U chat_app',command)
        self.assertIn('-U auth_app',command)

    def test_default_deny_both_directions(self):
        p=self.policies[0]['spec']
        self.assertEqual(p['podSelector'],{})
        self.assertEqual(set(p['policyTypes']),{'Ingress','Egress'})
        self.assertNotIn('ingress',p)
        self.assertNotIn('egress',p)

    def test_service_env_cannot_override_broker_port(self):
        # Missing enableServiceLinks is unsafe: Kubernetes defaults it to true.
        manifests = (
            'infra/k8s/base/apps.yaml',
            'infra/k8s/base/infrastructure.yaml',
            'infra/k8s/jobs/migrate.yaml',
        )
        names = set()
        for file in manifests:
            for workload in documents(file):
                name = workload['metadata']['name']
                names.add(name)
                with self.subTest(workload=name):
                    pod = workload['spec']['template']['spec']
                    require_service_links_disabled(pod)
                    for container in (*pod.get('initContainers', []), *pod.get('containers', [])):
                        explicit = {entry['name']: entry for entry in container.get('env', [])}
                        # App clients intentionally use the numeric default 5672.
                        self.assertNotIn('RABBITMQ_PORT', explicit)
        self.assertEqual(names, {
            'auth', 'chat', 'delivery', 'outbox', 'consumer', 'proxy',
            'postgres', 'rabbitmq', 'redis', 'migrate-step5',
        })
        services = documents('infra/k8s/base/services.yaml')
        rabbitmq = next(s for s in services if s['metadata']['name'] == 'rabbitmq')
        self.assertIn(5672, [port['port'] for port in rabbitmq['spec']['ports']])

    def test_service_links_guard_rejects_absent_and_truthy_values(self):
        # Future edits cannot silently remove or change the explicit opt-out.
        for pod in ({}, {'enableServiceLinks': True},
                    {'enableServiceLinks': 'false'}, {'enableServiceLinks': 0}):
            with self.subTest(pod=pod):
                with self.assertRaises(AssertionError):
                    require_service_links_disabled(pod)
        require_service_links_disabled({'enableServiceLinks': False})

    def test_context_guard(self):
        with self.assertRaises(ValueError):Cluster('production')

    def test_exec_errors_are_not_firewall_success(self):
        class Bad:
            def call(self,*args,**kwargs):raise RuntimeError('exec denied')
        with self.assertRaises(RuntimeError):probe(Bad(),'pod','host',5432)
        self.assertEqual(expectation('baseline',False),'connected')
        self.assertEqual(expectation('enforce',False),'timeout')

    def test_failed_commands_do_not_expose_credentials(self):
        result=subprocess.CompletedProcess(['kubectl'],1,'secret-out','secret-err')
        with patch('kube.subprocess.run',return_value=result):
            with self.assertRaises(RuntimeError) as err:run(['kubectl','secret-arg'],input='secret-input')
        self.assertNotIn('secret',str(err.exception))

    def test_baseline_cannot_remove_policies(self):
        class Existing:
            def get(self,*a):return {'items':[{'metadata':{'name':'default-deny','labels':{'messenger-step':'5'}}}]}
            def apply(self,*a):raise AssertionError('must not mutate')
        with self.assertRaises(RuntimeError):apply_policies(Existing(),'baseline')

    def test_configs_reuse_checksum_migrations(self):
        class Fake:
            applied=None
            def get(self,*a):return {'spec':{'clusterIP':'10.96.0.10'}}
            def apply(self,objects):self.applied=objects
        c=Fake();configs(c)
        proxy=c.applied[0]['data']['haproxy.cfg']
        self.assertNotIn('127.0.0.11',proxy)
        self.assertIn('10.96.0.10:53',proxy)
        for sql in c.applied[2]['data'].values():
            self.assertIn('pg_advisory_xact_lock',sql)
            self.assertIn('messenger_step4_migrations',sql)
            self.assertIn('checksum',sql)

    def test_haproxy_uses_cluster_fqdns(self):
        # BusyBox wget resolves short Service names using pod search domains;
        # HAProxy's own resolvers do not necessarily apply that search list.
        config = (ROOT/'infra/haproxy/haproxy-k8s.cfg').read_text()
        self.assertIn('default-server init-addr none resolvers kubernetes resolve-prefer ipv4', config)
        self.assertIn('nameserver dns __CLUSTER_DNS__:53', config)
        for service in ('auth', 'chat', 'delivery'):
            with self.subTest(service=service):
                self.assertIn(
                    f'server {service} {service}.messenger.svc.cluster.local:8000 check', config,
                )
                self.assertNotIn(f'server {service} {service}:8000', config)

    def test_secret_repeat_preserves_identity(self):
        class Fake:
            items=[]
            cm=None
            def get(self,what):
                return {'items':self.items if what=='secrets' else []}
            def call(self,*a,**kw):return subprocess.CompletedProcess([],0 if self.cm else 1,json.dumps(self.cm),'')
            def apply(self,objs):
                self.items=[o for o in objs if o['kind']=='Secret']
                self.cm=next(o for o in objs if o['kind']=='ConfigMap')
        with tempfile.TemporaryDirectory() as d:
            c=Fake();prepare_secrets(c,Path(d));first=copy.deepcopy(c.items)
            prepare_secrets(c,Path(d));self.assertEqual(first,c.items)
            self.assertEqual((Path(d)/'credentials.json').stat().st_mode & 0o777,0o600)

    def test_partial_secrets_and_orphaned_data_fail_closed(self):
        class Fake:
            def __init__(self,partial):self.partial=partial
            def get(self,what):
                return {'items':[{'metadata':{'name':'chat-db'}}] if what=='secrets' and self.partial else
                        ([{}] if what=='pvc' else [])}
            def call(self,*a,**kw):return subprocess.CompletedProcess([],1,'','')
            def apply(self,*a):raise AssertionError('must not overwrite')
        for partial in (True,False):
            with tempfile.TemporaryDirectory() as d:
                with self.assertRaises(RuntimeError):prepare_secrets(Fake(partial),Path(d))


if __name__=='__main__':unittest.main()
