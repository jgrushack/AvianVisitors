import json,mimetypes,re,threading,io,hashlib,urllib.request,fcntl,subprocess,tempfile,os,math
from contextlib import contextmanager, ExitStack
from urllib.parse import urlsplit,parse_qs
from pathlib import Path
import history,views,schedule
from datetime import datetime, timezone, timedelta
LOCK=threading.RLock()
AUDIO_LOCK=threading.Lock()
AUDIO_CACHE_LIMIT=256 * 1024 * 1024
EVENT_LOG_LIMIT=1024 * 1024
EVENT_LOG_BACKUPS=3
EVENT_ID_LIMIT=128
EVENT_RETENTION=128

def prune_audio(cache,limit=AUDIO_CACHE_LIMIT):
 # mtime is refreshed on use, giving least-recently-used eviction.
 files=[(p.stat().st_mtime,p.stat().st_size,p) for p in cache.iterdir()
        if p.is_file() and p.suffix in ('.flac','.wav')]
 total=sum(size for _,size,_ in files)
 for _,size,p in sorted(files):
  if total<=limit:break
  p.unlink();total-=size
 return total

def recording_bytes(data,r,atomic):
 # Serialize download/conversion/eviction; never delete another request's input.
 cache=data/'audio';cache.mkdir(exist_ok=True)
 with AUDIO_LOCK:
  prune_audio(cache)
  try:
   clip=cache/(str(r['id'])+'.wav')
   if not clip.exists():
    url=r['audio'];file=cache/(hashlib.sha256(url.encode()).hexdigest()+'.flac')
    if not file.exists():
     with urllib.request.urlopen(url,timeout=30) as response:body=response.read(15_000_001)
     if len(body)>15_000_000:raise ValueError('Recording too large')
     atomic(file,body)
    file.touch()
    start=max(0,float(r['start'] or 0));duration=max(.1,float(r['end'] or start+3)-start)
    if duration>120:raise ValueError('Unexpected recording duration')
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
     out=Path(tmp)/'clip.wav'
     subprocess.run(['ffmpeg','-v','error','-nostdin','-ss',str(start),'-i',str(file),'-t',str(duration),'-ac','1','-ar','32000',str(out)],check=True,timeout=30)
     atomic(clip,out.read_bytes())
   clip.touch()
   return clip.read_bytes()
  finally:prune_audio(cache)


def state(data):
 try:return json.loads((data/'selection.json').read_text())
 except FileNotFoundError:return {'mode':'collage','page':0,'events':[]}

