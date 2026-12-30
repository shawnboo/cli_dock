#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# CLI Dock 单文件 Python 版。Python 3.9+；Windows 10/11 推荐。
# 双击运行自动打开网页。无需 Node/npm/pip。网页资源、示例、托盘源码均内嵌。
# 运行数据写入脚本旁 data；Windows 托盘/PS参数绑定器会释放辅助 ps1。
# --port 7811 / --no-browser / --no-tray / --stop
# 双击需本机已安装标准 CPython 3.9+ 并关联 .py；非交互式启动建议关联 pythonw。
# 核心逻辑与资源已在沙箱检查；Windows浏览器/托盘/进程API需本机验收。
# Windows进程负载统计为托管主进程，不含子孙；SQLite数据与环境变量明文保存。
# 原版历史log文件保留可读；新版本数据库日志仅记录本版本启动后的输出。
# 关闭浏览器不停止任务，请使用网页右上角退出按钮或托盘退出。
# 首次启动读取原版同目录 data 数据；不改写原库，导入时关闭自动启动。
import os, sys, json, time, re, uuid, threading, subprocess, sqlite3, shutil
import signal, socket, webbrowser, argparse, base64, zlib, traceback
from pathlib import Path
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
from collections import deque
ROOT=Path(__file__).resolve().parent
WIN=os.name=='nt'
DATA=ROOT/'data'; LOGS=DATA/'logs'; DBFILE=DATA/'cli-dock-python.db'
LOCK=threading.RLock(); DONE=threading.Event(); TOKEN=uuid.uuid4().hex+uuid.uuid4().hex
RUNNING={}; RECENT={}; PENDING={}; NEXT={}; CONFIG={'settings':{},'apps':[]}
DB=None; SERVER=None; TRAY=None; BOOT=time.monotonic()
PS=str(Path(os.environ.get('SystemRoot',r'C:\Windows'))/'System32/WindowsPowerShell/v1.0/powershell.exe') if WIN else 'pwsh'
DEFAULTS=dict(python=sys.executable.replace('pythonw.exe','python.exe'),powershell=PS,stopGraceMs=2500,metricsEnabled=True,language='zh')
METRICS=dict(cpuPercent=None,memUsed=0,memTotal=0,dockMem=0); PROC_METRICS={}
def now(): return int(time.time()*1000)
def uid(p): return p+uuid.uuid4().hex[:12]
def dumps(x): return json.dumps(x,ensure_ascii=False,separators=(',',':'))
def tr(zh,en): return en if CONFIG['settings'].get('language')=='en' else zh
def resolve(raw):
    raw=str(raw or '').strip().strip('"')
    if not raw: return ''
    if not WIN: raw=raw.replace('\\','/')
    p=Path(os.path.expandvars(os.path.expanduser(raw)))
    return str((p if p.is_absolute() else ROOT/p).resolve())
def portable(raw):
    if not raw: return ''
    p=Path(raw)
    if not p.is_absolute(): return str(raw)
    for base,prefix in [(ROOT,''),(Path.home(),'~/')]:
        try: return prefix+str(p.resolve().relative_to(base.resolve()))
        except ValueError: pass
    return str(p)
def runtime(cmd): return {'.ps1':'ps1','.py':'py','.cmd':'cmd','.bat':'cmd','.exe':'exe'}.get(Path(cmd or '').suffix.lower(),'custom')
def schedule(raw=None):
    s=dict(enabled=False,mode='none',intervalValue=30,intervalUnit='minutes',times='',weekdays='',at='')
    if isinstance(raw,dict): s.update({k:v for k,v in raw.items() if k in s})
    if s['mode'] not in ['none','interval','daily','weekly','once']: s['mode']='none'
    if s['intervalUnit'] not in ['seconds','minutes','hours']: s['intervalUnit']='minutes'
    s['intervalValue']=max(.01,float(s['intervalValue'] or 30))
    if isinstance(s['times'],list): s['times']=','.join(map(str,s['times']))
    days=s['weekdays'] if isinstance(s['weekdays'],list) else re.split(r'[,;，、\s]+',str(s['weekdays']))
    aliases={'sun':0,'mon':1,'tue':2,'wed':3,'thu':4,'fri':5,'sat':6}; names=['周日','周一','周二','周三','周四','周五','周六']; parsed=[]
    for d in days:
        t=str(d).replace('星期','周'); n=int(t) if t.isdigit() else names.index(t) if t in names else aliases.get(t[:3].lower(),-1)
        if 0<=n<=6: parsed.append(n)
    s['weekdays']=','.join(map(str,sorted(set(parsed)))); s['enabled']=bool(s['enabled'])
    return s
def normalize(a):
    a=dict(a); defaults=dict(id=uid('app_'),name='未命名程序',description='',runtime=runtime(a.get('command','')),command='',args='',cwd='',env='',port='',params=[],values={},autoStart=False,autoRestart=False,maxRestarts=5,stopMode='force',schedule={},createdAt=now(),lastRun=None,runs=[])
    out={k:a.get(k,v) for k,v in defaults.items()}
    if not re.fullmatch(r'[\w-]+',str(out['id'])): raise ValueError('Invalid program id')
    out['schedule']=schedule(out['schedule']); out['maxRestarts']=max(0,min(100,int(out['maxRestarts'])))
    out['runs']=(out['runs'] or [])[:30]; out['params']=out['params'] or []; out['values']=out['values'] or {}
    out['command']=portable(out['command']); out['cwd']=portable(out['cwd']); out['port']=str(out['port'] or '')
    return out
def find(id):
    a=next((a for a in CONFIG['apps'] if a['id']==id),None)
    if a is None: raise ValueError(tr('程序不存在','Program not found'))
    return a
def save():
    with LOCK,DB: DB.execute('INSERT OR REPLACE INTO config VALUES(1,?)',(dumps(CONFIG),))
