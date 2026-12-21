package main

import (
 "fmt"
 "log"
 "net/http"
 "sync/atomic"
 "time"
)

// Closed set of labels. Never expose peer addresses or request content.
var requests atomic.Uint64
var blocked = map[string]*atomic.Uint64{
 "sqli": {}, "xss": {}, "rate": {}, "size": {}, "other": {},
}

func countBlock(rule string) {
 c := blocked[rule]
 if c == nil { c = blocked["other"] }
 c.Add(1)
}

func (s *window) metrics(w http.ResponseWriter, r *http.Request) {
 cutoff := time.Now().Add(-time.Minute)
 active := 0
 s.Lock()
 for _, h := range s.hits {
  if len(h)>0 && h[len(h)-1].After(cutoff) {active++}
 }
 s.Unlock()
 w.Header().Set("Content-Type","text/plain; version=0.0.4; charset=utf-8")
 fmt.Fprintf(w, "# TYPE messenger_waf_requests_total counter\nmessenger_waf_requests_total %d\n",requests.Load())
 fmt.Fprintf(w, "# TYPE messenger_waf_rate_limit gauge\nmessenger_waf_rate_limit %d\n",limit.Load())
 fmt.Fprintf(w, "# TYPE messenger_waf_tracked_ips gauge\nmessenger_waf_tracked_ips %d\n",active)
 fmt.Fprintln(w, "# TYPE messenger_waf_blocked_total counter")
 for reason,c := range blocked {
  fmt.Fprintf(w,"messenger_waf_blocked_total{reason=%q} %d\n",reason,c.Load())
 }
}

func (s *window) serveMetrics() {
 mux:=http.NewServeMux()
 mux.HandleFunc("GET /metrics",s.metrics)
 srv:=http.Server{Addr:":9102",Handler:mux,ReadTimeout:5*time.Second,WriteTimeout:5*time.Second,IdleTimeout:30*time.Second}
 log.Print(srv.ListenAndServe())
}
