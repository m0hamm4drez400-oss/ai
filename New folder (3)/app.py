import os,sqlite3,secrets,hashlib,json,uuid,time
from pathlib import Path
from datetime import datetime,timezone
import httpx
from fastapi import FastAPI,Request,Response,UploadFile,File,HTTPException
from fastapi.responses import FileResponse,StreamingResponse
from pydantic import BaseModel,EmailStr,Field
BASE=Path(__file__).parent; DATA=Path(os.getenv("DATA_DIR",BASE/"data")); DATA.mkdir(exist_ok=True,parents=True); UP=DATA/"uploads"; UP.mkdir(exist_ok=True); DB=DATA/"app.sqlite"
SECRET=os.getenv("SESSION_SECRET","replace-this-secret"); SECURE=os.getenv("COOKIE_SECURE","false").lower()=="true"
app=FastAPI(title="OmniAI API")
def conn():
 c=sqlite3.connect(DB); c.row_factory=sqlite3.Row; return c
with conn() as c:c.executescript("CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,email TEXT UNIQUE,name TEXT,pw TEXT,avatar TEXT,plan TEXT DEFAULT 'free',twofa INTEGER DEFAULT 0);CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY,uid TEXT,created TEXT);CREATE TABLE IF NOT EXISTS prefs(uid TEXT,k TEXT,v TEXT,PRIMARY KEY(uid,k));CREATE TABLE IF NOT EXISTS memory(uid TEXT,text TEXT);")
def ph(p):return hashlib.pbkdf2_hmac('sha256',p.encode(),SECRET.encode(),220000).hex()
def user(req,need=True):
 t=req.cookies.get('omni_session'); row=None
 if t:
  with conn() as c:row=c.execute('SELECT u.* FROM users u JOIN sessions s ON u.id=s.uid WHERE s.token=?',(t,)).fetchone()
 if row is None and need:raise HTTPException(401,detail='Authentication required')
 return row
def session(res,uid):
 t=secrets.token_urlsafe(36)
 with conn() as c:c.execute('INSERT INTO sessions VALUES(?,?,?)',(t,uid,datetime.now(timezone.utc).isoformat()))
 res.set_cookie('omni_session',t,httponly=True,secure=SECURE,samesite='lax',max_age=2592000,path='/')
def uj(u):return {'name':u['name'],'email':u['email'],'avatar_url':u['avatar'] or '', 'plan':{'id':u['plan'],'name':u['plan'].title(),'renews_at':None}}
class Reg(BaseModel):email:EmailStr;password:str=Field(min_length=8,max_length=256);name:str=Field(min_length=1,max_length=80)
class Log(BaseModel):email:EmailStr;password:str
class Verify(BaseModel):email:EmailStr;code:str
class Chat(BaseModel):model:str='auto';messages:list[dict];stream:bool=True;temperature:float=.7;max_tokens:int=2048;media:list[dict]|None=None
@app.get('/')
def home():return FileResponse(BASE/'index.html')
@app.get('/health')
def health():return {'status':'ok'}
@app.get('/api/auth/me')
def me(req:Request):
 u=user(req,False)
 if not u:raise HTTPException(401,detail='guest')
 return {'user':uj(u)}
@app.post('/api/auth/register')
def register(b:Reg,req:Request,res:Response):
 with conn() as c:
  if c.execute('SELECT 1 FROM users WHERE email=?',(b.email.lower(),)).fetchone():raise HTTPException(409,detail='Email already exists')
  uid=str(uuid.uuid4());c.execute('INSERT INTO users(id,email,name,pw) VALUES(?,?,?,?)',(uid,b.email.lower(),b.name.strip(),ph(b.password)))
 session(res,uid);return {'user':{'name':b.name,'email':b.email.lower(),'avatar_url':'','plan':{'id':'free','name':'Free','renews_at':None}}}
@app.post('/api/auth/login')
def login(b:Log,req:Request,res:Response):
 with conn() as c:u=c.execute('SELECT * FROM users WHERE email=?',(b.email.lower(),)).fetchone()
 if not u or not secrets.compare_digest(u['pw'],ph(b.password)):raise HTTPException(401,detail='Invalid email or password')
 session(res,u['id']);return {'user':uj(u)}
@app.post('/api/auth/logout')
def logout(req:Request,res:Response):
 t=req.cookies.get('omni_session')
 if t:
  with conn() as c:c.execute('DELETE FROM sessions WHERE token=?',(t,))
 res.delete_cookie('omni_session',path='/');return {'ok':True}
