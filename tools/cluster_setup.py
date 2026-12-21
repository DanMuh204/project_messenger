"""Provision a NEW disposable local lab without touching existing clusters."""
import subprocess
import tempfile
import yaml
from lab import NAME, CTX, BACKUPS, ROOT, require
from kube import documents

CALICO = 'https://raw.githubusercontent.com/projectcalico/calico/v3.33.0/manifests/'
CNPG = 'https://raw.githubusercontent.com/cloudnative-pg/cloudnative-pg/release-1.31/releases/cnpg-1.31.0.yaml'
RABBIT = 'https://github.com/rabbitmq/cluster-operator/releases/download/v2.23.0/cluster-operator.yml'


def config():
    cfg, = documents('infra/cluster/kind.yaml')
    # Renew leases every 4s. Allow >4 missed renewals before evicting
    # the dead primary endpoint, leaving time for promotion and reconnect.
    cfg['kubeadmConfigPatches'] = [
        yaml.safe_dump({'apiVersion':'kubeadm.k8s.io/v1beta4','kind':'ClusterConfiguration',
                        'controllerManager':{'extraArgs':[
                            {'name':'node-monitor-grace-period','value':'20s'},
                            {'name':'node-monitor-period','value':'3s'}]}}),
        yaml.safe_dump({'apiVersion':'kubelet.config.k8s.io/v1beta1','kind':'KubeletConfiguration',
                        'nodeLeaseDurationSeconds':16,'nodeStatusUpdateFrequency':'4s'})]
    control = cfg['nodes'][0]
    control['extraPortMappings'][0]['hostPort'] = 8001
    control['extraMounts'] = [{'hostPath':str(BACKUPS), 'containerPath':'/step6-backups'}]
    cfg['nodes'].extend({'role':'worker'} for _ in range(3))
    return cfg


def setup():
    require(NAME not in subprocess.check_output(['kind','get','clusters'],text=True).split(),
            'Cluster exists. Use messenger.py status.')
    BACKUPS.mkdir(mode=0o700,parents=True,exist_ok=True)
    require(not BACKUPS.is_symlink() and not any(BACKUPS.iterdir()),
            'Archive previous backup directory before creating an unrelated lab')
    BACKUPS.chmod(0o700)
    with tempfile.NamedTemporaryFile('w') as f:
        yaml.safe_dump(config(),f)
        f.flush()
        subprocess.check_call(['kind','create','cluster','--name',NAME,'--config',f.name,
                               '--image','kindest/node:v1.37.0'])


def install():
    def k(*args):
        subprocess.check_call(['kubectl','--context',CTX,*args])
    for url in [CALICO+'v3_projectcalico_org.yaml',CALICO+'tigera-operator.yaml']:
        k('apply','--server-side','-f',url)
    k('wait','--for=condition=Established','crd/installations.operator.tigera.io','--timeout=180s')
    k('apply','-f',str(ROOT/'infra/cluster/calico.yaml'))
    k('wait','--for=condition=Ready','nodes','--all','--timeout=240s')
    cert = 'https://github.com/cert-manager/cert-manager/releases/download/v1.20.1/cert-manager.yaml'
    for url, ns, dep in [(cert,'cert-manager','cert-manager-webhook'),
                         (CNPG,'cnpg-system','cnpg-controller-manager'),
                         (RABBIT,'rabbitmq-system','rabbitmq-cluster-operator')]:
        k('apply','--server-side','-f',url)
        if ns=='cnpg-system':
            # Admission and reconciliation must stay reachable when ANY worker fails.
            import json
            placement={'nodeSelector':{'kubernetes.io/hostname':NAME+'-control-plane'},
                       'tolerations':[{'key':'node-role.kubernetes.io/control-plane',
                                       'operator':'Exists','effect':'NoSchedule'}]}
            k('-n',ns,'patch','deployment/'+dep,'--type=merge','-p',
              json.dumps({'spec':{'template':{'spec':placement}}}))
        k('-n',ns,'rollout','status','deployment/'+dep,'--timeout=180s')


if __name__ == '__main__':
    import argparse
    from lab import Lab
    p = argparse.ArgumentParser()
    p.add_argument('--resume',action='store_true')
    if not p.parse_args().resume:
        setup()
    Lab().verify()
    install()
