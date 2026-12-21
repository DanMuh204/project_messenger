import http from 'k6/http';
import { check } from 'k6';
export const options = {
  vus: 2, iterations: 50,
  thresholds: {checks:['rate==1'],http_req_failed:['rate==0']},
};
export default function () {
  const r=http.get('https://127.0.0.1:8001/hello');
  check(r, {'TLS and Chat': x=>x.status===200 && x.json('service')==='chat' && !!x.headers['X-Served-By']});
}