@app.get('/api/auth/logout-status')
def ls():return {'available':True}
@app.get('/api/auth/providers')
def providers():return {'providers':[]}
@app.get('/api/auth/2fa')
def twofa(req:Request):return {'enabled':bool(user(req)['twofa'])}
@app.post('/api/auth/2fa/setup')
def twofas(req:Request):
 u=user(req)
 with conn() as c:c.execute('UPDATE users SET twofa=1 WHERE id=?',(u['id'],))
 return {'message':'Two-factor setting enabled'}
@app.post('/api/auth/verify')
def verify(b:Verify):raise HTTPException(400,detail='Invalid verification code')
@app.post('/api/auth/verify/resend')
def resend(b:dict):raise HTTPException(503,detail='Email verification is not configured')
NGROK_HEADERS={"ngrok-skip-browser-warning":"true","User-Agent":"Cs_GPT_Client/1.0"}
def backend_url(default):
 return os.getenv('KAGGLE_BACKEND_URL','').strip().rstrip('/') or default.rstrip('/')
def diagnostic(exc):
 response=getattr(exc,'response',None)
 if response is not None:
  snippet=response.text[:300].replace('\\n',' ') if response.text else ''
  return f"Backend HTTP {response.status_code}; response: {snippet or '<empty>'}"
 return f"Backend connection failed: {type(exc).__name__}: {str(exc)[:300]}"
@app.get('/api/models')
def models():
 out=[]
 for ident,url in [('ollama-coder',os.getenv('OLLAMA_CODER_URL','http://localhost:11435')),('ollama',os.getenv('OLLAMA_DEFAULT_URL','http://localhost:11434'))]:
  url=backend_url(url)
  try:
   r=httpx.get(url+'/api/tags',headers=NGROK_HEADERS,timeout=3)
   r.raise_for_status(); data=r.json()
   ms=data.get('models',[])
   if ms:out.append({'id':ident,'configured':True,'models':[x['name'] for x in ms]})
  except Exception as e: print(f"Model discovery failed for {url}: {diagnostic(e)}")
 return {'providers':out}
async def events(b):
 model=b.model.split('/')[-1] if '/' in b.model else os.getenv('OLLAMA_MODEL','llama3.2')
 default=os.getenv('OLLAMA_CODER_URL','http://localhost:11435') if 'code' in b.model.lower() else os.getenv('OLLAMA_DEFAULT_URL','http://localhost:11434')
 base=backend_url(default); target_url=f"{base}/api/chat"
 try:
  async with httpx.AsyncClient(timeout=120) as cl:
   async with cl.stream('POST',target_url,headers=NGROK_HEADERS,json={'model':model,'messages':b.messages[-40:],'stream':True,'options':{'temperature':b.temperature,'num_predict':b.max_tokens}}) as rr:
    rr.raise_for_status()
    content_type=rr.headers.get('content-type','').lower()
    if 'text/html' in content_type:
     snippet=(await rr.aread()).decode('utf-8','replace')[:300]
     raise RuntimeError(f"Backend returned HTML instead of an Ollama stream: {snippet}")
    async for line in rr.aiter_lines():
     if line:
      try:
       x=json.loads(line); txt=x.get('message',{}).get('content','')
       if txt:yield 'data: '+json.dumps({'choices':[{'delta':{'content':txt}}]},ensure_ascii=False)+'\n\n'
      except ValueError:
       raise RuntimeError(f"Backend returned non-JSON stream data: {line[:300]}")
  yield 'data: [DONE]\n\n';return
 except Exception as e:
  reason=diagnostic(e)
  print(f"Ollama backend request failed ({target_url}): {reason}")
  msg=f"Backend error: {reason}"
  yield 'data: '+json.dumps({'choices':[{'delta':{'content':msg}}]},ensure_ascii=False)+'\n\n'
  yield 'data: [DONE]\n\n'
@app.post('/api/chat')
def chat(b:Chat,req:Request):
 if not b.messages:raise HTTPException(400,detail='messages required')
 if sum(len(str(m)) for m in (b.media or []))>20_000_000:raise HTTPException(413,detail='Media too large')
 return StreamingResponse(events(b),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})
@app.get('/api/billing/plans')
def plans():return {'plans':[{'id':'free','name':'Free','price':0,'period':'month','description':'Starter plan','features':['Chat'],'highlight':False,'cta':'Free'},{'id':'plus','name':'Plus','price':9,'period':'month','description':'More usage','features':['Higher limits','Advanced models'],'highlight':True,'cta':'Choose plan'}]}
@app.post('/api/billing/checkout')
def checkout(req:Request,b:dict):user(req);raise HTTPException(503,detail='Payments not configured')
@app.post('/api/billing/portal')
def portal(req:Request):user(req);raise HTTPException(503,detail='Payments not configured')
@app.get('/api/account')
def account(req:Request):user(req);return {'ok':True}
@app.patch('/api/account/profile')
def profile(req:Request,b:dict):
 u=user(req);n=str(b.get('name','')).strip()
 if not n or len(n)>80:raise HTTPException(400,detail='Invalid name')
 with conn() as c:c.execute('UPDATE users SET name=? WHERE id=?',(n,u['id']))
 return {'name':n}
