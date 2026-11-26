import base64
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import smtplib
import sqlite3
from contextlib import contextmanager
from urllib.parse import urlsplit
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile, File
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas
from pypdf import PdfReader
from cryptography.fernet import Fernet
from sap_adapter import SapError, fetch_employees

ROOT = Path(__file__).parent
DATA = Path(os.getenv('DATA_DIR', str(ROOT / 'data'))).resolve()
FILES = DATA / 'files'
DB = DATA / 'archive.db'
TEMPLATES = DATA / 'templates'
for folder in (DATA, FILES, TEMPLATES):
    folder.mkdir(parents=True, exist_ok=True)
envfile = ROOT / '.env'
if envfile.exists():
    for line in envfile.read_text(encoding='utf-8').splitlines():
        if line and not line.lstrip().startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            os.environ.setdefault(k.strip(), v.strip())
SECRET = os.getenv('APP_SECRET', '')
if len(SECRET) < 24:
    raise RuntimeError('Set APP_SECRET to at least 24 characters in .env')
CRYPTO = Fernet(base64.urlsafe_b64encode(hashlib.sha256((SECRET + ':settings-v1').encode()).digest()))
for source in (ROOT / 'templates' / 'source').glob('*.docx'):
    destination = TEMPLATES / source.name
    if not destination.exists(): destination.write_bytes(source.read_bytes())

SETTING_FIELDS = ('SAP_ODATA_SERVICE_ROOT','SAP_ODATA_ENTITY_SET','SAP_ODATA_FIELD_MAP','SAP_AUTH_MODE','SAP_API_TOKEN','SAP_USER','SAP_PASSWORD','SAP_CLIENT','SMTP_HOST','SMTP_PORT','SMTP_USER','SMTP_PASSWORD','SMTP_STARTTLS','HR_FROM_EMAIL','EMAIL_EVENT_SECRET')
SECRET_FIELDS = frozenset(('SAP_API_TOKEN','SAP_PASSWORD','SMTP_PASSWORD','EMAIL_EVENT_SECRET'))

def settings(c):
    result = {k:os.getenv(k,'') for k in SETTING_FIELDS}
    for row in c.execute('SELECT key,value FROM integration_settings'):
        result[row['key']] = CRYPTO.decrypt(row['value'].encode()).decode()
    return result

def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

@contextmanager
def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()

def pw_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    return salt + ':' + hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), 310000).hex()

def verify_pw(password, stored):
    salt, _ = stored.split(':', 1)
    return hmac.compare_digest(pw_hash(password, salt), stored)

