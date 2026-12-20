"""Step 6 deliberately cannot target the Step 5 cluster."""
import subprocess
import time
from pathlib import Path
from kube import Cluster, ROOT, run

NAME = 'messenger-step6'
CTX = 'kind-' + NAME
WORKERS = {NAME + '-worker' + suffix for suffix in ('', '2', '3')}
CONTROL = NAME + '-control-plane'
ORIGIN = 'http://127.0.0.1:8001'
BACKUPS = Path.home() / 'messenger-backups' / NAME
REPORTS = ROOT / '.step6-results'
PG = 'cnpg.io/cluster'
MQ = 'app.kubernetes.io/name'


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def until(fn, seconds=180, label='operation', delay=1):
    end = time.monotonic() + seconds
    error = None
    while True:
        try:
            result = fn()
            if result:
                return result
        except (RuntimeError, subprocess.TimeoutExpired, KeyError) as e:
            error = e
        if time.monotonic() >= end:
            raise RuntimeError('Timeout: ' + label) from error
        time.sleep(delay)


class Lab(Cluster):
    def __init__(self):
        self.context = CTX

    def verify(self):
        nodes = self.get('nodes')['items']
        require({n['metadata']['name'] for n in nodes} == WORKERS | {CONTROL},
                'Expected dedicated four-node kind-messenger-step6')
        local = run(['kind', 'get', 'nodes', '--name', NAME]).stdout.split()
        require(set(local) == WORKERS | {CONTROL}, 'Local kind nodes mismatch')
        for n in nodes:
            name = n['metadata']['name']
            uid = run(['docker','exec',name,'cat','/etc/machine-id']).stdout.strip()
            require(uid and uid == n['status']['nodeInfo']['machineID'], 'Local machine ID mismatch')

    def primary(self):
        return self.get('clusters.postgresql.cnpg.io','pg6')['status']['currentPrimary']

    def sql(self, query, db='postgres', pod=None):
        return self.call('exec','-i',pod or self.primary(),'-c','postgres','--',
                         'psql','-XqAt','-v','ON_ERROR_STOP=1','-d',db,
                         input=query+'\n', timeout=14).stdout.strip()

    def mq(self, pod, *args, **kw):
        return self.call('exec',pod,'-c','rabbitmq','--','rabbitmqctl',*args,
                         timeout=25,**kw).stdout.strip()

    def queues(self, pod='mq6-server-0'):
        """Read quorum membership from an explicitly surviving Rabbit node.

        Administration only. The data-path assertions still use browser HTTP,
        publisher confirms and an actual WebSocket, never this tunnel.
        """
        import base64
        import selectors
        import httpx
        secret = self.get('secret','mq6-default-user')['data']
        auth = tuple(base64.b64decode(secret[k]).decode() for k in ('username','password'))
        cmd = self.cmd('port-forward','--address=127.0.0.1','pod/'+pod,':15672')
        with subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True) as proc:
            try:
                with selectors.DefaultSelector() as sel:
                    sel.register(proc.stdout,selectors.EVENT_READ)
                    require(sel.select(timeout=8),'RabbitMQ diagnostics tunnel timeout')
                    line = proc.stdout.readline().strip()
                require(line.startswith('Forwarding from 127.0.0.1:'),'No local management endpoint')
                port = int(line.split(':',1)[1].split()[0])
                base = f'http://127.0.0.1:{port}/api/queues/messenger/'
                result = {}
                with httpx.Client(auth=auth,trust_env=False,timeout=6) as client:
                    for q in ('delivery.message-created','delivery.websocket'):
                        row = client.get(base+q).raise_for_status().json()
                        result[q] = {k:row[k] for k in ('name','type','leader','members','online',
                                                       'messages_ready','consumers')}
                return result
            except httpx.HTTPError as exc:
                raise RuntimeError('RabbitMQ management request unavailable') from exc
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()

