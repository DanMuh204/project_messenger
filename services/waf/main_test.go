package main

import (
 "testing"
 "time"
 "net/http/httptest"
 "strings"
)

func TestWindow(t *testing.T) {
 s:=window{hits:make(map[string][]time.Time)}
 now:=time.Now()
 clock:=func() time.Time{return now}
 for i:=0;i<100;i++ {if !s.allow("a",100,clock){t.Fatal(i)}}
 now=now.Add(59*time.Second)
 if s.allow("a",100,clock)||!s.allow("b",100,clock)||!s.allow("a",101,clock){t.Fatal("isolation or update")}
 now=now.Add(time.Second)
 if !s.allow("a",2,clock)||s.allow("a",2,clock){t.Fatal("expiry")}
}

func TestInspection(t *testing.T){
 for body,want:=range map[string]string{
  `{"text":"Привет, как дела?"}`:"",
  `{"nested":["\u003cscript>alert(1)</script>"]}`:"xss",
  `{"username":"1 UNION SELECT 1,2,3"}`:"sqli",
  `{"password":"<script>alert(1)</script>"}`:"",
 }{
  r:=httptest.NewRequest("POST","/auth/login",strings.NewReader(body))
  if _,got:=inspect(r);got!=want {t.Errorf("want %q got %q",want,got)}
 }
}