@contextmanager
def transaction(data):
 """Serialize selection, manifest and device snapshots across threads/processes."""
 data.mkdir(parents=True,exist_ok=True)
 with LOCK, open(data/'selection.lock','a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  try:yield
  finally:fcntl.flock(lock,fcntl.LOCK_UN)

def validate_command(command):
 if not isinstance(command,dict):raise ValueError('Expected an object')
 if command.get('action','') not in ('','mode','next','previous'):raise ValueError('Unknown action')
 for key in ('event','event_id'):
  if key in command and (not isinstance(command[key],str) or not 1<=len(command[key])<=EVENT_ID_LIMIT):raise ValueError('Invalid event ID')
 if 'event' in command and 'event_id' in command and command['event']!=command['event_id']:raise ValueError('Conflicting event IDs')
 if 'page' in command and (not isinstance(command['page'],int) or isinstance(command['page'],bool)):raise ValueError('Invalid page')
 if 'navigation' in command:
  nav=command['navigation']
  if not isinstance(nav,dict) or set(nav)-{'home','delta'}:raise ValueError('Invalid navigation')
  if not isinstance(nav.get('home',False),bool):raise ValueError('Invalid home')
  delta=nav.get('delta',0)
  if not isinstance(delta,int) or isinstance(delta,bool) or abs(delta)>1000000:raise ValueError('Invalid navigation delta')
  if any(key in command for key in ('mode','page','action')):raise ValueError('Mixed navigation commands')
  if not (command.get('event_id') or command.get('event')):raise ValueError('Navigation requires an event ID')

def _select(data,atomic,command):
 """Caller holds transaction; returned selection and manifest are one snapshot."""
 catalog=json.loads((data/'catalog.json').read_text());s=state(data)
 if not catalog:raise ValueError('No screens are ready')
 catalog=sorted(catalog,key=lambda m:(views.MODES.index(m['mode']),m['page']))
 event=command.get('event_id',command.get('event'))
 duplicate=bool(event and event in s.get('events',[]))
 if duplicate:command={}
 if 'navigation' in command:
  nav=command['navigation']
  index=next((i for i,m in enumerate(catalog) if (m['mode'],m['page'])==(s['mode'],s['page'])),0)
  if nav.get('home'):index=next((i for i,m in enumerate(catalog) if m['mode']=='collage'),0)
  m=catalog[(index+nav.get('delta',0))%len(catalog)]
  mode,page=m['mode'],m['page']
 else:
  mode=command.get('mode',s['mode']);page=int(command.get('page',s['page']))
  if command.get('action')=='mode':mode=views.MODES[(views.MODES.index(s['mode'])+1)%len(views.MODES)];page=0
  available=[v for v in catalog if v['mode']==mode]
  if not available:raise ValueError('Mode is not ready')
  if command.get('action')=='next':page+=1
  if command.get('action')=='previous':page-=1
  page%=len(available)
  m=available[page]
 s.update(mode=mode,page=page,events=(s.get('events',[])+([event] if event and not duplicate else []))[-EVENT_RETENTION:])
 atomic(data/'selection.json',json.dumps(s).encode());atomic(data/'manifest.json',json.dumps(m).encode())
 return s,m,not duplicate

def select(data,atomic,command):
 validate_command(command)
 with transaction(data):return _select(data,atomic,command)[0]

def telemetry(command):
 """Small, bounded values only; reject malformed telemetry before applying input."""
 result={}
 for key in ('firmware','build_id','wake_reason','outcome','requested_version','downloaded_version','displayed_version'):
  if key in command:
   if not isinstance(command[key],str) or len(command[key])>128:raise ValueError('Invalid '+key)
   result[key]=command[key]
 for key in ('cycle_id','operation_id'):
  if key in command:
   value=command[key]
   if isinstance(value,bool) or not isinstance(value,(str,int)) or len(str(value))>128:raise ValueError('Invalid '+key)
   result[key]=value
 if 'battery_voltage' in command:
  value=command['battery_voltage']
  if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not 0<=value<=6:raise ValueError('Invalid battery voltage')
  result['battery_voltage']=value
 if 'timings' in command:
  timings=command['timings']
  if not isinstance(timings,dict) or len(timings)>32:raise ValueError('Invalid timings')
  if any(not re.fullmatch(r'[a-zA-Z0-9_]{1,48}',key) or isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not 0<=value<=86400000 for key,value in timings.items()):raise ValueError('Invalid timing value')
  result['timings']=timings
 for key in ('refresh_complete','maintenance'):
  if key in command and not isinstance(command[key],bool):raise ValueError('Invalid '+key)
 return result

def append_event(data,event):
 """Append under transaction lock; retain at most four bounded JSONL segments."""
 line=(json.dumps(event,separators=(',',':'))+'\n').encode()
 path=data/'device-events.jsonl'
 if path.exists() and path.stat().st_size+len(line)>EVENT_LOG_LIMIT:
  (data/f'device-events.{EVENT_LOG_BACKUPS}.jsonl').unlink(missing_ok=True)
  for i in range(EVENT_LOG_BACKUPS-1,0,-1):
   old=data/f'device-events.{i}.jsonl'
   if old.exists():os.replace(old,data/f'device-events.{i+1}.jsonl')
  os.replace(path,data/'device-events.1.jsonl')
 with path.open('ab') as f:
  f.write(line);f.flush();os.fsync(f.fileno())

def device_response(data,atomic,command):
 validate_command(command);fields=telemetry(command)
 with transaction(data):
  s,manifest,applied=_select(data,atomic,command)
  now=datetime.now(timezone.utc);timing=schedule.plan(now)
  version=manifest.get('night_version',manifest['version']) if timing['night_footer'] else manifest['version']
  old=json.loads((data/'device.json').read_text()) if (data/'device.json').exists() else {}
  modern=command.get('schedule_protocol')==1 or command.get('firmware')=='optimized-1'
  completed=bool(command.get('refresh_complete') is True and
   (not modern or command.get('outcome')=='refresh_complete') and
   re.fullmatch(r'[a-f0-9]{64}',command.get('displayed_version','')))
  device={**old,**fields,'last_seen':now.isoformat()}
  # Modern firmware sends its persisted displayed version on every check-in.
  # A failure or in-progress report must not replace the confirmed display state.
  if modern and not completed and 'displayed_version' in fields:
   device['reported_displayed_version']=fields['displayed_version']
   if 'displayed_version' in old:device['displayed_version']=old['displayed_version']
   else:device.pop('displayed_version',None)
  if completed:
   if command['displayed_version']!=old.get('displayed_version') or command.get('operation_id')!=old.get('last_successful_operation_id') or command.get('cycle_id')!=old.get('last_successful_cycle_id') or 'displayed_at' not in old:
    device['displayed_at']=device['last_seen']
   device['last_successful_operation_id']=command.get('operation_id')
   device['last_successful_cycle_id']=command.get('cycle_id')
  next_wake=timing['next_wake'] if modern or command.get('firmware')=='scheduled-1' else None
  remaining=command.get('sleep_remaining_seconds')
  if isinstance(remaining,int) and not isinstance(remaining,bool) and 1<=remaining<=32400:
   next_wake=(now+timedelta(seconds=remaining)).isoformat()
  if command.get('maintenance'):next_wake=None
  device.update(next_wake=next_wake,quiet_hours=timing['quiet_hours'],prepared_version=version)
  atomic(data/'device.json',json.dumps(device).encode())
  event_id=command.get('event_id',command.get('event'))
  append_event(data,{'received_at':device['last_seen'],**fields,'event_id':event_id,
   'navigation':command.get('navigation'),'navigation_applied':bool(command.get('navigation') and applied),
   'selection':{'mode':s['mode'],'page':s['page']},'prepared_version':version,
   'refresh_complete':completed,'next_wake':next_wake,'quiet_hours':timing['quiet_hours']})
  image='/frames/'+version+'.png'
  return {**{key:value for key,value in s.items() if key!='events'},**timing,'version':version,'image':image,'image_url':image,
   'event_id':event_id,'navigation_applied':bool(command.get('navigation') and applied)}

def routes(h,root,data,atomic):
 u=urlsplit(h.path);p={k:v[-1] for k,v in parse_qs(u.query).items()};path=u.path
 def send(body,kind='application/json',status=200,cache=False,max_age=0):
  if not isinstance(body,bytes):body=(json.dumps(body) if kind=='application/json' else body).encode()
  cache=cache or kind not in ('application/json','text/html')
  etag='"'+hashlib.sha256(body).hexdigest()+'"' if cache and status==200 else None
  if etag and h.headers.get('If-None-Match')==etag:
   h.send_response(304);h.send_header('ETag',etag);h.send_header('Cache-Control','private, no-cache');h.end_headers();return True
  h.send_response(status);h.send_header('Content-Type',kind);h.send_header('Content-Length',str(len(body)));h.send_header('Cache-Control',('private, max-age='+str(max_age) if max_age else 'private, no-cache') if etag else 'no-store')
  if etag:h.send_header('ETag',etag)
  h.end_headers()
  if h.command != "HEAD":h.wfile.write(body)
  return True
 if h.command=='POST':
  if path not in ['/control','/device','/diagnostics']:return False
  origin=h.headers.get('Origin')
  if origin and urlsplit(origin).netloc!=h.headers.get('Host'):return send({'error':'Origin mismatch'},status=403)
  try:
   n=int(h.headers.get('Content-Length',0))
   if not 0<n<=4096:return send({'error':'Invalid body'},status=400)
   command=json.loads(h.rfile.read(n))
   if not isinstance(command,dict):raise ValueError('Expected an object')
   if path=='/diagnostics':
    with transaction(data):
     diagnostic={'received_at':datetime.now(timezone.utc).isoformat(),'device':command}
     atomic(data/'diagnostics.json',json.dumps(diagnostic).encode())
     append_event(data,{'kind':'diagnostics',**diagnostic})
    return send({'ok':True})
   if path=='/device':
    return send(device_response(data,atomic,command))
   return send(select(data,atomic,command))
  except (ValueError,TypeError,KeyError,FileNotFoundError) as e:return send({'error':str(e)},status=400)
 if path=='/':
  return send('''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Avian Visitors — Frame</title><style>body{max-width:950px;margin:30px auto;padding:0 20px;background:#efece0;color:#222;font:18px Georgia}button,select{font:inherit;padding:10px;margin:5px}img{max-width:100%;max-height:75vh}a{color:inherit}#status{font-size:15px}</style><h1>Avian Visitors</h1><p><a href="/app/">Open stamps, statistics & recordings →</a></p><select id="mode"><option value="collage">Heard Today</option><option value="stamps">Stamp Collection</option><option value="most-heard">Most Heard</option><option value="activity">Activity</option><option value="first-seen">First Detections</option></select><button onclick="change({action:'previous'})">← Previous</button><button onclick="change({action:'next'})">Next →</button><p id="status"></p><img id="preview" src="/preview.png"><script>async function refresh(){let s=await(await fetch('/controls.json')).json();mode.value=s.selection.mode;document.getElementById('status').textContent='Page '+(s.selection.page+1)+' · '+(s.history.history_complete?'History synced':('Importing history: '+s.history.records+' records'))+(s.device?' · Last device check-in: '+new Date(s.device.last_seen).toLocaleString()+(s.device.next_wake?' · Next wake: '+new Date(s.device.next_wake).toLocaleString():'')+(s.device.displayed_at?' · Last completed refresh: '+new Date(s.device.displayed_at).toLocaleString():''):'');preview.src='/preview.png?t='+Date.now()}async function change(c){let r=await fetch('/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(c)});if(!r.ok)alert((await r.json()).error);await refresh()}mode.onchange=()=>change({mode:mode.value,page:0});refresh();setInterval(refresh,60000);</script>''','text/html')
 if path=='/controls.json':
  with transaction(data):
   snapshot={'selection':state(data),'device':json.loads((data/'device.json').read_text()) if (data/'device.json').exists() else None}
  return send({**snapshot,'history':history.api('status',{})})
 if path=='/display':
  mode=p.get('mode','stamps');page=int(p.get('page',0))
  if mode not in views.MODES or mode=='collage' or page<0:return send({'error':'Invalid page'},status=400)
  return send(views.page(mode,page),'text/html')
 if path=='/app/avian/api/menu.php':
  return send({'items':[{'label':'Frame controls','href':'/','native':True}], 'auth':{'required':False,'lan_policy':True}})
 if path=='/app/avian/api/bundle-assets.php':
  front=root/'avian-visitors/avian/frontend'
  dims=json.loads((front/'dims.json').read_text());masks=json.loads((front/'masks.json').read_text())
  return send({'ok':True,'active':{'id':'official-western-us-woodblock','version':'1.0.0','revision':'included-woodblock-v1','content_revision':'0'*64,'included':True,'name':'Japanese Woodblock','species_count':len({re.sub('-2$','',k) for k in dims}),'pose_count':len(dims)},'dims':dims,'masks':masks},cache=True)
 if '/avian/api/birdnet-api.php' in path:
  try:return send(history.api(p.get('action','recent'),p))
  except ValueError as e:return send({'error':str(e)},status=400)
 if '/avian/api/cutout.php' in path:
  slug=re.sub('[^a-z0-9]+','-',p.get('sci','').lower()).strip('-');art=root/'avian-visitors/avian/assets/illustrations';file=art/(slug+('-2' if p.get('pose')=='2' else '')+'.png')
  if not file.exists():file=art/(slug+'.png')
  if not file.exists():
   dims=json.loads((root/'avian-visitors/avian/frontend/dims.json').read_text())
   if slug in dims:
    cache=data/'illustrations';cache.mkdir(exist_ok=True)
    name=slug+('-2' if p.get('pose')=='2' and slug+'-2' in dims else '')+'.png'
    file=cache/name
    if not file.exists():
     with urllib.request.urlopen('https://raw.githubusercontent.com/Twarner491/AvianVisitors/2f18a66676b85d9548cfcbca21d94a4aab88e17a/avian/assets/illustrations/'+name,timeout=45) as response:raw=response.read(20_000_001)
     if len(raw)>20_000_000:raise ValueError('Artwork too large')
     from PIL import Image
     with Image.open(io.BytesIO(raw)) as im:im.verify()
     atomic(file,raw)
   else:file=root/'avian-visitors/avian/frontend/nest-eggs.webp'
  return send(file.read_bytes(),mimetypes.guess_type(file.name)[0] or 'image/png',max_age=3600)
 if '/avian/api/recording' in path:
  c=history.db()
  try:
   r=c.execute('SELECT id,audio,start,end FROM detections WHERE id=?',(p.get('detection',''),)).fetchone()
   if not r:r=c.execute('SELECT id,audio,start,end FROM detections WHERE sci=? AND audio IS NOT NULL ORDER BY confidence DESC LIMIT 1',(p.get('sci',''),)).fetchone()
  finally:c.close()
  if not r or not r['audio']:return send({'error':'Recording unavailable'},status=404)
  url=r['audio']
  if urlsplit(url).hostname!='media.birdweather.com':return send({'error':'Unexpected audio host'},status=502)
  return send(recording_bytes(data,r,atomic),'audio/wav')
 if '/avian/api/wiki.php' in path:
  import birdweather
  sci=p.get('sci','');cache=data/'descriptions';cache.mkdir(exist_ok=True);file=cache/(hashlib.sha256(sci.encode()).hexdigest()+'.json')
  if not file.exists():
   species=birdweather._graphql('query($s:String!){species(scientificName:$s){wikipediaSummary wikipediaUrl}}',20,variables={'s':sci},strict=True)['data']['species'] or {}
   atomic(file,json.dumps({'extract':species.get('wikipediaSummary') or '', 'source':{'url':species.get('wikipediaUrl') or ''}}).encode())
  return send(file.read_bytes())
 # Upstream stamp templates load decorative art outside the frontend tree.
 for prefix in ('/app/avian/assets/references/', '/avian/assets/references/'):
  if path.startswith(prefix):
   base=(root/'avian-visitors/avian/assets/references').resolve()
   file=(base/path[len(prefix):]).resolve()
   if not file.is_relative_to(base) or not file.is_file():return send({'error':'Not found'},status=404)
   return send(file.read_bytes(),mimetypes.guess_type(file.name)[0] or 'application/octet-stream',cache=True)
 if path.startswith('/avian/frontend/'):
  path='/app/'+path[len('/avian/frontend/'):]
 if path.startswith('/app/'):

  rel=path[len('/app/'):] or 'index.html';base=(root/'avian-visitors/avian/frontend').resolve();file=(base/rel).resolve()
  if not file.is_relative_to(base) or not file.is_file():return send({'error':'Not found'},status=404)
  return send(file.read_bytes(),mimetypes.guess_type(file.name)[0] or 'application/octet-stream',cache=True)
 return False

def render_dependencies(root,data=None):
 """All renderer/template/frontend/art inputs, including downloaded artwork."""
 base=root/'avian-visitors'
 roots=[base/'avian/frontend',base/'avian/assets',base/'frame']
 if data is not None:roots.append(data/'illustrations')
 assets=[]
 for directory in roots:
  for f in sorted(directory.rglob('*')):
   if f.is_file() and f.suffix in ('.py','.html','.js','.css','.json','.png','.webp','.svg','.woff','.woff2','.ttf'):
    info=f.stat();assets.append((str(f),info.st_mtime_ns,info.st_size))
 sources=[(f.name,hashlib.sha256(f.read_bytes()).hexdigest()) for f in sorted(Path(__file__).parent.glob('*.py'))
          if not f.name.startswith(('test_','check_','smoke_'))]
 return {'assets':assets,'sources':sources}

def catalog(root,data,atomic,publish,collage,dependencies=None):
 from PIL import Image
 entries=[dict(collage,mode='collage',page=0,title='Heard Today')]
 cachefile=data/'page-cache.json'
 cache=json.loads(cachefile.read_text()) if cachefile.exists() else {}
 fresh={}
 if dependencies is None:dependencies=render_dependencies(root,data)
 dep_hash=hashlib.sha256(json.dumps(dependencies,sort_keys=True).encode()).hexdigest()
 with ExitStack() as stack:
  stack.enter_context(views.render_cache())
  page=None;failed_assets=[]
  for d in views.definitions():
   if d['mode']=='collage':continue
   html=views.page(d['mode'],d['page'])
   key=d['mode']+':'+str(d['page'])
   digest=hashlib.sha256((html+'\0'+dep_hash).encode()).hexdigest()
   prior=cache.get(key,{})
   if prior.get('digest')==digest and (data/prior['manifest']['image'].lstrip('/')).exists():
    entries.append(dict(prior['manifest'],**d));fresh[key]=prior;continue
   if page is None:
    # Most scheduled runs reuse all pages; do not even start Playwright then.
    from playwright.sync_api import sync_playwright
    p=stack.enter_context(sync_playwright());browser=p.chromium.launch(headless=True)
    stack.callback(browser.close)
    page=browser.new_page(viewport={'width':600,'height':800},device_scale_factor=2)
    page.on('response',lambda r: failed_assets.append((r.status,r.url)) if r.status>=400 else None)
    page.on('requestfailed',lambda r: failed_assets.append(('network',r.url)))
   failed_assets.clear()
   url='http://127.0.0.1:8080/display?mode='+d['mode']+'&page='+str(d['page'])
   # Render the HTML used for the cache digest even if history changes mid-run.
   page.route(url,lambda route,request,body=html:route.fulfill(status=200,content_type='text/html',body=body),times=1)
   page.goto(url,wait_until='networkidle')
   page.wait_for_function('window.pageReady===true',timeout=30000)
   broken=page.evaluate('Array.from(document.images).filter(i=>!i.complete||!i.naturalWidth).map(i=>i.src)')
   if broken or failed_assets:raise RuntimeError('Stamp assets failed: '+str(broken+failed_assets))
   overflow=page.locator('.ranking,.chart,.totals,.stamp,main>header,main>footer').evaluate_all('(els)=>els.filter(e=>{const r=e.getBoundingClientRect();return r.x<8||r.right>592||r.y<10||r.bottom>790}).map(e=>e.className||e.tagName)')
   if overflow:raise RuntimeError('Page exceeds mat-safe bounds: '+str(d)+' '+str(overflow))
   buf=page.screenshot()
   with Image.open(io.BytesIO(buf)) as im:m=publish(im,'ready',[],activate=False)
   entries.append(dict(m,**d))
   fresh[key]={'digest':digest,'manifest':m}
 atomic(cachefile,json.dumps(fresh).encode())
 with transaction(data):
  atomic(data/'catalog.json',json.dumps(entries).encode())
  _select(data,atomic,{})
