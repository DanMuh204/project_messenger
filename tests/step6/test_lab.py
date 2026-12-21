import hashlib
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tools'))
from workloads import DB, BUS, policies, workloads
from kube import documents
from cluster_setup import config
from lab import ORIGIN, require
from queue_health import LOG, WS, healthy, leader
import backups as b


class LabContract(TestCase):
    def test_isolation(self):
        nodes=config()['nodes']
        self.assertEqual([n['role'] for n in nodes],['control-plane']+['worker']*3)
        port=nodes[0]['extraPortMappings'][0]
        self.assertEqual((port['hostPort'],port['listenAddress']),(8001,'127.0.0.1'))

    def test_replication(self):
        pg,mq=documents('infra/step6/clusters.yaml')
        self.assertEqual(pg['spec']['instances'],3)
        self.assertEqual(mq['spec']['replicas'],3)
        self.assertEqual(pg['spec']['postgresql']['synchronous'],
                         dict(method='any',number=1,dataDurability='required',failoverQuorum=True))

    def test_mapping(self):
        for d in workloads('xyz','123'):
            co=d['spec']['template']['spec']['containers'][0]
            env={e['name']:e.get('value') for e in co.get('env',[])}
            if 'PGHOST' in env:
                self.assertEqual(env['PGHOST'],'pg6-rw')
            if 'APP_ORIGIN' in env:
                self.assertEqual(env['APP_ORIGIN'],ORIGIN)
            if 'RABBITMQ_HOST' in env:
                self.assertEqual((env['RABBITMQ_HOST'],env['MESSENGER_QUEUE_TYPE']),('mq6','quorum'))

    def test_network(self):
        rules={p['metadata']['name']:p['spec'] for p in policies({'10.96.0.1'})}
        self.assertEqual(rules['default-deny']['podSelector'],{})
        for role,allowed,denied in [('chat',DB,BUS),('delivery',BUS,DB),('backup',DB,BUS)]:
            dest=[p['podSelector']['matchLabels'] for e in rules['allow-'+role]['egress'] for p in e['to']]
            self.assertIn(allowed,dest)
            self.assertNotIn(denied,dest)

    def test_membership(self):
        members=['rabbit@mq6-server-'+i+'.mq6-nodes' for i in '012']
        row=dict(type='quorum',members=members,online=members,leader=members[2])
        self.assertEqual(leader(row),'mq6-server-2')
        self.assertTrue(healthy({LOG:row,WS:row}))
        self.assertFalse(healthy({LOG:row,WS:dict(row,online=members[:2])}))
        with self.assertRaises(RuntimeError):
            leader(dict(leader='rabbit@other-host'))

    def test_archive(self):
        with TemporaryDirectory() as tmp, patch.object(b,'BACKUPS',Path(tmp)):
            d=Path(tmp)/'20261217T010000Z-step6-copy-123'
            d.mkdir()
            for file in b.FILES:
                (d/file).write_text(json.dumps({'id':d.name}))
            (d/'SHA256SUMS').write_text(''.join(hashlib.sha256((d/f).read_bytes()).hexdigest()+'  '+f+'\n'
                                                 for f in b.FILES))
            self.assertEqual(b.verify(d),d)
            (d/'chat.dump').write_text('corrupt')
            with self.assertRaises(RuntimeError):
                b.verify(d)
            self.assertEqual(b.cron('test')['spec']['concurrencyPolicy'],'Forbid')

    def test_backup_privileges(self):
        with TemporaryDirectory() as root, patch.object(b,'BACKUPS',Path(root)):
            pod=b.cron('test')['spec']['jobTemplate']['spec']['template']['spec']
            self.assertFalse(pod['automountServiceAccountToken'])
            co=pod['containers'][0]
            self.assertTrue(co['securityContext']['runAsNonRoot'])
            self.assertEqual(co['env'][-1]['valueFrom']['secretKeyRef']['name'],'step6-reader')
