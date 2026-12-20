"""Archive both databases and exercise pg_restore with no access to the live network."""
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from uuid import uuid4
from kube import ROOT
from lab import BACKUPS, CONTROL, require, until

PATTERN = re.compile(r'\d{8}T\d{6}Z-step6-copy-[a-z0-9-]+')
FILES = {'chat.dump','auth.dump','manifest.json'}


def cron(tag):
    # Map the caller UID onto the host directory (including GitHub runner Linux).
    uid=BACKUPS.stat().st_uid
    require(uid>0,'Backup destination must be owned by a non-root user')
    volume='copies'
    pod={'nodeSelector':{'kubernetes.io/hostname':CONTROL},
         'tolerations':[{'key':'node-role.kubernetes.io/control-plane','operator':'Exists','effect':'NoSchedule'}],
         'automountServiceAccountToken':False,'enableServiceLinks':False,'restartPolicy':'Never',
         'volumes':[{'name':volume,'hostPath':{'path':'/step6-backups','type':'Directory'}}],
         'containers':[{'name':'backup','image':'postgres:17',
             'securityContext':{'runAsUser':uid,'runAsNonRoot':True,'allowPrivilegeEscalation':False,
                                'capabilities':{'drop':['ALL']},'seccompProfile':{'type':'RuntimeDefault'}},
             'volumeMounts':[{'name':volume,'mountPath':'/copies'}],
             'command':['sh','-ec',(ROOT/'infra/step6/backup.sh').read_text()],
             'env':[{'name':'PGHOST','value':'pg6-rw'},{'name':'PGUSER','value':'step6_reader'},
                    {'name':'REVISION','value':tag},{'name':'PGCONNECT_TIMEOUT','value':'10'},
                    {'name':'PGPASSWORD','valueFrom':{'secretKeyRef':{'name':'step6-reader','key':'password'}}}]}]}
    template={'metadata':{'labels':{'app.kubernetes.io/component':'backup',
                                    'app.kubernetes.io/part-of':'messenger'}},'spec':pod}
    return {'kind':'CronJob','apiVersion':'batch/v1','metadata':{'name':'step6-copy','namespace':'messenger'},
            'spec':{'schedule':'*/30 * * * *','concurrencyPolicy':'Forbid','startingDeadlineSeconds':300,
                    'successfulJobsHistoryLimit':2,'failedJobsHistoryLimit':2,
                    'jobTemplate':{'spec':{'template':template,'backoffLimit':3,'activeDeadlineSeconds':600,
                                           'ttlSecondsAfterFinished':86400}}}}


def copies():
    return sorted((p for p in BACKUPS.iterdir() if PATTERN.fullmatch(p.name)
                   and not p.is_symlink() and p.is_dir()),reverse=True)


def verify(path):
    require(path.parent==BACKUPS and PATTERN.fullmatch(path.name) and not path.is_symlink(),'Bad backup path')
    require(not any((path/k).is_symlink() for k in FILES|{'SHA256SUMS'}),'Unexpected symlink')
    sums={}
    for line in (path/'SHA256SUMS').read_text().splitlines():
        digest,key=line.split()
        require(key in FILES and key not in sums,'Unknown archive member')
        with (path/key).open('rb') as stream:
            require(hashlib.file_digest(stream,'sha256').hexdigest()==digest,'Corrupt '+key)
        sums[key]=digest
    require(sums.keys()==FILES and json.loads((path/'manifest.json').read_text())['id']==path.name,
            'Incomplete or mismatched backup')
    return path


def age(path):
    return round((datetime.now(timezone.utc)-datetime.strptime(path.name[:16],'%Y%m%dT%H%M%SZ')
                  .replace(tzinfo=timezone.utc)).total_seconds(),2)


def create(c):
    job='step6-copy-'+uuid4().hex[:10]
    c.call('create','job',job,'--from=cronjob/step6-copy')
    c.call('wait','--for=condition=complete','job/'+job,'--timeout=620s',timeout=640)
    return verify(next(p for p in copies() if '-'+job+'-' in p.name))


def restore(path, expected=None):
    start=time.monotonic()
    verify(path)
    name='restore-'+uuid4().hex
    def docker(*args,stdin=None):
        r=subprocess.run(['docker',*args],stdin=stdin,capture_output=True,timeout=900)
        require(r.returncode==0,'Restore failed at '+args[0]+' (private output suppressed)')
        return r.stdout.decode().strip()
    def query(db,sql):
        return docker('exec',name,'psql','-XqAt','-U','postgres','-v','ON_ERROR_STOP=1','-d',db,'-c',sql)
    docker('run','-d','--network','none','--name',name,'-e','POSTGRES_HOST_AUTH_METHOD=trust',
           'postgres:17','-c','listen_addresses=')
    try:
        until(lambda:docker('exec',name,'sh','-ec',
              'test "$(cat /proc/1/comm)" = postgres && pg_isready -U postgres'),90,'restore DB')
        for db in ('auth','chat'):
            query('postgres',f'CREATE ROLE {db}_app LOGIN')
            query('postgres',f'CREATE DATABASE {db}_db OWNER {db}_app')
            query('postgres',f'REVOKE ALL ON DATABASE {db}_db FROM PUBLIC')
            with (path/(db+'.dump')).open('rb') as stream:
                docker('exec','-i',name,'pg_restore','--no-owner','--no-acl','--exit-on-error',
                       '--single-transaction','-U',db+'_app','-d',db+'_db',stdin=stream)
        query('auth_db','UPDATE refresh_sessions SET revoked_at=now() WHERE revoked_at IS NULL')
        users=set(query('auth_db','SELECT user_id FROM users').splitlines())
        peers=set(query('chat_db','SELECT participant_a FROM dialogs UNION SELECT participant_b FROM dialogs').splitlines())
        require(peers<=users,'Missing dialog owner')
        require(query('chat_db','SELECT count(*) FROM dialogs d WHERE last_seq <> '
                      '(SELECT count(*) FROM messages m WHERE m.dialog_id=d.dialog_id)')=='0','Sequence mismatch')
        if expected:
            from argon2 import PasswordHasher
            from uuid import UUID
            dialog,ids,login,password=expected
            require(re.fullmatch('lab[a-f0-9]+',login),'Bad probe login')
            PasswordHasher().verify(query('auth_db',f"SELECT password_hash FROM users WHERE username='{login}'"),password)
            dialog=str(UUID(dialog))
            restored=query('chat_db',f"SELECT message_id FROM messages WHERE dialog_id='{dialog}' ORDER BY seq")
            require(restored.splitlines()==ids,'Wrong restored message IDs or order')
            query('chat_db',f"""BEGIN; SET ROLE chat_app;
              UPDATE dialogs SET last_seq=last_seq+1 WHERE dialog_id='{dialog}';
              INSERT INTO messages(message_id,dialog_id,sender_id,client_message_id,seq,text)
              SELECT gen_random_uuid(),dialog_id,participant_a,gen_random_uuid(),last_seq,'restore probe'
              FROM dialogs WHERE dialog_id='{dialog}'; ROLLBACK;""")
        return dict(backup=path.name,users=len(users),messages=int(query('chat_db','SELECT count(*) FROM messages')),
                    fixture=bool(expected),restore_s=round(time.monotonic()-start,2))
    finally:
        docker('rm','-fv',name)