def init():
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL, project TEXT, password TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS employees(id TEXT PRIMARY KEY, name TEXT NOT NULL, designation TEXT, department TEXT, project TEXT, status TEXT, email TEXT, manager_name TEXT, manager_email TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, ref TEXT UNIQUE NOT NULL, employee_id TEXT NOT NULL REFERENCES employees(id), employee_snapshot TEXT, type TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL, origin TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, created_by INTEGER NOT NULL REFERENCES users(id), approved_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL, approved_at TEXT, sent_at TEXT, recipient TEXT, cc TEXT, pdf_path TEXT, sha256 TEXT, UNIQUE(ref));
        CREATE TABLE IF NOT EXISTS attachments(id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id), name TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts TEXT NOT NULL, user_id INTEGER, action TEXT NOT NULL, document_id INTEGER, detail TEXT NOT NULL, previous_hash TEXT NOT NULL, event_hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS integration_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, changed_at TEXT NOT NULL, changed_by INTEGER NOT NULL REFERENCES users(id));
        CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT,'audit is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT,'audit is append-only'); END;
        ''')
        if 'employee_snapshot' not in [r['name'] for r in c.execute('PRAGMA table_info(documents)')]:
            c.execute('ALTER TABLE documents ADD COLUMN employee_snapshot TEXT')
        if not c.execute('SELECT 1 FROM users LIMIT 1').fetchone():
            email = os.getenv('ADMIN_EMAIL', '')
            password = os.getenv('ADMIN_PASSWORD', '')
            if not email or len(password) < 12:
                raise RuntimeError('Set ADMIN_EMAIL and ADMIN_PASSWORD (12+ characters) in .env')
            c.execute('INSERT INTO users(email,name,role,password) VALUES(?,?,?,?)', (email,'Administrator','super_admin',pw_hash(password)))
        if os.getenv('DEMO_MODE','false').lower()=='true' and not c.execute('SELECT 1 FROM employees LIMIT 1').fetchone():
            with (ROOT / 'sample_employees.csv').open(encoding='utf-8-sig', newline='') as f:
                for e in csv.DictReader(f):
                    c.execute('INSERT INTO employees VALUES(?,?,?,?,?,?,?,?,?,?)', (*[e.get(k,'') for k in ('id','name','designation','department','project','status','email','manager_name','manager_email')],now()))

def audit(c, user, action, document=None, detail=None):
    if not c.in_transaction: c.execute('BEGIN IMMEDIATE')
    detail = json.dumps(detail or {}, sort_keys=True, ensure_ascii=False)
    prev = c.execute('SELECT event_hash FROM audit ORDER BY id DESC LIMIT 1').fetchone()
    previous = prev['event_hash'] if prev else 'GENESIS'
    ts = now()
    payload = json.dumps([ts,user,action,document,detail,previous], ensure_ascii=False)
    digest = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    c.execute('INSERT INTO audit(ts,user_id,action,document_id,detail,previous_hash,event_hash) VALUES(?,?,?,?,?,?,?)', (ts,user,action,document,detail,previous,digest))

def token_for(uid, password_hash):
    payload = f'{uid}:{int(datetime.now(timezone.utc).timestamp())}'
    sig = hmac.new((SECRET+password_hash).encode(),payload.encode(),hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f'{payload}:{sig}'.encode()).decode()

def current(req, c):
    token = req.cookies.get('session','')
    try:
        uid, stamp, sig = base64.urlsafe_b64decode(token).decode().split(':')
        payload = f'{uid}:{stamp}'
        if int(datetime.now(timezone.utc).timestamp()) - int(stamp) > 28800: raise ValueError()
        user = c.execute('SELECT * FROM users WHERE id=? AND active=1',(uid,)).fetchone()
        if user and hmac.compare_digest(sig,hmac.new((SECRET+user['password']).encode(),payload.encode(),hashlib.sha256).hexdigest()): return user
    except (ValueError, TypeError, UnicodeError): pass
    raise HTTPException(401,'Sign in required')

def authorize(user, *roles):
    if user['role'] not in roles: raise HTTPException(403,'Insufficient permission')

def scoped_employee(c, user, employee_id):
    e = c.execute('SELECT * FROM employees WHERE id=?',(employee_id,)).fetchone()
    if not e: raise HTTPException(404,'Employee not found')
    if user['role'] == 'project_management' and e['project'] != user['project']:
        raise HTTPException(403,'Outside assigned project')
    return e

def scoped_document(c, user, document):
    if user['role']=='project_management':
        snapshot=json.loads(document['employee_snapshot'] or '{}') if 'employee_snapshot' in document.keys() else {}
        project=snapshot.get('project')
        if project is None:
            employee=c.execute('SELECT project FROM employees WHERE id=?',(document['employee_id'],)).fetchone()
            project=employee['project'] if employee else None
        if project!=user['project']: raise HTTPException(403,'Outside assigned project')

def pdf_bytes(d, e):
    buffer = io.BytesIO()
    p = Canvas(buffer,pagesize=A4)
    width,height = A4
    p.setFont('Helvetica-Bold',15); p.drawString(46,height-55,'HR LEGAL CORRESPONDENCE')
    p.setFont('Helvetica',10)
    lines = [f"Reference: {d['ref']}",f"Date: {now()[:10]}",f"Employee: {e['name']} ({e['id']})",f"Designation: {e['designation'] or ''}",f"Project: {e['project'] or ''}",f"Subject: {d['subject']}",'']
    for para in d['body'].splitlines():
        # Limit PDF input to Latin text until an approved bilingual renderer is configured.
        while len(para) > 92:
            cut = para.rfind(' ',0,92)
            if cut < 1: cut = 92
            lines.append(para[:cut]); para = para[cut:].lstrip()
        lines.append(para)
    y=height-88
    for line in lines:
        if y < 65: p.showPage(); y=height-55; p.setFont('Helvetica',10)
        p.drawString(46,y,line.encode('latin-1','replace').decode('latin-1'))
        y-=15
    p.setFont('Helvetica',8); p.drawString(46,35,'Issued copy. Verify SHA-256 against archive record.')
    p.save()
    return buffer.getvalue()

app = FastAPI(title='HR Legal Correspondence')
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
init()

@app.middleware('http')
async def same_origin_mutations(req: Request, call_next):
    if req.method in ('POST','PUT','PATCH','DELETE'):
        origin = req.headers.get('origin')
        expected_scheme = 'https' if os.getenv('COOKIE_SECURE','false').lower() == 'true' else req.url.scheme
        parsed = urlsplit(origin) if origin else None
        if parsed and (parsed.scheme != expected_scheme or parsed.netloc != req.headers.get('host')):
            return Response('Cross-origin request rejected',status_code=403)
    return await call_next(req)

@app.get('/',response_class=HTMLResponse)
def home(): return (ROOT/'static'/'index.html').read_text(encoding='utf-8')

@app.get('/health')
def health():
    with db() as c: c.execute('SELECT 1').fetchone()
    return {'status':'ok'}

@app.post('/api/login')
def login(email: str=Form(), password: str=Form()):
    with db() as c:
        user=c.execute('SELECT * FROM users WHERE email=? AND active=1',(email.strip().lower(),)).fetchone()
        if not user or not verify_pw(password,user['password']): raise HTTPException(401,'Invalid credentials')
        audit(c,user['id'],'login')
        r=Response(content=json.dumps({'name':user['name'],'role':user['role']}),media_type='application/json')
        r.set_cookie('session',token_for(user['id'],user['password']),httponly=True,samesite='strict',secure=os.getenv('COOKIE_SECURE','false').lower()=='true',max_age=28800)
        return r

@app.post('/api/logout')
def logout(req: Request):
    with db() as c:
        try: user=current(req,c); audit(c,user['id'],'logout')
        except HTTPException: pass
    r=Response('{}',media_type='application/json');r.delete_cookie('session');return r

@app.get('/api/me')
def me(req: Request):
    with db() as c:
        u=current(req,c);return {'id':u['id'],'name':u['name'],'role':u['role'],'project':u['project']}

@app.get('/api/employees')
def employees(req: Request,q: str=''):
    with db() as c:
        u=current(req,c)
        term=f'%{q}%'
        sql='SELECT id,name,designation,department,project,status,email,manager_name,manager_email FROM employees WHERE (id LIKE ? OR name LIKE ? OR project LIKE ? OR department LIKE ?)'
        args=[term]*4
        if u['role']=='project_management': sql+=' AND project=?';args.append(u['project'])
        return [dict(x) for x in c.execute(sql+' ORDER BY name LIMIT 200',args)]

@app.get('/api/documents')
def documents(req: Request,employee_id: str='',type: str='',status: str=''):
    with db() as c:
        u=current(req,c)
        sql="SELECT d.*,COALESCE(json_extract(d.employee_snapshot,'$.name'),e.name) employee_name,COALESCE(json_extract(d.employee_snapshot,'$.project'),e.project) project,COALESCE(json_extract(d.employee_snapshot,'$.department'),e.department) department FROM documents d JOIN employees e ON e.id=d.employee_id WHERE 1=1"
        args=[]
        if u['role']=='project_management': sql+=" AND COALESCE(json_extract(d.employee_snapshot,'$.project'),e.project)=?";args.append(u['project'])
        for column,value in [('d.employee_id',employee_id),('d.type',type),('d.status',status)]:
            if value: sql+=f' AND {column}=?';args.append(value)
        return [{k:v for k,v in dict(x).items() if k not in ('body','pdf_path')} for x in c.execute(sql+' ORDER BY d.id DESC LIMIT 500',args)]

@app.get('/api/dashboard')
def dashboard(req: Request):
    with db() as c:
        u=current(req,c)
        filt=' WHERE project=?' if u['role']=='project_management' else ''
        args=(u['project'],) if filt else ()
        total=c.execute('SELECT count(*) FROM employees'+filt,args).fetchone()[0]
        docs=documents(req)
        return {'employees':total,'issued':sum(d['status'] in ('sent','delivered','failed','bounced') for d in docs),'warnings':sum(d['type']=='warning' for d in docs),'terminations':sum(d['type']=='termination' for d in docs),'failed':sum(d['status']=='failed' for d in docs),'recent':docs[:8]}

@app.post('/api/documents')
def create(req: Request, employee_id: str=Form(), type: str=Form(), subject: str=Form(), body: str=Form()):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','hr_manager','hr_executive')
        e=scoped_employee(c,u,employee_id)
        if type not in ('warning','termination','deduction','resignation_rejection','transfer','other'): raise HTTPException(400,'Invalid type')
        if not subject.strip() or not body.strip(): raise HTTPException(400,'Subject and body required')
        if any(ord(ch)>255 for ch in body+subject): raise HTTPException(400,'PDF generation currently supports Latin characters only; upload an approved bilingual PDF instead')
        ref='HR-'+datetime.now(timezone.utc).strftime('%Y%m%d')+'-'+secrets.token_hex(4).upper()
        cur=c.execute('INSERT INTO documents(ref,employee_id,employee_snapshot,type,subject,body,status,origin,created_by,created_at,recipient,cc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(ref,employee_id,json.dumps(dict(e),ensure_ascii=False),type,subject.strip(),body.strip(),'draft','generated',u['id'],now(),e['email'],e['manager_email']))
        d=c.execute('SELECT * FROM documents WHERE id=?',(cur.lastrowid,)).fetchone()
        content=pdf_bytes(d,e);path=FILES/f'{ref}.pdf';path.write_bytes(content)
        digest=hashlib.sha256(content).hexdigest()
        c.execute('UPDATE documents SET pdf_path=?,sha256=? WHERE id=?',(str(path),digest,cur.lastrowid))
        audit(c,u['id'],'draft_created',cur.lastrowid,{'ref':ref,'sha256':digest})
        return {'id':cur.lastrowid,'ref':ref}

@app.post('/api/documents/pdf')
async def create_from_pdf(req: Request, employee_id: str=Form(), type: str=Form(), subject: str=Form(), file: UploadFile=File()):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','hr_manager','hr_executive')
        e=scoped_employee(c,u,employee_id)
        if type not in ('warning','termination','deduction','resignation_rejection','transfer','other'): raise HTTPException(400,'Invalid type')
        if not subject.strip(): raise HTTPException(400,'Subject required')
        content=await file.read(20_000_001)
        if len(content)>20_000_000 or not content.startswith(b'%PDF'):
            raise HTTPException(400,'Upload a PDF up to 20 MB')
        try:
            if not PdfReader(io.BytesIO(content)).pages: raise ValueError()
        except Exception: raise HTTPException(400,'PDF is unreadable or has no pages')
        ref='HR-'+datetime.now(timezone.utc).strftime('%Y%m%d')+'-'+secrets.token_hex(4).upper()
        path=FILES/f'{ref}.pdf';path.write_bytes(content)
        digest=hashlib.sha256(content).hexdigest()
        cur=c.execute('INSERT INTO documents(ref,employee_id,employee_snapshot,type,subject,body,status,origin,created_by,created_at,recipient,cc,pdf_path,sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(ref,employee_id,json.dumps(dict(e),ensure_ascii=False),type,subject.strip(),'','draft','approved_pdf',u['id'],now(),e['email'],e['manager_email'],str(path),digest))
        audit(c,u['id'],'pdf_draft_created',cur.lastrowid,{'ref':ref,'sha256':digest,'source_name':Path(file.filename or '').name})
        return {'id':cur.lastrowid,'ref':ref,'sha256':digest}

@app.post('/api/documents/{id}/approve')
def approve(id: int,req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','hr_manager')
        d=c.execute('SELECT * FROM documents WHERE id=?',(id,)).fetchone()
        if not d: raise HTTPException(404,'Document not found')
        if d['status']!='draft' or d['origin'] not in ('generated','approved_pdf'): raise HTTPException(409,'Document is not an approvable draft')
        e=scoped_employee(c,u,d['employee_id'])
        if not e['email'] or not e['manager_email']: raise HTTPException(400,'SAP employee and manager emails required')
        if d['pdf_path']:
            path=Path(d['pdf_path']);content=path.read_bytes()
            digest=hashlib.sha256(content).hexdigest()
            if digest!=d['sha256']: raise HTTPException(409,'PDF changed since upload')
        else:
            content=pdf_bytes(d,e); path=FILES/f'{d["ref"]}.pdf';path.write_bytes(content)
            digest=hashlib.sha256(content).hexdigest()
        c.execute('UPDATE documents SET status=?,approved_by=?,approved_at=?,pdf_path=?,sha256=? WHERE id=?',('approved',u['id'],now(),str(path),digest,id))
        audit(c,u['id'],'approved',id,{'sha256':digest,'recipient':e['email'],'cc':e['manager_email']})
        return {'status':'approved','sha256':digest}

@app.get('/api/documents/{id}/detail')
def document_detail(id: int,req: Request):
    with db() as c:
        u=current(req,c)
        d=c.execute('SELECT * FROM documents WHERE id=?',(id,)).fetchone()
        if not d: raise HTTPException(404,'Document not found')
        scoped_document(c,u,d)
        audit(c,u['id'],'document_viewed',id)
        return {k:d[k] for k in ('id','ref','employee_id','type','subject','body','status','origin','created_at','approved_at','sent_at','recipient','cc','sha256','version')}

@app.get('/api/documents/{id}/preview')
def document_preview(id: int,req: Request):
    with db() as c:
        u=current(req,c)
        d=c.execute('SELECT * FROM documents WHERE id=?',(id,)).fetchone()
        if not d or not d['pdf_path']: raise HTTPException(404,'PDF not found')
        scoped_document(c,u,d)
        path=Path(d['pdf_path'])
        content=path.read_bytes()
        if path.suffix.lower()!='.pdf' or hashlib.sha256(content).hexdigest()!=d['sha256']:
            raise HTTPException(409,'PDF integrity check failed')
        audit(c,u['id'],'pdf_previewed',id)
        return Response(content,media_type='application/pdf',headers={'Content-Disposition':f'inline; filename="{d["ref"]}.pdf"','Cache-Control':'no-store'})

@app.post('/api/documents/{id}/send')
def send(id: int,req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','hr_manager')
        d=c.execute('SELECT * FROM documents WHERE id=?',(id,)).fetchone()
        if not d: raise HTTPException(404,'Document not found')
        scoped_document(c,u,d)
        if d['status'] not in ('approved','failed'): raise HTTPException(409,'Document must be approved or failed')
        if any(str(d[field] or '').lower().endswith('.invalid') for field in ('recipient','cc')):
            raise HTTPException(400,'Sample employee addresses cannot be emailed')
        cfg=settings(c)
        host=cfg['SMTP_HOST'];sender=cfg['HR_FROM_EMAIL']
        if not host or not sender: raise HTTPException(503,'SMTP is not configured')
        path=Path(d['pdf_path'])
        content=path.read_bytes()
        if hashlib.sha256(content).hexdigest()!=d['sha256']: raise HTTPException(409,'Archived PDF hash mismatch')
        attachments=list(c.execute('SELECT * FROM attachments WHERE document_id=?',(id,)))
        msg=EmailMessage();msg['From']=sender;msg['To']=d['recipient'];msg['Cc']=d['cc'];msg['Subject']=f'{d["subject"]} [{d["ref"]}]'
        msg.set_content(f'Please find the official correspondence attached.\n\nReference: {d["ref"]}\nHuman Resources')
        msg.add_attachment(content,maintype='application',subtype='pdf',filename=f'{d["ref"]}.pdf')
        for item in attachments:
            blob=Path(item['path']).read_bytes()
            if hashlib.sha256(blob).hexdigest()!=item['sha256']: raise HTTPException(409,'Attachment hash mismatch')
            msg.add_attachment(blob,maintype='application',subtype='octet-stream',filename=item['name'])
        # Commit the in-progress state before contacting SMTP to avoid concurrent duplicate submissions.
        changed=c.execute('UPDATE documents SET status=? WHERE id=? AND status IN (?,?)',('submitting',id,'approved','failed'))
        if changed.rowcount!=1: raise HTTPException(409,'Submission already in progress')
        audit(c,u['id'],'email_submission_started',id)
        c.commit()
        try:
            with smtplib.SMTP(host,int(cfg['SMTP_PORT'] or '587'),timeout=20) as smtp:
                if (cfg['SMTP_STARTTLS'] or 'true').lower()=='true': smtp.starttls()
                if cfg['SMTP_USER']: smtp.login(cfg['SMTP_USER'],cfg['SMTP_PASSWORD'])
                smtp.send_message(msg)
        except Exception as ex:
            c.execute('UPDATE documents SET status=? WHERE id=?',('failed',id));audit(c,u['id'],'email_failed',id,{'error':type(ex).__name__})
            c.commit()
            raise HTTPException(502,'SMTP submission failed; check provider before retry')
        c.execute('UPDATE documents SET status=?,sent_at=? WHERE id=?',('sent',now(),id))
        audit(c,u['id'],'email_submitted',id,{'to':d['recipient'],'cc':d['cc'],'from':sender})
        return {'status':'sent'}

@app.post('/api/documents/{id}/resolve-submission')
def resolve_submission(id: int,req: Request,resolution: str=Form()):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin')
        d=c.execute('SELECT * FROM documents WHERE id=?',(id,)).fetchone()
        if not d: raise HTTPException(404,'Document not found')
        if d['status']!='submitting' or resolution not in ('sent','failed'):
            raise HTTPException(409,'Only an in-progress submission can be resolved')
        c.execute('UPDATE documents SET status=?,sent_at=? WHERE id=?',(resolution,now() if resolution=='sent' else None,id))
        audit(c,u['id'],'submission_reconciled',id,{'resolution':resolution})
        return {'status':resolution}

@app.post('/api/documents/{id}/attachments')
async def add_attachment(id: int,req: Request,file: UploadFile=File()):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','hr_manager','hr_executive')
        d=c.execute('SELECT * FROM documents WHERE id=?',(id,)).fetchone()
        if not d: raise HTTPException(404,'Document not found')
        scoped_document(c,u,d)
        if d['status']!='draft': raise HTTPException(409,'Attachments can only be added to drafts')
        name=Path(file.filename or '').name
        ext=Path(name).suffix.lower()
        if ext not in ('.pdf','.docx','.doc','.png','.jpg','.jpeg'): raise HTTPException(400,'Unsupported attachment')
        content=await file.read(20_000_001)
        if len(content)>20_000_000: raise HTTPException(413,'20 MB limit')
        sig={'.pdf':b'%PDF','.docx':b'PK','.doc':bytes.fromhex('D0CF11E0'),'.png':b'\x89PNG','.jpg':b'\xff\xd8','.jpeg':b'\xff\xd8'}
        if not content.startswith(sig[ext]): raise HTTPException(400,'File signature mismatch')
        path=FILES/f'{d["ref"]}-attachment-{secrets.token_hex(6)}{ext}'
        path.write_bytes(content);digest=hashlib.sha256(content).hexdigest()
        cur=c.execute('INSERT INTO attachments(document_id,name,path,sha256,size) VALUES(?,?,?,?,?)',(id,name,str(path),digest,len(content)))
        audit(c,u['id'],'attachment_added',id,{'attachment_id':cur.lastrowid,'name':name,'sha256':digest})
        return {'id':cur.lastrowid,'sha256':digest}

@app.get('/api/documents/{id}/attachments')
def list_attachments(id: int,req: Request):
    with db() as c:
        u=current(req,c)
        d=c.execute('SELECT employee_id,employee_snapshot FROM documents WHERE id=?',(id,)).fetchone()
        if not d: raise HTTPException(404,'Document not found')
        scoped_document(c,u,d)
        return [dict(x) for x in c.execute('SELECT id,name,sha256,size FROM attachments WHERE document_id=?',(id,))]

@app.get('/api/attachments/{id}/download')
def download_attachment(id: int,req: Request):
    with db() as c:
        u=current(req,c)
        a=c.execute('SELECT a.*,d.employee_id,d.employee_snapshot FROM attachments a JOIN documents d ON d.id=a.document_id WHERE a.id=?',(id,)).fetchone()
        if not a: raise HTTPException(404,'Attachment not found')
        scoped_document(c,u,a)
        path=Path(a['path'])
        if hashlib.sha256(path.read_bytes()).hexdigest()!=a['sha256']: raise HTTPException(409,'Attachment hash mismatch')
        audit(c,u['id'],'attachment_downloaded',a['document_id'],{'attachment_id':id})
        return FileResponse(path,filename=a['name'],media_type='application/octet-stream')

@app.post('/api/upload')
async def upload(req: Request, employee_id: str=Form(), type: str=Form(), file: UploadFile=File()):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','hr_manager','hr_executive')
        scoped_employee(c,u,employee_id)
        name=Path(file.filename or '').name
        ext=Path(name).suffix.lower()
        if ext not in ('.pdf','.docx','.doc','.png','.jpg','.jpeg'): raise HTTPException(400,'Unsupported file type')
        content=await file.read(20_000_001)
        if len(content)>20_000_000: raise HTTPException(413,'20 MB limit')
        signatures={'.pdf':b'%PDF','.docx':b'PK','.doc':bytes.fromhex('D0CF11E0'),'.png':b'\x89PNG','.jpg':b'\xff\xd8','.jpeg':b'\xff\xd8'}
        if not content.startswith(signatures[ext]): raise HTTPException(400,'File content does not match extension')
        ref='HIST-'+datetime.now(timezone.utc).strftime('%Y%m%d')+'-'+secrets.token_hex(4).upper()
        path=FILES/(ref+ext);path.write_bytes(content)
        digest=hashlib.sha256(content).hexdigest()
        e=scoped_employee(c,u,employee_id)
        cur=c.execute('INSERT INTO documents(ref,employee_id,employee_snapshot,type,subject,body,status,origin,created_by,created_at,pdf_path,sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(ref,employee_id,json.dumps(dict(e),ensure_ascii=False),type,name,'','historical','historical_upload',u['id'],now(),str(path),digest))
        audit(c,u['id'],'historical_uploaded',cur.lastrowid,{'name':name,'sha256':digest})
        return {'id':cur.lastrowid,'ref':ref,'status':'historical'}

@app.get('/api/documents/{id}/download')
def download(id: int,req: Request):
    with db() as c:
        u=current(req,c)
        d=c.execute('SELECT * FROM documents WHERE id=?',(id,)).fetchone()
        if not d or not d['pdf_path']: raise HTTPException(404,'File not found')
        scoped_document(c,u,d)
        path=Path(d['pdf_path']);content=path.read_bytes()
        if hashlib.sha256(content).hexdigest()!=d['sha256']: raise HTTPException(409,'File hash mismatch')
        audit(c,u['id'],'downloaded',id)
        return FileResponse(path,filename=path.name,media_type='application/octet-stream')

@app.get('/api/audit')
def audit_list(req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','auditor_legal','hr_manager')
        return [dict(x) for x in c.execute('SELECT id,ts,user_id,action,document_id,detail,previous_hash,event_hash FROM audit ORDER BY id DESC LIMIT 500')]

@app.get('/api/audit/verify')
def audit_verify(req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','auditor_legal')
        previous='GENESIS'
        for row in c.execute('SELECT * FROM audit ORDER BY id'):
            payload=json.dumps([row['ts'],row['user_id'],row['action'],row['document_id'],row['detail'],previous],ensure_ascii=False)
            expected=hmac.new(SECRET.encode(),payload.encode(),hashlib.sha256).hexdigest()
            if row['previous_hash']!=previous or not hmac.compare_digest(row['event_hash'],expected): return {'valid':False,'failed_id':row['id']}
            previous=row['event_hash']
        return {'valid':True}

@app.get('/api/reports/correspondence.csv')
def correspondence_report(req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin','hr_manager','auditor_legal')
        out=io.StringIO();writer=csv.writer(out)
        writer.writerow(['Reference','Employee ID','Employee name','Project','Department','Type','Origin','Status','Created UTC','Sent UTC','Recipient','CC','SHA-256'])
        for row in c.execute("SELECT d.ref,d.employee_id,COALESCE(json_extract(d.employee_snapshot,'$.name'),e.name),COALESCE(json_extract(d.employee_snapshot,'$.project'),e.project),COALESCE(json_extract(d.employee_snapshot,'$.department'),e.department),d.type,d.origin,d.status,d.created_at,d.sent_at,d.recipient,d.cc,d.sha256 FROM documents d JOIN employees e ON e.id=d.employee_id ORDER BY d.id"):
            writer.writerow(list(row))
        audit(c,u['id'],'report_exported')
        return Response(out.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="correspondence-report.csv"'})

@app.post('/api/email-events')
async def email_event(req: Request):
    with db() as c: secret=settings(c)['EMAIL_EVENT_SECRET']
    if len(secret)<24: raise HTTPException(503,'Email event ingestion not configured')
    raw=await req.body()
    signature=req.headers.get('X-HR-Signature','')
    expected=hmac.new(secret.encode(),raw,hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature,expected): raise HTTPException(401,'Invalid event signature')
    try: payload=json.loads(raw)
    except ValueError: raise HTTPException(400,'Invalid JSON')
    ref=payload.get('reference');status=payload.get('status')
    if status not in ('delivered','bounced','failed') or not isinstance(ref,str): raise HTTPException(400,'Invalid event')
    with db() as c:
        d=c.execute('SELECT * FROM documents WHERE ref=?',(ref,)).fetchone()
        if not d: raise HTTPException(404,'Reference not found')
        if d['status'] not in ('sent','delivered','bounced','failed'): raise HTTPException(409,'Document was not submitted')
        if d['status']==status: return {'status':status,'duplicate':True}
        c.execute('UPDATE documents SET status=? WHERE id=?',(status,d['id']))
        audit(c,None,'email_provider_status',d['id'],{'status':status,'provider_event_id':str(payload.get('event_id',''))[:120]})
        return {'status':status}

@app.get('/api/templates/source')
def source_templates(req: Request):
    with db() as c: current(req,c)
    return [{'name':p.name,'key':p.name} for p in sorted(TEMPLATES.glob('*.docx'))]

@app.get('/api/templates/source/{name}')
def source_template(name: str,req: Request):
    with db() as c:
        u=current(req,c)
        if name!=Path(name).name: raise HTTPException(400,'Invalid template')
        path=TEMPLATES/name
        if not path.is_file() or path.suffix.lower()!='.docx': raise HTTPException(404,'Template not found')
        audit(c,u['id'],'template_downloaded',None,{'name':name})
        return FileResponse(path,filename=name,media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')

@app.get('/api/sap/requirements')
def sap_requirements(req: Request):
    with db() as c:
        current(req,c);cfg=settings(c)
    return {'status':'not_configured' if not cfg['SAP_ODATA_SERVICE_ROOT'] else 'configuration_present','required_fields':['id','name','designation','department','project','status','email','manager_name','manager_email'],'note':'SAP ERP 6.0 EHP7 Gateway OData V2 service root, entity set, field map and authentication must be confirmed by the SAP team.'}

@app.post('/api/sap/sync')
def sap_sync(req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin')
        try:
            payload=fetch_employees(config=settings(c))
        except SapError as ex: raise HTTPException(502,str(ex))
        count=0
        for e in payload:
            c.execute('''INSERT INTO employees(id,name,designation,department,project,status,email,manager_name,manager_email,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,designation=excluded.designation,department=excluded.department,project=excluded.project,status=excluded.status,email=excluded.email,manager_name=excluded.manager_name,manager_email=excluded.manager_email,updated_at=excluded.updated_at''',
            (*[str(e.get(k) or '') for k in ('id','name','designation','department','project','status','email','manager_name','manager_email')],now()))
            count+=1
        audit(c,u['id'],'sap_sync',None,{'count':count})
        return {'synchronized':count}

@app.get('/api/settings')
def get_settings(req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin')
        cfg=settings(c)
        return {k:({'configured':bool(cfg[k])} if k in SECRET_FIELDS else cfg[k]) for k in SETTING_FIELDS}

@app.post('/api/settings')
def save_settings(req: Request, payload: dict):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin')
        if not payload or any(k not in SETTING_FIELDS for k in payload): raise HTTPException(400,'Unknown setting')
        if any(not isinstance(v,str) or len(v)>4000 for v in payload.values()): raise HTTPException(400,'Invalid setting value')
        if payload.get('SAP_ODATA_SERVICE_ROOT') and not payload['SAP_ODATA_SERVICE_ROOT'].startswith('https://'):
            raise HTTPException(400,'SAP URL must use HTTPS')
        if payload.get('SAP_ODATA_FIELD_MAP'):
            try: mapping=json.loads(payload['SAP_ODATA_FIELD_MAP'])
            except ValueError: raise HTTPException(400,'Invalid field map JSON')
            if set(mapping)!=set(('id','name','designation','department','project','status','email','manager_name','manager_email')):
                raise HTTPException(400,'Field map must include all nine employee fields')
        if payload.get('SAP_AUTH_MODE') and payload['SAP_AUTH_MODE'] not in ('bearer','basic'): raise HTTPException(400,'Invalid SAP auth mode')
        if payload.get('SMTP_PORT') and not payload['SMTP_PORT'].isdigit(): raise HTTPException(400,'Invalid SMTP port')
        if payload.get('SMTP_STARTTLS') and payload['SMTP_STARTTLS'].lower() not in ('true','false'): raise HTTPException(400,'Invalid TLS setting')
        changed=[]
        for key,value in payload.items():
            if key in SECRET_FIELDS and not value: continue
            encrypted=CRYPTO.encrypt(value.encode()).decode()
            c.execute('INSERT INTO integration_settings(key,value,changed_at,changed_by) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,changed_at=excluded.changed_at,changed_by=excluded.changed_by',(key,encrypted,now(),u['id']))
            changed.append(key)
        audit(c,u['id'],'integration_settings_updated',None,{'fields':changed})
        return {'saved':changed}

@app.post('/api/templates/source')
async def add_source_template(req: Request, file: UploadFile=File()):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin')
        name=Path(file.filename or '').name
        if not name.lower().endswith('.docx') or not name or len(name)>180: raise HTTPException(400,'A named DOCX is required')
        data=await file.read(10_000_001)
        if len(data)>10_000_000 or not data.startswith(b'PK'): raise HTTPException(400,'Invalid or oversized DOCX')
        from zipfile import ZipFile, BadZipFile
        try:
            with ZipFile(io.BytesIO(data)) as package:
                if 'word/document.xml' not in package.namelist(): raise ValueError()
        except (BadZipFile,ValueError): raise HTTPException(400,'Unreadable DOCX')
        path=TEMPLATES/name
        if path.exists(): raise HTTPException(409,'Template name exists; upload a versioned filename')
        path.write_bytes(data)
        audit(c,u['id'],'template_added',None,{'name':name,'sha256':hashlib.sha256(data).hexdigest()})
        return {'name':name}

@app.get('/api/users')
def users(req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin')
        return [dict(x) for x in c.execute('SELECT id,email,name,role,project,active FROM users ORDER BY id')]

@app.post('/api/users')
def add_user(req: Request,email: str=Form(),name: str=Form(),role: str=Form(),password: str=Form(),project: str=Form('')):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin')
        if role not in ('super_admin','hr_manager','hr_executive','project_management','auditor_legal') or len(password)<12:
            raise HTTPException(400,'Invalid role or password shorter than 12 characters')
        if role=='project_management' and not project: raise HTTPException(400,'Project scope required')
        try:
            cur=c.execute('INSERT INTO users(email,name,role,project,password) VALUES(?,?,?,?,?)',(email.strip().lower(),name.strip(),role,project.strip(),pw_hash(password)))
        except sqlite3.IntegrityError: raise HTTPException(409,'Email already exists')
        audit(c,u['id'],'user_created',None,{'new_user_id':cur.lastrowid,'role':role})
        return {'id':cur.lastrowid}

@app.post('/api/me/password')
def change_password(req: Request,current_password: str=Form(),new_password: str=Form()):
    with db() as c:
        u=current(req,c)
        if not verify_pw(current_password,u['password']): raise HTTPException(403,'Current password is incorrect')
        if len(new_password)<12 or new_password==current_password: raise HTTPException(400,'Use a new password with at least 12 characters')
        c.execute('UPDATE users SET password=? WHERE id=?',(pw_hash(new_password),u['id']))
        audit(c,u['id'],'password_changed')
        return {'changed':True}

@app.post('/api/users/{id}/deactivate')
def deactivate_user(id: int,req: Request):
    with db() as c:
        u=current(req,c);authorize(u,'super_admin')
        target=c.execute('SELECT * FROM users WHERE id=?',(id,)).fetchone()
        if not target: raise HTTPException(404,'User not found')
        if id==u['id']: raise HTTPException(409,'Cannot deactivate your own account')
        if target['role']=='super_admin' and c.execute("SELECT count(*) FROM users WHERE role='super_admin' AND active=1").fetchone()[0]<=1:
            raise HTTPException(409,'At least one active administrator is required')
        c.execute('UPDATE users SET active=0 WHERE id=?',(id,))
        audit(c,u['id'],'user_deactivated',None,{'user_id':id})
        return {'active':False}

if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=8000)
