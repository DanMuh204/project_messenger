import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'tools'))
import databases as split


class Split(unittest.TestCase):
    def test_manifest(self):
        clusters = list(split.clusters())
        self.assertEqual([c['metadata']['name'] for c in clusters], ['pg-auth','pg-chat'])
        for c in clusters:
            self.assertEqual(c['spec']['instances'], 2)
            self.assertEqual(c['spec']['affinity']['podAntiAffinityType'], 'required')
        roles = {'auth':'pg-auth', 'chat':'pg-chat', 'outbox':'pg-chat'}
        rules = {p['metadata']['name']:p['spec'] for p in split.split_policies({'10.0.0.1'})}
        for app in split.apps('test'):
            name = app['metadata']['name']
            env = app['spec']['template']['spec']['containers'][0]['env']
            self.assertEqual(next(e['value'] for e in env if e['name']=='PGHOST'), roles[name]+'-rw')
            targets = [peer['podSelector']['matchLabels'][split.PG]
                       for rule in rules['allow-'+name]['egress'] for peer in rule['to']
                       if split.PG in peer.get('podSelector', {}).get('matchLabels', {})]
            self.assertEqual(targets,[roles[name]])
        for db in set(roles.values()):
            sources = {peer.get('podSelector',{}).get('matchLabels',{}).get(split.LABEL)
                       for rule in rules['allow-'+db]['ingress'] for peer in rule['from']}
            self.assertEqual(sources-{None}, {r for r,v in roles.items() if v==db}|{'backup'})