def import_old():
    old=DATA/'cli-dock.db'
    if old.exists():
        c=sqlite3.connect(str(old)); c.row_factory=sqlite3.Row
        try:
            apps=[]
            for row in c.execute('SELECT * FROM apps ORDER BY created_at'):
                r=dict(row); a={k:r[k] for k in ['id','name','description','runtime','command','args','cwd','env','port']}
                for new,oldkey in [('params','params_json'),('values','values_json'),('schedule','schedule_json'),('lastRun','last_run_json'),('runs','runs_json')]: a[new]=json.loads(r[oldkey])
                a.update(autoStart=False,autoRestart=bool(r['auto_restart']),maxRestarts=r['max_restarts'],stopMode=r['stop_mode'],createdAt=r['created_at']); apps.append(a)
            settings={}
            for k,v in c.execute('SELECT key,value FROM settings'):
                try: settings[k]=json.loads(v)
                except ValueError: settings[k]=v
            cfg=dict(apps=apps,settings=settings)
        finally: c.close()
    elif (DATA/'config.json').exists(): cfg=json.loads((DATA/'config.json').read_text(encoding='utf-8-sig'))
    else: return None
    for a in cfg.get('apps',[]):
        a['autoStart']=False
        for k in ['command','cwd']:
            p=a.get(k,'')
            if p and not Path(p).is_absolute() and not p.startswith('~'): a[k]=str((ROOT/'src'/p).resolve())
    return cfg

def init():
    global DB,CONFIG
    DATA.mkdir(exist_ok=True); LOGS.mkdir(exist_ok=True); (DATA/'samples').mkdir(exist_ok=True)
    for name,value in SAMPLES.items():
        p=DATA/'samples'/name
        if not p.exists(): p.write_bytes(base64.b64decode(value))
    (DATA/'launcher-python.ps1').write_text(LAUNCHER,encoding='utf-8')
    DB=sqlite3.connect(str(DBFILE),check_same_thread=False,timeout=10); DB.row_factory=sqlite3.Row
    DB.executescript('PRAGMA journal_mode=WAL; CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY,payload TEXT NOT NULL); CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY,app_id TEXT,run_id TEXT,status TEXT,exit_code INTEGER,started_at INTEGER,ended_at INTEGER,trigger TEXT); CREATE TABLE IF NOT EXISTS log_lines(id INTEGER PRIMARY KEY,app_id TEXT,run_id TEXT,seq INTEGER,ts INTEGER,stream INTEGER,text TEXT); CREATE INDEX IF NOT EXISTS logs_app ON log_lines(app_id,id);')
    row=DB.execute('SELECT payload FROM config WHERE id=1').fetchone()
    if row: CONFIG=json.loads(row[0])
    else:
        imported=import_old()
        if imported: CONFIG=imported
        else:
            CONFIG['apps']=[dict(name='示例 · Python 计时器',command='data/samples/tick.py',runtime='py',args='--interval {{INTERVAL}}',params=[{'key':'INTERVAL','label':'间隔秒数','def':'2','hint':''}],values={'INTERVAL':'2'},stopMode='graceful'),dict(name='示例 · 本地网页服务',command='data/samples/web.py',runtime='py',args='--port {{PORT}}',port='8765',params=[{'key':'PORT','label':'端口','def':'8765','hint':''}],values={'PORT':'8765'})]
            if WIN: CONFIG['apps'].append(dict(name='示例 · PowerShell 心跳',command='data/samples/hello.ps1',runtime='ps1',args='{{ROUNDS}}',params=[{'key':'ROUNDS','label':'循环次数','def':'0','hint':'0=一直运行'}],values={'ROUNDS':'0'}))
    CONFIG['settings']={**DEFAULTS,**CONFIG.get('settings',{})}; CONFIG['apps']=[normalize(a) for a in CONFIG.get('apps',[])]; save()
    for a in CONFIG['apps']: NEXT[a['id']]=next_run(a['schedule'],now())
def apply(text,a):
    vals={p['key']:p.get('def','') for p in a.get('params',[]) if p.get('key')}; vals.update(a.get('values',{}))
    return re.sub(r'\{\{\s*([\w.-]+)\s*\}\}',lambda m:str(vals.get(m[1],m[0])),str(text or ''))
def split_args(raw):
    out=[]; buf=''; quote=None; active=False
    for c in str(raw):
        if c in "\"'":
            if quote==c: quote=None
            elif quote is None: quote=c
            else: buf+=c
            active=True
        elif c.isspace() and quote is None:
            if active: out.append(buf); buf=''; active=False
        else: buf+=c; active=True
    if quote: raise ValueError(tr('参数引号没有闭合','Unclosed argument quote'))
    if active: out.append(buf)
    return out
def spawn_options(): return dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP|subprocess.CREATE_NO_WINDOW) if WIN else dict(start_new_session=True)
def build(a):
    cmd=apply(a['command'],a).strip(); arg=apply(a['args'],a)
    if not cmd: raise ValueError(tr('程序路径为空','Empty command'))
    typ=a['runtime']; env=os.environ.copy()
    for l in str(a['env']).splitlines():
        if l.strip() and not l.lstrip().startswith('#') and '=' in l:
            k,v=l.split('=',1); env[k.strip()]=apply(v.strip(),a)
    env.update(PYTHONUTF8='1',PYTHONIOENCODING='utf-8',PYTHONUNBUFFERED='1'); env.update({str(k):str(v) for k,v in a['values'].items()})
    if typ!='custom':
        cmd=resolve(cmd)
        if not Path(cmd).is_file(): raise ValueError(tr('找不到文件：','File not found: ')+cmd)
    cwd=resolve(apply(a['cwd'],a)) or (str(Path(cmd).parent) if typ!='custom' else str(ROOT))
    if typ=='py': argv=[CONFIG['settings']['python'],'-u',cmd]+split_args(arg)
    elif typ=='ps1': argv=[CONFIG['settings']['powershell'],'-NoProfile','-ExecutionPolicy','Bypass','-File',str(DATA/'launcher-python.ps1'),cmd]+split_args(arg)
    elif typ=='exe': argv=[cmd]+split_args(arg)
    elif WIN: argv=[os.environ.get('ComSpec','cmd.exe'),'/d','/s','/c',(('"'+cmd+'"') if typ=='cmd' else cmd)+' '+arg]
    else: argv=['/bin/sh','-c',cmd+' '+arg]
    return argv,cwd,env

