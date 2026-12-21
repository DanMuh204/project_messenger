import http from 'k6/http';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';
import { randomBytes } from 'k6/crypto';

const users = JSON.parse(__ENV.FIXTURE);
const mode = __ENV.MODE;
const count = new Counter('successes');
const errors = new Counter('invalid');
const first = new Counter('first');
const second = new Counter('second');
const ips = __ENV.IPS.split(',');
export const options = {
  scenarios: { lab: { executor:'constant-arrival-rate', rate:Number(__ENV.RATE),
    timeUnit:'1s', duration:__ENV.DURATION_S+'s', preAllocatedVUs:12, maxVUs:60, gracefulStop:'5s' } },
  summaryTrendStats:['avg','med','p(95)','p(99)'],
};
function uuid() {
  const b = new Uint8Array(randomBytes(16));
  b[6]=(b[6]&15)|64;
  b[8]=(b[8]&63)|128;
  const s=Array.from(b, x=>('0'+x.toString(16)).slice(-2)).join('');
  return [s.slice(0,8),s.slice(8,12),s.slice(12,16),s.slice(16,20),s.slice(20)].join('-');
}
export default function () {
  const i = exec.scenario.iterationInTest;
  const user = users[(i+Math.floor(i/10))%users.length];
  const op = mode==='mixed' ? (i%10<7?'history':i%10<9?'send':'list') : mode;
  const url = 'http://127.0.0.1:8001'+(op==='hello'?'/hello':op==='list'?'/dialogs':user.path);
  const params = {headers:{Authorization:'Bearer '+user.token,'Content-Type':'application/json'},timeout:'3s'};
  const id = uuid();
  const res = op==='send'?http.post(url,JSON.stringify({text:id,client_message_id:id}),params):http.get(url,params);
  const ip=res.headers['X-Served-By'];
  let ok=false;
  try {
    const body=res.json();
    ok=!!ip && (op==='send'?res.status===201 && body.text===id && !!body.message_id:
        res.status===200 && (op==='hello'?body.service==='chat':op==='history'?body.items.length>0:
        Array.isArray(body)||Array.isArray(body.items)));
  } catch (_) {}
  count.add(ok?1:0);
  errors.add(ok?0:1);
  first.add(ok && ip===ips[0]?1:0);
  second.add(ok && ip===ips[1]?1:0);
}
export function handleSummary(data) {
  const m=data.metrics;
  const n=k=>m[k]?m[k].values.count:0;
  return {stdout:'RESULT '+JSON.stringify({ok:n('successes'),bad:n('invalid'),a:n('first'),b:n('second'),
    drop:n('dropped_iterations'),ms:m.http_req_duration.values,seconds:data.state.testRunDurationMs/1000})+'\n'};
}