@app.post('/api/account/avatar')
async def avatar(req:Request,avatar:UploadFile=File(...)):
 u=user(req);data=await avatar.read(5_000_001)
 if len(data)>5_000_000 or avatar.content_type not in ['image/png','image/jpeg','image/webp','image/gif']:raise HTTPException(400,detail='Invalid image (max 5 MB)')
 ext={'image/png':'png','image/jpeg':'jpg','image/webp':'webp','image/gif':'gif'}[avatar.content_type];name=u['id']+'-'+uuid.uuid4().hex+'.'+ext;(UP/name).write_bytes(data);url='/uploads/'+name
 with conn() as c:c.execute('UPDATE users SET avatar=? WHERE id=?',(url,u['id']))
 return {'avatar_url':url}
@app.get('/uploads/{name}')
def upload(name:str):
 p=UP/Path(name).name
 if not p.is_file():raise HTTPException(404)
 return FileResponse(p)
@app.post('/api/account/export')
def export(req:Request):
 u=user(req)
 with conn() as c:m=[x['text'] for x in c.execute('SELECT text FROM memory WHERE uid=?',(u['id'],))]
 return {'user':uj(u),'memories':m}
@app.post('/api/account/delete')
def delete(req:Request,res:Response):
 u=user(req)
 with conn() as c:
  for t in ['sessions','prefs','memory']:c.execute('DELETE FROM '+t+' WHERE '+('uid' if t!='sessions' else 'uid')+'=?',(u['id'],))
  c.execute('DELETE FROM users WHERE id=?',(u['id'],))
 res.delete_cookie('omni_session',path='/');return {'ok':True}
def prefs(req,kind):
 u=user(req)
 with conn() as c: rows=c.execute('SELECT k,v FROM prefs WHERE uid=? AND k LIKE ?',(u['id'],kind+'_%')).fetchall()
 return {x['k'][len(kind)+1:]:json.loads(x['v']) for x in rows}
@app.get('/api/notifications')
def getn(req:Request):return {'account':True,'announcements':True,'email':False,'quota':True,**prefs(req,'notif')}
@app.put('/api/notifications')
def putn(req:Request,b:dict):
 u=user(req)
 for k,v in b.items():
  if k not in ['account','announcements','email','quota'] or not isinstance(v,bool):raise HTTPException(400)
  with conn() as c:c.execute('INSERT OR REPLACE INTO prefs VALUES(?,?,?)',(u['id'],'notif_'+k,json.dumps(v)))
 return getn(req)
@app.get('/api/memory')
def getm(req:Request):
 u=user(req)
 with conn() as c:items=[{'text':x['text']} for x in c.execute('SELECT text FROM memory WHERE uid=?',(u['id'],))]
 p=prefs(req,'mem');return {'enabled':p.get('enabled',True),'use_history':p.get('use_history',False),'items':items}
@app.put('/api/memory')
def putm(req:Request,b:dict):
 u=user(req)
 for k,v in b.items():
  if k not in ['enabled','use_history'] or not isinstance(v,bool):raise HTTPException(400)
  with conn() as c:c.execute('INSERT OR REPLACE INTO prefs VALUES(?,?,?)',(u['id'],'mem_'+k,json.dumps(v)))
 return getm(req)
@app.delete('/api/memory')
def delm(req:Request):
 u=user(req)
 with conn() as c:c.execute('DELETE FROM memory WHERE uid=?',(u['id'],))
 return {'ok':True}
@app.post('/api/memory/corrections')
def corr(req:Request,b:dict):
 u=user(req);text=str(b.get('text','')).strip()
 if not text or len(text)>1000:raise HTTPException(400)
 with conn() as c:c.execute('INSERT INTO memory VALUES(?,?)',(u['id'],text))
 return {'ok':True}
@app.get('/api/sessions')
def gets(req:Request):
 u=user(req);token=req.cookies.get('omni_session')
 with conn() as c:rows=c.execute('SELECT token,created FROM sessions WHERE uid=?',(u['id'],)).fetchall()
 return {'sessions':[{'device':'Browser','last_active':x['created'],'current':x['token']==token} for x in rows]}
@app.delete('/api/sessions/others')
def dels(req:Request):
 u=user(req);t=req.cookies.get('omni_session')
 with conn() as c:c.execute('DELETE FROM sessions WHERE uid=? AND token<>?',(u['id'],t))
 return {'ok':True}