def line(a,r,stream,text):
    text=re.sub(r'\x1b\[[0-9;?]*[ -/]*[@-~]','',text).rstrip(); text=next((p for p in reversed(text.split('\r')) if p.strip()),'')
    if not text: return
    with LOCK:
        r['seq']+=1; l=dict(i=r['seq'],t=datetime.now().strftime('%H:%M:%S'),s=stream,m=text); r['lines'].append(l)
        with open(LOGS/r['log'],'a',encoding='utf-8') as f: f.write(f'[{datetime.now().astimezone().isoformat()}] [{"ERR" if stream==2 else "OUT"}] {text}\n')
        DB.execute('INSERT INTO log_lines(app_id,run_id,seq,ts,stream,text) VALUES(?,?,?,?,?,?)',(a['id'],r['runId'],r['seq'],now(),stream,text))
        if not r['url']:
            match=re.search(r'https?://[^\s<>"\x27)]+',text)
            if match: r['url']=match[0].replace('0.0.0.0','127.0.0.1')
def reader(a,r,pipe,s):
    try:
        while True:
            b=pipe.readline(1024*1024)
            if not b or r.get('finished'): break
            try: text=b.decode('utf-8')
            except UnicodeDecodeError: text=b.decode('gb18030',errors='replace')
            line(a,r,s,text)
    except (OSError,ValueError): pass
    finally: pipe.close()
def record(a,r,code):
    with LOCK:
        if r.get('finished'): return
        close_job(r); r['endedAt']=now(); r['exitCode']=code; r['status']='stopped' if r['stopping'] else 'completed' if code==0 else 'failed'
        label=tr('■ 已手动停止','■ Stopped manually') if r['stopping'] else tr('✔ 正常结束','✔ Finished normally') if code==0 else tr('✖ 异常退出','✖ Failed')
        line(a,r,1 if code==0 or r['stopping'] else 2,label+f' ({code})'); r['finished']=True; RUNNING.pop(a['id'],None)
        current=next((x for x in CONFIG['apps'] if x['id']==a['id']),None); target=current or a
        rec={k:r[k] for k in ['runId','status','exitCode','startedAt','endedAt','log','trigger']}
        target['lastRun']=rec; target['runs']=[rec]+target.get('runs',[])[:29]
        DB.execute('INSERT INTO runs(app_id,run_id,status,exit_code,started_at,ended_at,trigger) VALUES(?,?,?,?,?,?,?)',(a['id'],r['runId'],r['status'],code,r['startedAt'],r['endedAt'],r['trigger']))
        if current: save()
        else: DB.commit()
        keep={x['log'] for x in target['runs'] if x.get('log')}
        for p in LOGS.glob(a['id']+'-*.log'):
            if p.name not in keep:
                try: p.unlink()
                except OSError: pass
        if current and not DONE.is_set() and not r['stopping'] and code!=0 and current['autoRestart'] and r['restarts']<current['maxRestarts']:
            attempt=r['restarts']+1; delay=min(30,2*attempt); PENDING[a['id']]={'at':now()+delay*1000,'attempt':attempt}
            line(a,r,1,tr('↻ 自动重启','↻ Auto restart')+f' {delay}s ({attempt}/{current["maxRestarts"]})')
def watch(a,r,threads):
    code=r['child'].wait()
    for t in threads: t.join(timeout=2)
    record(a,r,code)
def start(a,trigger='manual',restarts=0):
    with LOCK:
        if DONE.is_set(): raise ValueError('Service is shutting down')
        if a['id'] in RUNNING: raise ValueError(tr('程序已在运行中','Program already running'))
        argv,cwd,env=build(a); PENDING.pop(a['id'],None)
        r=dict(runId=uid('run_'),status='starting',exitCode=None,startedAt=now(),endedAt=None,log=f'{a["id"]}-{now()}-{uuid.uuid4().hex[:4]}.log',trigger=trigger,restarts=restarts,stopping=False,seq=0,lines=deque(maxlen=4000),url=None,pid=None)
        RUNNING[a['id']]=r; RECENT[a['id']]=r
        line(a,r,1,tr('▶ 启动命令: ','▶ Command: ')+subprocess.list2cmdline(argv)); line(a,r,1,tr('▶ 工作目录: ','▶ Working directory: ')+cwd)
        if a['runtime']=='ps1':
            b=Path(resolve(apply(a['command'],a))).read_bytes()
            if not b.startswith(b'\xef\xbb\xbf') and any(v>127 for v in b): line(a,r,1,'⚠ PowerShell 5.1: 非ASCII脚本建议保存为 UTF-8 with BOM')
        try: child=subprocess.Popen(argv,cwd=cwd,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,**spawn_options())
        except Exception as e: line(a,r,2,str(e)); record(a,r,-1); raise ValueError(str(e))
        r.update(child=child,pid=child.pid,status='running',job=create_job(child.pid)); line(a,r,1,f'▶ PID {child.pid}')
        threads=[threading.Thread(target=reader,args=(a,r,child.stdout,1),daemon=True),threading.Thread(target=reader,args=(a,r,child.stderr,2),daemon=True)]
        for t in threads: t.start()
        threading.Thread(target=watch,args=(a,r,threads),daemon=True).start(); DB.commit()
        return {'ok':True,'runId':r['runId']}

