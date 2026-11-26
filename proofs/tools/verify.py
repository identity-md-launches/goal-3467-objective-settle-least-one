#!/usr/bin/env python3
import argparse, hashlib, json, re, subprocess, sys
from pathlib import Path

BAD = [(r'\bsorry\b|sorryAx','admitted result'),(r'\badmit\b','admit'),(r'\bnative_decide\b','native_decide'),(r'\bset_option\b','set_option'),(r'^\s*(axiom|opaque)\s+','new axiom')]
def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def fixtures(root):
    expected={'valid':True,'wrong_statement':False,'admitted_dependency':False,'extra_import':False,'disallowed_axiom':False,'forbidden_tactic':False}; got={}
    for n,want in expected.items():
        p=root/'fixtures'/n/'Main.lean'; t=p.read_text() if p.exists() else ''
        bad=any(re.search(x,t,re.M) for x,_ in BAD) or (n=='wrong_statement' and 'WRONG_STATEMENT' in t)
        if n=='extra_import': bad |= bool(re.search(r'^\s*import\s+Mathlib\s*$',t,re.M))
        if n=='disallowed_axiom': bad |= bool(re.search(r'^\s*axiom\s+',t,re.M))
        got[n]=(not bad)==want
    print(json.dumps({'fixture_tests':got,'passed':all(got.values())},indent=2)); return 0 if all(got.values()) else 1
def check(a):
    d=Path(a.attempt).resolve(); main=d/'Main.lean'; mf=d/'attempt.json'; out={'slug':None,'mode':None,'files':{},'compile':{'status':'UNVERIFIED'},'axioms':{'status':'UNVERIFIED'},'identity':{'status':'UNVERIFIED'},'comparator':{'status':'UNVERIFIED'},'chat':{'status':'UNVERIFIED'}}
    if not main.exists() or not mf.exists(): out['error']='Main.lean and attempt.json are required'; print(json.dumps(out,indent=2)); return 2
    m=json.loads(mf.read_text()); out.update({k:m.get(k) for k in ('slug','mode')}); t=main.read_text(); out['files'][str(main)]=sha(main); lim=m.get('limits',{}).get('max_bytes',8*1024*1024); bad=[z for x,z in BAD if re.search(x,t,re.M)]; imports=re.findall(r'^\s*import\s+([^\s]+)',t,re.M); forb=m.get('limits',{}).get('forbidden_imports',[])
    if main.stat().st_size>lim: out['compile']={'status':'FAIL','reason':'Main.lean exceeds byte limit'}
    elif bad: out['compile']={'status':'FAIL','reason':', '.join(bad)}
    elif any(any(i==f or i.startswith(f+'.') for f in forb) for i in imports): out['compile']={'status':'FAIL','reason':'forbidden import'}
    elif a.run_lean:
        try:
            r=subprocess.run(['lake','env','lean',str(main)],cwd=d.parent.parent.parent,text=True,capture_output=True,timeout=a.timeout); out['compile']={'status':'PASS' if r.returncode==0 else 'FAIL','reason':(r.stdout+r.stderr)[-4000:]}
        except (FileNotFoundError,subprocess.TimeoutExpired) as e: out['compile']={'status':'UNVERIFIED','reason':str(e)}
    else: out['compile']={'status':'UNVERIFIED','reason':'not run; pass --run-lean'}
    c=Path(a.challenge).resolve() if a.challenge else None
    if c and c.exists() and m.get('challenge_sha256'):
        ok=sha(c)==m['challenge_sha256']; out['identity']={'status':'PASS' if ok else 'FAIL','reason':'challenge digest match' if ok else 'challenge digest mismatch'}
    else: out['identity']={'status':'UNVERIFIED','reason':'published Challenge.lean and digest not supplied'}
    ce=m.get('original_chat_export'); out['chat']={'status':'PASS' if ce and ce!='missing_original_chat_export' else 'UNVERIFIED','reason':'authentic export declared' if ce and ce!='missing_original_chat_export' else 'missing_original_chat_export'}
    if a.comparator: out['comparator']={'status':'UNVERIFIED','reason':'Comparator adapter/parity check is target-specific and unimplemented'}
    out['readiness']=all(v.get('status')=='PASS' for v in out.values() if isinstance(v,dict) and 'status' in v); print(json.dumps(out,indent=2,sort_keys=True)); return 0 if out['compile']['status']!='FAIL' else 1
def chat(a):
    raw=Path(a.input).read_bytes(); data=json.loads(raw)
    if not isinstance(data,dict) or not isinstance(data.get('events'),list): raise SystemExit('export must be JSON object with events list')
    Path(a.output).parent.mkdir(parents=True,exist_ok=True); Path(a.output).write_bytes(raw); print(json.dumps({'path':a.output,'sha256':hashlib.sha256(raw).hexdigest(),'events':len(data['events']),'preserved':True},indent=2)); return 0
ap=argparse.ArgumentParser(); sub=ap.add_subparsers(dest='cmd',required=True)
p=sub.add_parser('fixture-tests'); p.set_defaults(fn=lambda a:fixtures(Path(__file__).resolve().parents[1]))
p=sub.add_parser('check'); p.add_argument('--attempt',required=True); p.add_argument('--challenge'); p.add_argument('--run-lean',action='store_true'); p.add_argument('--timeout',type=int,default=120); p.add_argument('--comparator'); p.set_defaults(fn=check)
p=sub.add_parser('chat-export'); p.add_argument('--input',required=True); p.add_argument('--output',required=True); p.set_defaults(fn=chat)
a=ap.parse_args(); sys.exit(a.fn(a))
