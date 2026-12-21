// The only listener is local to the HAProxy pod.
package main

import (
 "bytes"
 "encoding/json"
 "io"
 "log"
 "os"
 "crypto/rand"
 "encoding/hex"
 "net/http"
 "net/http/httputil"
 "net/url"
 "strings"
 "sync"
 "sync/atomic"
 "time"

 inj "github.com/corazawaf/libinjection-go"
)

type window struct {
 sync.Mutex
 hits map[string][]time.Time
 total int
 nextGC time.Time
}

func (s *window) allow(ip string, limit int, clock func() time.Time) bool {
 s.Lock()
 defer s.Unlock()
 now := clock()
 cutoff := now.Add(-time.Minute)
 if !now.Before(s.nextGC) {
  for k, h := range s.hits {
   if !h[len(h)-1].After(cutoff) {s.total-=len(h);delete(s.hits,k)}
  }
  s.nextGC=now.Add(time.Minute)
 }
 h:=s.hits[ip]
 if h==nil && len(s.hits)>=20000 {return false}
 for len(h)>0 && !h[0].After(cutoff) {s.total--;h=h[1:]}
 s.hits[ip]=h
 if len(h)>=limit || s.total>=1000000 {
  if len(h)==0 {delete(s.hits,ip)}
  return false
 }
 s.total++
 s.hits[ip]=append(h,now)
 return true
}

func detect(v any) string {
 switch x:=v.(type) {
 case string:
  if inj.IsXSS(x) {return "xss"}
  if ok,_:=inj.IsSQLi(x); ok {return "sqli"}
 case []any:
  for _,item:=range x {if rule:=detect(item);rule!="" {return rule}}
 case map[string]any:
  for key,item:=range x {
   if rule:=detect(key);rule!="" {return rule}
   if rule:=detect(item);rule!="" {return rule}
  }
 }
 return ""
}

func inspect(r *http.Request) (int,string) {
 query,err:=url.ParseQuery(r.URL.RawQuery)
 if err!=nil {return 400,"query"}
 for key,vals:=range query {
  for _,v:=range append(vals,key) {
   if rule:=detect(v);rule!="" {return 403,rule}
  }
 }
 for _,part:=range strings.Split(r.URL.Path,"/") {
  if rule:=detect(part);rule!="" {return 403,rule}
 }
 if r.Header.Get("Content-Encoding")!="" {return 415,"encoding"}
 const maxBody=65536
 body,err:=io.ReadAll(io.LimitReader(r.Body,maxBody+1))
 r.Body.Close()
 if err!=nil {return 400,"body"}
 if len(body)>maxBody {return 413,"size"}
 r.Body=io.NopCloser(bytes.NewReader(body))
 if len(body)>0 {
  var data any
  if json.Unmarshal(body,&data)!=nil {return 400,"json"}
  // Passwords are opaque credentials, never interpreted as application text.
  if obj,ok:=data.(map[string]any);ok && (strings.HasPrefix(r.URL.Path,"/auth/") || strings.HasPrefix(r.URL.Path,"/admin/users")) {
   delete(obj,"password")
   delete(obj,"new_password")
  }
  if rule:=detect(data);rule!="" {return 403,rule}
 }
 return 0,""
}

var limit atomic.Int64

func syncPolicy() {
 client:=http.Client{Timeout:2*time.Second}
 for {
  res,err:=client.Get("http://auth.messenger.svc.cluster.local:8000/internal/waf-limit")
  if err==nil {
   var n int64
   if res.StatusCode==200 && json.NewDecoder(res.Body).Decode(&n)==nil && n>=1 && n<=10000 {
    limit.Store(n)
   }
   res.Body.Close()
  }
  time.Sleep(time.Second)
 }
}

func main(){
 go syncPolicy()
 s:=window{hits:make(map[string][]time.Time)}
 go s.serveMetrics()
 upstream,_:=url.Parse("http://127.0.0.1:18082")
 proxy:=&httputil.ReverseProxy{Rewrite:func(p *httputil.ProxyRequest){
  p.SetURL(upstream)
  p.Out.Host=p.In.Host
  p.Out.Header.Del("X-Waf-Source")
 }}
 handler:=http.HandlerFunc(func(w http.ResponseWriter,r *http.Request){
  ip:=r.Header.Get("X-Waf-Source")
  n:=int(limit.Load())
  if n==0 || ip=="" {http.Error(w,"Policy unavailable",503);return}
  requests.Add(1)
  status,rule:=0,""
  if !s.allow(ip,n,time.Now) {status,rule=429,"rate"} else {status,rule=inspect(r)}
  if status!=0 {
   countBlock(rule)
   var id [16]byte
   rand.Read(id[:])
   _ = json.NewEncoder(os.Stdout).Encode(map[string]any{
    "category":"security", "service":"waf", "event":"waf_block", "result":"failure",
    "timestamp":time.Now().UTC().Format(time.RFC3339Nano), "event_id":hex.EncodeToString(id[:]),
    "source_ip":ip, "rule":rule, "status":status,
   })
   w.Header().Set("X-WAF-Rule",rule)
   w.Header().Set("Cache-Control","no-store")
   http.Error(w,http.StatusText(status),status)
   return
  }
  proxy.ServeHTTP(w,r)
 })
 server:=http.Server{Addr:"127.0.0.1:18081",Handler:handler,ReadTimeout:15*time.Second,IdleTimeout:30*time.Second}
 log.Fatal(server.ListenAndServe())
}