# Windows Job Object: closing the job kills all descendants, even after the parent exits.
# This also cleans up managed children if this manager is forcibly terminated.
def create_job(pid):
    if not WIN: return None
    try:
        import ctypes as C
        from ctypes import wintypes as W
        k=C.WinDLL('kernel32',use_last_error=True)
        class BASIC(C.Structure):
            _fields_=[('ProcessTime',C.c_longlong),('JobTime',C.c_longlong),('LimitFlags',W.DWORD),('Minimum',C.c_size_t),('Maximum',C.c_size_t),('Active',W.DWORD),('Affinity',C.c_size_t),('Priority',W.DWORD),('Scheduling',W.DWORD)]
        class IO(C.Structure):
            _fields_=[(n,C.c_ulonglong) for n in ['ReadOps','WriteOps','OtherOps','ReadBytes','WriteBytes','OtherBytes']]
        class EXTENDED(C.Structure):
            _fields_=[('Basic',BASIC),('Io',IO),('ProcessMemory',C.c_size_t),('JobMemory',C.c_size_t),('PeakProcess',C.c_size_t),('PeakJob',C.c_size_t)]
        k.CreateJobObjectW.argtypes=[C.c_void_p,W.LPCWSTR]; k.CreateJobObjectW.restype=W.HANDLE
        k.SetInformationJobObject.argtypes=[W.HANDLE,C.c_int,C.c_void_p,W.DWORD]
        k.AssignProcessToJobObject.argtypes=[W.HANDLE,W.HANDLE]
        k.OpenProcess.argtypes=[W.DWORD,W.BOOL,W.DWORD]; k.OpenProcess.restype=W.HANDLE
        k.CloseHandle.argtypes=[W.HANDLE]
        h=k.CreateJobObjectW(None,None)
        if not h: return None
        info=EXTENDED(); info.Basic.LimitFlags=0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(h,9,C.byref(info),C.sizeof(info)):
            k.CloseHandle(h); return None
        p=k.OpenProcess(0x101,False,pid)
        if not p: k.CloseHandle(h); return None
        ok=k.AssignProcessToJobObject(h,p); k.CloseHandle(p)
        if not ok: k.CloseHandle(h); return None
        return h
    except Exception: return None

def close_job(r):
    h=r.pop('job',None)
    if WIN and h:
        import ctypes as C
        from ctypes import wintypes as W
        k=C.WinDLL('kernel32',use_last_error=True); k.CloseHandle.argtypes=[W.HANDLE]; k.CloseHandle(h)

