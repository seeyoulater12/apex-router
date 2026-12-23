#!/usr/bin/env python3
"""APEX ROUTER - intelligent single-provider routing. One AI per prompt."""
import subprocess,sys,time,os,hashlib,json,re
BASE=os.path.expanduser("~/workspace/custom-connectors"); DIR=os.path.expanduser("~/workspace/ai-router")
# registry: quality 0-10, cost (free=0), context k, strengths
REG={
 "groq":{"q":8,"ctx":128,"lat":1,"tags":["fast","code","chat","math"]},
 "gemini":{"q":9,"ctx":1000,"lat":3,"tags":["long","image","pdf","reason","research"]},
 "zai":{"q":8,"ctx":128,"lat":8,"tags":["code","reason","chat"]},
 "kilo":{"q":9,"ctx":200,"lat":6,"tags":["code","reason"]},
 "cloudflare":{"q":7,"ctx":128,"lat":5,"tags":["chat","fast"]},
 "cohere":{"q":7,"ctx":128,"lat":4,"tags":["embed","research","long"]},
 "novita":{"q":8,"ctx":128,"lat":5,"tags":["chat","code"]},
}
STRAT={"balanced":(.4,.2,.2,.2),"quality":(.7,.05,.1,.15),"fast":(.2,.1,.6,.1),"cheap":(.2,.6,.1,.1),"reliable":(.3,.1,.1,.5)}
def load(f):
 try:return json.load(open(f))
 except:return {}
def save(f,d):
 try:json.dump(d,open(f,"w"))
 except:pass
def classify(p):
 low=p.lower()
 if any(w in low for w in ["code","python","bug","function","debug","script"]):return "code"
 if any(w in low for w in ["translate","correct","grammar"]):return "fast"
 if any(w in low for w in ["prove","reason","math","calculate","logic"]):return "reason"
 if len(p)>3000:return "long"
 if len(p)<200:return "fast"
 return "chat"
def score(name,task,strat,stats):
 r=REG[name]; wq,wc,wl,wr=STRAT.get(strat,STRAT["balanced"])
 q=r["q"]/10+(0.15 if task in r["tags"] else 0)
 s=stats.get(name,{}); tot=s.get("ok",0)+s.get("fail",0)
 lat=s["sec"]/tot if tot else r["lat"]; rel=(s["ok"]/tot if tot else .9)
 return wq*q+wc*1+wl*(1/max(lat,.1))+wr*rel,lat,rel
def main():
 args=sys.argv[1:]; strat="balanced"; explain=False
 while args and args[0] in ("--strategy","--explain"):
  if args[0]=="--explain":explain=True;args=args[1:]
  else:strat,args=args[1],args[2:]
 prompt=" ".join(args)
 if not prompt:print(__doc__);return 2
 task=classify(prompt); stats=load(os.path.join(DIR,"stats.json"))
 ranked=sorted(REG,key=lambda n:-score(n,task,strat,stats)[0])
 if explain:
  for n in ranked:print(n,round(score(n,task,strat,stats)[0],3),file=sys.stderr)
 cache=load(os.path.join(DIR,"cache.json")); key=hashlib.sha256(prompt.encode()).hexdigest()
 if key in cache:print(cache[key]);print("[apex: cache]",file=sys.stderr);return 0
 calls=0
 for name in ranked:
  if calls>=2:break
  calls+=1
  t=time.time()
  try:
   r=subprocess.run([sys.executable,f"{BASE}/custom.{name}/bin/{name}.py",prompt],capture_output=True,text=True,timeout=90)
   ok=r.returncode==0 and bool(r.stdout.strip())
  except Exception:ok=False;r=None
  dt=time.time()-t; e=stats.setdefault(name,{"ok":0,"fail":0,"sec":0});e["ok" if ok else "fail"]+=1;e["sec"]+=dt;save(os.path.join(DIR,"stats.json"),stats)
  if ok:
   cache[key]=r.stdout.strip();save(os.path.join(DIR,"cache.json"),cache)
   print(r.stdout.strip());print(f"[apex: {name} task={task} strat={strat} {dt:.1f}s]",file=sys.stderr);return 0
 print("All providers failed",file=sys.stderr);return 1
if __name__=="__main__":sys.exit(main())
