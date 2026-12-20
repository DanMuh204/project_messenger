import re
from lab import require
LOG='delivery.message-created'
WS='delivery.websocket'


def healthy(rows):
    return all(rows[q]['type']=='quorum' and len(rows[q]['members'])==3
               and set(rows[q]['online'])==set(rows[q]['members'])
               and rows[q]['leader'] in rows[q]['online'] for q in (LOG,WS))


def leader(row):
    pod=row['leader'].split('@')[-1].split('.')[0]
    require(re.fullmatch('mq6-server-[012]',pod),'Unexpected leader')
    return pod