def kill_tree(r,force=True):
    if force:
        with LOCK: close_job(r)
    p=r.get('child')
    if not p: return
    try:
        if WIN: subprocess.run(['taskkill','/PID',str(r['pid']),'/T']+(['/F'] if force else []),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
        else: os.killpg(r['pid'],signal.SIGKILL if force else signal.SIGTERM)
    except (OSError,subprocess.SubprocessError):
        if p.poll() is None:
            try: p.kill()
            except OSError: pass

def stop(a,force=False):
    with LOCK:
        cancelled=PENDING.pop(a['id'],None); r=RUNNING.get(a['id'])
        if not r:
            if cancelled: return {'ok':True}
            raise ValueError(tr('程序未在运行','Program not running'))
        r['stopping']=True; r['status']='stopping'; line(a,r,1,tr('■ 正在停止…','■ Stopping…'))
        graceful=not force and a['stopMode']=='graceful'; grace=max(.5,float(CONFIG['settings']['stopGraceMs'])/1000)
    def work():
        if graceful:
            kill_tree(r,False)
            try: r['child'].wait(timeout=grace)
            except subprocess.TimeoutExpired: pass
        kill_tree(r,True)
    threading.Thread(target=work,daemon=True).start(); return {'ok':True}
def restart(a):
    with LOCK: PENDING.pop(a['id'],None); r=RUNNING.get(a['id'])
    if not r: return start(a)
    stop(a)
    def work():
        until=time.monotonic()+30
        while time.monotonic()<until and not DONE.wait(.15):
            with LOCK:
                if a['id'] not in RUNNING:
                    if any(x['id']==a['id'] for x in CONFIG['apps']):
                        try: start(find(a['id']))
                        except ValueError: pass
                    return
    threading.Thread(target=work,daemon=True).start(); return {'ok':True}
def next_run(s,from_ms):
    if not s.get('enabled') or s['mode']=='none': return None
    if s['mode']=='interval': return from_ms+max(5000,float(s['intervalValue'])*{'seconds':1000,'minutes':60000,'hours':3600000}[s['intervalUnit']])
    if s['mode']=='once':
        try: ts=datetime.fromisoformat(s['at'].replace('Z','+00:00')).timestamp()*1000
        except (ValueError,TypeError): return None
        return ts if ts>from_ms else None
    times=[]
    for v in re.split(r'[,;，、\s]+',str(s['times'])):
        m=re.fullmatch(r'(\d{1,2})[:：](\d{2})',v)
        if m and int(m[1])<24 and int(m[2])<60: times.append((int(m[1]),int(m[2])))
    base=datetime.fromtimestamp(from_ms/1000); days={int(v) for v in str(s['weekdays']).split(',') if v.isdigit()}
    for offset in range(9):
        d=base+timedelta(days=offset)
        if s['mode']=='weekly' and (d.weekday()+1)%7 not in days: continue
        for h,m in sorted(set(times)):
            cand=d.replace(hour=h,minute=m,second=0,microsecond=0).timestamp()*1000
            if cand>from_ms+500: return cand
    return None
def scheduler():
    flush=0
    while not DONE.wait(.5):
        with LOCK:
            ts=now()
            for a in list(CONFIG['apps']):
                pending=PENDING.get(a['id'])
                if pending and pending['at']<=ts:
                    PENDING.pop(a['id'],None)
                    try: start(a,'restart',pending['attempt'])
                    except ValueError: pass
                nxt=NEXT.get(a['id'])
                if nxt and nxt<=ts:
                    busy=a['id'] in RUNNING or a['id'] in PENDING
                    if a['schedule']['mode']=='once': a['schedule']['enabled']=False; NEXT[a['id']]=None; save()
                    else: NEXT[a['id']]=next_run(a['schedule'],ts)
                    if not busy:
                        try: start(a,'schedule')
                        except ValueError: pass
            flush+=1
            if flush%4==0: DB.commit()
            if flush%120==0: DB.execute('DELETE FROM log_lines WHERE id <= (SELECT MAX(id)-200000 FROM log_lines)'); DB.commit()
def state():
    with LOCK:
        apps=[]
        for a in CONFIG['apps']:
            r=RUNNING.get(a['id']); last=a.get('lastRun') or {}; pending=PENDING.get(a['id']); recent=RECENT.get(a['id'])
            status=r['status'] if r else 'restarting' if pending else last.get('status','idle'); status={'exited':'completed','crashed':'failed'}.get(status,status)
            resolved=resolve(apply(a['command'],a)) if a['runtime']!='custom' else a['command']
            apps.append({**a,'status':status,'commandResolved':resolved,'pathMissing':a['runtime']!='custom' and not Path(resolved).exists(),'pid':r['pid'] if r else None,'startedAt':(r or last).get('startedAt'),'endedAt':None if r else last.get('endedAt'),'exitCode':None if r else last.get('exitCode'),'trigger':(r or last).get('trigger'),'restarts':r['restarts'] if r else 0,'restartAt':pending['at'] if pending else None,'nextRunAt':NEXT.get(a['id']),'scheduleText':str(a['schedule']['mode']),'url':(recent or {}).get('url') or ('http://127.0.0.1:'+apply(a['port'],a) if a['port'] else None),'metrics':PROC_METRICS.get(r['pid']) if r else None,'lineCount':recent['seq'] if recent else 0,'runs':a['runs'][:15]})
        active=[a for a in apps if a['status'] in ['running','starting','restarting','stopping']]
        stats=dict(total=len(apps),running=len(active),failed=sum(a['status']=='failed' for a in apps),completed=sum(a['status']=='completed' for a in apps),stopped=sum(a['status'] in ['idle','stopped'] for a in apps)); disk=shutil.disk_usage(ROOT)
        storage=dict(backend='sqlite',dbFile=str(DBFILE),sqliteVersion=sqlite3.sqlite_version,bytes=DBFILE.stat().st_size,logRows=DB.execute('SELECT COUNT(*) FROM log_lines').fetchone()[0],pendingLogs=0,reason='')
        return dict(apps=apps,stats=stats,settings=CONFIG['settings'],serverTime=now(),system={**METRICS,'disk':dict(total=disk.total,free=disk.free),'cores':os.cpu_count() or 1,'uptimeSec':time.monotonic()-BOOT,'managedCpu':sum((a['metrics'] or {}).get('cpu',0) for a in active),'managedMem':sum((a['metrics'] or {}).get('mem',0) for a in active),'managedCount':len(active),'storage':storage,'nodeVersion':'Python '+sys.version.split()[0]})

# Windows native memory/CPU sampling. No third-party package is required.
def windows_metrics():
    import ctypes as C
    from ctypes import wintypes as W
    k=C.WinDLL('kernel32',use_last_error=True); ps=C.WinDLL('psapi',use_last_error=True)
    k.OpenProcess.argtypes=[W.DWORD,W.BOOL,W.DWORD]; k.OpenProcess.restype=W.HANDLE; k.CloseHandle.argtypes=[W.HANDLE]
    k.GetProcessTimes.argtypes=[W.HANDLE]+[C.POINTER(W.FILETIME)]*4; k.GetSystemTimes.argtypes=[C.POINTER(W.FILETIME)]*3
    class MEMORY(C.Structure):
        _fields_=[('length',W.DWORD),('load',W.DWORD)]+[(n,C.c_ulonglong) for n in ['total','avail','pageTotal','pageAvail','virtualTotal','virtualAvail','extended']]
    class PMC(C.Structure):
        _fields_=[('cb',W.DWORD),('faults',W.DWORD)]+[(n,C.c_size_t) for n in ['peak','working','quotaPeakPaged','quotaPaged','quotaPeakNonpaged','quotaNonpaged','pagefile','peakPagefile']]
    ps.GetProcessMemoryInfo.argtypes=[W.HANDLE,C.POINTER(PMC),W.DWORD]
    def val(ft): return (ft.dwHighDateTime<<32)+ft.dwLowDateTime
    previous=None; proc_previous={}
    while not DONE.is_set():
        try:
            idle,ker,usr=W.FILETIME(),W.FILETIME(),W.FILETIME(); k.GetSystemTimes(C.byref(idle),C.byref(ker),C.byref(usr)); sample=(val(idle),val(ker)+val(usr)); cpu=None
            if previous and sample[1]>previous[1]: cpu=max(0,min(100,100*(1-(sample[0]-previous[0])/(sample[1]-previous[1]))))
            previous=sample; m=MEMORY(); m.length=C.sizeof(m); k.GlobalMemoryStatusEx(C.byref(m))
            with LOCK: ids=[os.getpid()]+[r['pid'] for r in RUNNING.values()] if CONFIG['settings'].get('metricsEnabled') else [os.getpid()]
            results={}; stamp=time.monotonic()
            for pid in ids:
                h=k.OpenProcess(0x410,False,pid)
                if not h: continue
                try:
                    pm=PMC(); pm.cb=C.sizeof(pm); ps.GetProcessMemoryInfo(h,C.byref(pm),pm.cb)
                    c,e,kt,ut=W.FILETIME(),W.FILETIME(),W.FILETIME(),W.FILETIME(); k.GetProcessTimes(h,C.byref(c),C.byref(e),C.byref(kt),C.byref(ut))
                    sec=(val(kt)+val(ut))/1e7; prev=proc_previous.get(pid); pct=0
                    if prev and stamp>prev[1]: pct=max(0,(sec-prev[0])/(stamp-prev[1])*100/(os.cpu_count() or 1))
                    proc_previous[pid]=(sec,stamp); results[pid]=dict(mem=pm.working,cpu=round(pct,1),cpuSec=round(sec,1))
                finally: k.CloseHandle(h)
            proc_previous={p:v for p,v in proc_previous.items() if p in ids}
            with LOCK:
                METRICS.update(cpuPercent=cpu,memUsed=m.total-m.avail,memTotal=m.total,dockMem=results.get(os.getpid(),{}).get('mem',0)); PROC_METRICS.clear(); PROC_METRICS.update(results)
        except Exception: pass
        DONE.wait(2)
def metrics():
    if WIN:
        try: windows_metrics()
        except Exception: pass
        return
    # Other OS: optional installed psutil; unavailable values remain unknown.
    try: import psutil
    except ImportError: return
    cache={}
    while not DONE.is_set():
        try:
            m=psutil.virtual_memory(); results={}
            with LOCK: ids=[os.getpid()]+[r['pid'] for r in RUNNING.values()] if CONFIG['settings'].get('metricsEnabled') else [os.getpid()]
            for pid in ids:
                try:
                    p=cache.setdefault(pid,psutil.Process(pid)); t=p.cpu_times(); results[pid]=dict(mem=p.memory_info().rss,cpu=p.cpu_percent()/(os.cpu_count() or 1),cpuSec=t.user+t.system)
                except psutil.Error: pass
            cache={p:v for p,v in cache.items() if p in ids}
            with LOCK:
                METRICS.update(cpuPercent=psutil.cpu_percent(),memUsed=m.total-m.available,memTotal=m.total,dockMem=results.get(os.getpid(),{}).get('mem',0)); PROC_METRICS.clear(); PROC_METRICS.update(results)
        except Exception: pass
        DONE.wait(2)

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*args): pass
    def send(self,data,code=200,mime='application/json; charset=utf-8',cookie=False):
        b=dumps(data).encode('utf-8') if isinstance(data,(dict,list)) else data if isinstance(data,bytes) else str(data).encode('utf-8')
        self.send_response(code); self.send_header('Content-Type',mime); self.send_header('Content-Length',str(len(b))); self.send_header('Cache-Control','no-store'); self.send_header('X-Frame-Options','DENY'); self.send_header('X-Content-Type-Options','nosniff')
        if cookie: self.send_header('Set-Cookie',f'dock_token={TOKEN}; Path=/; HttpOnly; SameSite=Strict')
        self.end_headers(); self.wfile.write(b)
    def body(self):
        size=int(self.headers.get('Content-Length',0))
        if size<0 or size>4*1024*1024: raise ValueError('Request body too large')
        data=json.loads(self.rfile.read(size) or b'{}')
        if not isinstance(data,dict): raise ValueError('JSON object required')
        return data
    def allowed(self,path):
        port=SERVER.server_port
        if self.headers.get('Host','') not in [f'127.0.0.1:{port}',f'localhost:{port}']: return False
        origin=self.headers.get('Origin')
        if origin and origin not in [f'http://127.0.0.1:{port}',f'http://localhost:{port}']: return False
        if not path.startswith('/api/'): return True
        cookies=dict(item.strip().split('=',1) for item in self.headers.get('Cookie','').split(';') if '=' in item)
        return self.headers.get('X-Dock-Token')==TOKEN or cookies.get('dock_token')==TOKEN
    def do_GET(self): self.handle_request()
    def do_POST(self): self.handle_request()
    def do_DELETE(self): self.handle_request()
    def handle_request(self):
        parsed=urlsplit(self.path); path=parsed.path; q=parse_qs(parsed.query); get=lambda k,default='':q.get(k,[default])[0]
        try:
            if not self.allowed(path): return self.send({'ok':False,'message':'Forbidden'},403)
            if path=='/api/state': return self.send(state())
            if path=='/api/events':
                self.send_response(200)
                for k,v in [('Content-Type','text/event-stream; charset=utf-8'),('Cache-Control','no-cache'),('Connection','close')]: self.send_header(k,v)
                self.end_headers()
                while not DONE.is_set():
                    self.wfile.write(('data: '+dumps(state())+'\n\n').encode('utf-8')); self.wfile.flush()
                    if DONE.wait(1.5): break
                self.close_connection=True; return
            if path=='/api/settings' and self.command=='POST':
                b=self.body()
                with LOCK:
                    for k in DEFAULTS:
                        if k in b: CONFIG['settings'][k]=b[k]
                    CONFIG['settings']['stopGraceMs']=max(500,min(60000,int(CONFIG['settings']['stopGraceMs']))); save()
                return self.send({'ok':True,'settings':CONFIG['settings']})
            if path=='/api/apps' and self.command=='POST':
                b=self.body()
                with LOCK:
                    existing=next((a for a in CONFIG['apps'] if a['id']==b.get('id')),None)
                    a=normalize({**(existing or {}),**b,'values':{**(existing or {}).get('values',{}),**b.get('values',{})},'lastRun':existing['lastRun'] if existing else None,'runs':existing['runs'] if existing else [],'createdAt':existing['createdAt'] if existing else now()})
                    if existing: CONFIG['apps'][CONFIG['apps'].index(existing)]=a
                    else: CONFIG['apps'].append(a)
                    NEXT[a['id']]=next_run(a['schedule'],now()); save()
                return self.send({'ok':True,'app':a,'state':state()})
            match=re.fullmatch(r'/api/apps/([\w-]+)(?:/(\w+))?',path)
            if match:
                with LOCK: a=find(match[1])
                action=match[2] or ''
                if not action and self.command=='DELETE':
                    with LOCK:
                        PENDING.pop(a['id'],None)
                        if a['id'] in RUNNING: stop(a,True)
                        CONFIG['apps']=[x for x in CONFIG['apps'] if x['id']!=a['id']]; NEXT.pop(a['id'],None); save()
                    return self.send({'ok':True})
                if action in ['start','stop','restart'] and self.command=='POST':
                    result={'start':start,'stop':stop,'restart':restart}[action](a); return self.send({**result,'state':state()})
                if action in ['values','schedule'] and self.command=='POST':
                    b=self.body()
                    with LOCK:
                        if action=='values':
                            if not isinstance(b.get('values',{}),dict): raise ValueError('Invalid values')
                            a['values']=b.get('values',{})
                        else: a['schedule']=schedule(b.get('schedule',b)); NEXT[a['id']]=next_run(a['schedule'],now())
                        save()
                    return self.send({'ok':True,action:a[action],'nextRunAt':NEXT.get(a['id']),'scheduleText':a['schedule']['mode'],'state':state()})
                if action=='tail':
                    with LOCK:
                        r=RECENT.get(a['id'])
                        if self.command=='DELETE':
                            if r: r['lines'].clear()
                            return self.send({'ok':True,'seq':r['seq'] if r else 0})
                        since=int(get('since','0'))
                        return self.send(dict(runId=r['runId'] if r else None,seq=r['seq'] if r else 0,lines=[l for l in r['lines'] if l['i']>since][-2000:] if r else [],running=a['id'] in RUNNING,status=r['status'] if r else 'idle',total=len(r['lines']) if r else 0))
            if path=='/api/browse':
                d=Path(resolve(get('dir',str(Path.home()))) or str(Path.home()))
                if d.is_file(): d=d.parent
                if not d.is_dir(): d=Path.home()
                dirs=[]; files=[]; error=''
                try:
                    for p in d.iterdir():
                        try:
                            if p.is_dir() and not p.name.startswith(('.','$')): dirs.append(dict(name=p.name,path=str(p)))
                            elif p.is_file() and p.suffix.lower() in ['.py','.ps1','.cmd','.bat','.exe','.js','.vbs','.sh']: files.append(dict(name=p.name,path=str(p),ext=p.suffix.lower(),size=p.stat().st_size))
                        except OSError: continue
                except OSError as e: error=str(e)
                shortcuts=[dict(name=tr('程序目录','App folder'),path=str(ROOT)),dict(name=tr('示例','Samples'),path=str(DATA/'samples'))]
                for title,n in [('桌面','Desktop'),('下载','Downloads'),('文档','Documents')]:
                    p=Path.home()/n
                    if p.is_dir(): shortcuts.append(dict(name=tr(title,n),path=str(p)))
                if WIN:
                    for letter in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
                        p=letter+':\\'
                        if os.path.isdir(p): shortcuts.append(dict(name=p,path=p))
                return self.send(dict(dir=str(d),parent=str(d.parent),dirs=sorted(dirs,key=lambda x:x['name'].lower())[:300],files=sorted(files,key=lambda x:x['name'].lower())[:300],shortcuts=shortcuts,error=error))
            if path=='/api/log':
                file=Path(get('file')).name
                if not file.endswith('.log'): raise ValueError('Invalid log file')
                p=LOGS/file
                if not p.exists(): return self.send({'ok':False,'message':'Log not found'},404)
                with p.open(encoding='utf-8') as f: lines=list(deque((l.rstrip() for l in f if l.strip()),maxlen=4000))
                return self.send(dict(ok=True,file=file,lines=lines))
            if path=='/api/db/logs':
                limit=max(1,min(10000,int(get('limit','200')))); aid=get('appId')
                with LOCK: rows=DB.execute('SELECT * FROM log_lines '+('WHERE app_id=? ' if aid else '')+'ORDER BY id DESC LIMIT ?',((aid,limit) if aid else (limit,))).fetchall()
                return self.send(dict(ok=True,rows=[dict(r) for r in rows]))
            if path=='/api/shutdown' and self.command=='POST':
                self.send({'ok':True}); threading.Thread(target=shutdown,daemon=True).start(); return
            if path.startswith('/api/'): return self.send({'ok':False,'message':'API endpoint not found'},404)
            key='index.html' if path=='/' else path.lstrip('/')
            if key not in ASSETS: return self.send('Not found',404,'text/plain')
            mime={'.html':'text/html','.css':'text/css','.js':'application/javascript','.svg':'image/svg+xml'}.get(Path(key).suffix,'application/octet-stream')
            return self.send(base64.b64decode(ASSETS[key]),mime=mime+'; charset=utf-8',cookie=key=='index.html')
        except (ConnectionError,BrokenPipeError): pass
        except (ValueError,KeyError,TypeError) as e:
            try: self.send({'ok':False,'message':str(e)},400)
            except OSError: pass
        except Exception as e:
            traceback.print_exc()
            try: self.send({'ok':False,'message':str(e)},500)
            except OSError: pass
class LocalServer(ThreadingHTTPServer): daemon_threads=True

def shutdown():
    if DONE.is_set(): return
    DONE.set()
    with LOCK:
        PENDING.clear(); runs=list(RUNNING.items())
        for aid,r in runs: r['stopping']=True
    for aid,r in runs: kill_tree(r,True)
    for aid,r in runs:
        try: r['child'].wait(timeout=5)
        except Exception: pass
    time.sleep(.4)
    with LOCK:
        for aid,r in runs:
            if not r.get('finished'):
                try: record(find(aid),r,r['child'].poll() if r['child'].poll() is not None else -1)
                except ValueError: pass
        save(); DB.commit()
    if TRAY and TRAY.poll() is None:
        try: TRAY.terminate()
        except OSError: pass
    if SERVER: SERVER.shutdown()
def open_browser(port): webbrowser.open(f'http://127.0.0.1:{port}/')
def main():
    global SERVER,TRAY
    parser=argparse.ArgumentParser(description='CLI Dock single-file Python edition'); parser.add_argument('--port',type=int,default=int(os.environ.get('CLIDOCK_PORT','7811'))); parser.add_argument('--no-browser',action='store_true'); parser.add_argument('--no-tray',action='store_true'); parser.add_argument('--stop',action='store_true'); args=parser.parse_args()
    # Local control uses a per-instance token saved under the user's data directory.
    def probe(method='GET',path='/api/state'):
        with socket.create_connection(('127.0.0.1',args.port),timeout=2) as s:
            token=''; info=DATA/'python-instance.json'
            if info.exists():
                try: token=json.loads(info.read_text(encoding='utf-8')).get('token','')
                except (ValueError,OSError): pass
            req=f'{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{args.port}\r\nX-Dock-Token: {token}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'; s.sendall(req.encode()); b=b''
            while True:
                chunk=s.recv(65536)
                if not chunk: break
                b+=chunk
            return b
    # If a previous invocation chose an alternate port, reuse that instance.
    info=DATA/'python-instance.json'
    if info.exists():
        try: args.port=int(json.loads(info.read_text(encoding='utf-8'))['port'])
        except (ValueError,OSError,KeyError): pass
    try:
        b=probe()
        if b'Python ' in b and b'"apps"' in b:
            if args.stop:
                probe('POST','/api/shutdown'); return
            running_js=probe('GET','/app.js').split(b'\r\n\r\n',1)[-1]
            current_js=base64.b64decode(ASSETS['app.js'])
            if running_js == current_js:
                if not args.no_browser: open_browser(args.port)
                return
            message=('检测到旧版本 CLI Dock 仍在运行。直接双击新脚本会继续打开旧版网页，修复不会生效。\n\n'
                     '是否退出旧版本并启动这个新版？\n'
                     '注意：这会停止旧版本当前托管的任务；配置和历史日志不会删除。\n\n'
                     '选择“否”则保持旧版本与任务不变。')
            confirmed=False
            if WIN and not args.no_browser:
                import ctypes
                confirmed=ctypes.windll.user32.MessageBoxW(None,message,'CLI Dock · 更新确认',0x134)==6
            elif sys.stdin and sys.stdin.isatty():
                print(message)
                confirmed=input('Restart with this version? [y/N]: ').strip().lower() in ('y','yes')
            else: print(message)
            if not confirmed:
                if not args.no_browser: open_browser(args.port)
                return
            old_port=args.port
            probe('POST','/api/shutdown')
            deadline=time.monotonic()+35
            while time.monotonic()<deadline:
                try:
                    with socket.create_connection(('127.0.0.1',old_port),timeout=.5): pass
                except OSError:
                    time.sleep(.4); break
                time.sleep(.2)
            else:
                raise RuntimeError('旧版本尚未退出，请先从旧版网页/托盘退出后重试。')
    except (OSError,TimeoutError): pass
    if args.stop: print('No matching Python Dock instance.'); return
    try: SERVER=LocalServer(('127.0.0.1',args.port),Handler)
    except OSError: SERVER=LocalServer(('127.0.0.1',0),Handler)
    try: init()
    except Exception: SERVER.server_close(); raise
    port=SERVER.server_port; (DATA/'python-instance.json').write_text(dumps(dict(port=port,pid=os.getpid(),token=TOKEN)),encoding='utf-8')
    if port!=args.port: print(f'Port {args.port} occupied; using {port}.')
    threading.Thread(target=scheduler,daemon=True).start(); threading.Thread(target=metrics,daemon=True).start()
    if WIN and not args.no_tray:
        try:
            p=DATA/'tray-python.ps1'; p.write_text(TRAY_SOURCE,encoding='utf-8-sig'); env=os.environ.copy(); env['CLIDOCK_TOKEN']=TOKEN
            TRAY=subprocess.Popen([PS,'-NoProfile','-ExecutionPolicy','Bypass','-File',str(p),'-Port',str(port)],env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=open(DATA/'tray-python-error.log','a'),creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as e: print('Tray unavailable:',e)
    print(f'CLI Dock Python: http://127.0.0.1:{port}/\nData: {DBFILE}')
    if WIN and not args.no_browser:
        try:
            import ctypes as C
            ids=(C.c_ulong*8)()
            if C.windll.kernel32.GetConsoleProcessList(ids,8)<=1:
                C.windll.kernel32.GetConsoleWindow.restype=C.c_void_p
                C.windll.user32.ShowWindow.argtypes=[C.c_void_p,C.c_int]
                C.windll.user32.ShowWindow(C.windll.kernel32.GetConsoleWindow(),0)
        except Exception: pass
    if not args.no_browser: threading.Timer(.6,open_browser,args=(port,)).start()
    for a in CONFIG['apps']:
        if a['autoStart']:
            try: start(a,'autostart')
            except ValueError as e: print(e)
    def interrupt(*_): threading.Thread(target=shutdown,daemon=True).start()
    signal.signal(signal.SIGINT,interrupt); signal.signal(signal.SIGTERM,interrupt)
    try: SERVER.serve_forever(poll_interval=.3)
    finally:
        SERVER.server_close()
        with LOCK: DB.commit(); DB.close()
        try:
            if json.loads(info.read_text(encoding='utf-8')).get('pid')==os.getpid(): info.unlink()
        except (OSError,ValueError): pass

_BUNDLE = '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'
_BUNDLE = json.loads(zlib.decompress(base64.b64decode(_BUNDLE)))
ASSETS = _BUNDLE["assets"]
SAMPLES = _BUNDLE["samples"]
LAUNCHER = _BUNDLE["launcher"]
TRAY_SOURCE = _BUNDLE["tray"]
del _BUNDLE

if __name__ == "__main__":
    try:
        main()
    except Exception:
        error = traceback.format_exc()
        print(error)
        if WIN:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, error, "CLI Dock 启动失败", 16)
        else:
            sys.exit(1)
