import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('APP_SECRET','test-only-secret-with-more-than-24-characters')
os.environ.setdefault('ADMIN_EMAIL','admin@test.invalid')
os.environ.setdefault('ADMIN_PASSWORD','test-password-123')
os.environ.setdefault('DEMO_MODE','true')

from fastapi.testclient import TestClient
import app
from sap_adapter import fetch_employees


class FakeResponse:
    def __init__(self, payload):
        self.data=json.dumps(payload).encode()
        self.headers={'Content-Length':str(len(self.data))}
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def read(self,n): return self.data[:n]


class FakeSMTP:
    messages=[]
    def __init__(self,*args,**kwargs): pass
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def starttls(self): pass
    def login(self,*args): pass
    def send_message(self,msg): self.messages.append(msg)


class FailingSMTP(FakeSMTP):
    def send_message(self,msg): raise OSError('synthetic transport failure')


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        FakeSMTP.messages=[]
        self.tmp=tempfile.TemporaryDirectory()
        self.old_db,self.old_files=app.DB,app.FILES
        app.DB=Path(self.tmp.name)/'archive.db'
        app.FILES=Path(self.tmp.name)/'files';app.FILES.mkdir()
        app.init()
        self.client=TestClient(app.app)
        self.assertEqual(self.client.post('/api/login',data={'email':os.environ['ADMIN_EMAIL'],'password':os.environ['ADMIN_PASSWORD']}).status_code,200)

    def tearDown(self):
        app.DB,app.FILES=self.old_db,self.old_files
        self.tmp.cleanup()

    def test_pdf_issuance_attachment_and_email(self):
        from reportlab.pdfgen.canvas import Canvas
        buffer=io.BytesIO();page=Canvas(buffer);page.drawString(50,750,'Synthetic test letter');page.save();pdf=buffer.getvalue()
        r=self.client.post('/api/documents/pdf',data={'employee_id':'DEMO001','type':'warning','subject':'Test warning'},files={'file':('letter.pdf',pdf,'application/pdf')})
        self.assertEqual(r.status_code,200,r.text)
        id=r.json()['id']
        self.assertEqual(self.client.get(f'/api/documents/{id}/preview').content,pdf)
        r=self.client.post(f'/api/documents/{id}/attachments',files={'file':('proof.pdf',pdf,'application/pdf')})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.client.post(f'/api/documents/{id}/approve').status_code,200)
        self.assertEqual(self.client.get(f'/api/documents/{id}/download').content,pdf)
        with patch.dict(os.environ,{'SMTP_HOST':'smtp.test','HR_FROM_EMAIL':'hr@test.invalid'}),patch.object(app.smtplib,'SMTP',FakeSMTP):
            # Sample .invalid addresses must never be sent.
            self.assertEqual(self.client.post(f'/api/documents/{id}/send').status_code,400)
            with app.db() as c:
                c.execute('UPDATE employees SET email=?,manager_email=? WHERE id=?',('person@test.example','manager@test.example','DEMO001'))
                c.execute('UPDATE documents SET recipient=?,cc=? WHERE id=?',('person@test.example','manager@test.example',id))
            self.assertEqual(self.client.post(f'/api/documents/{id}/send').status_code,200)
            self.assertEqual(self.client.post(f'/api/documents/{id}/send').status_code,409)
        self.assertEqual(len(FakeSMTP.messages),1)
        with app.db() as c:
            c.execute('UPDATE employees SET name=?,project=? WHERE id=?',('Changed in SAP','New Project','DEMO001'))
        archived=self.client.get('/api/documents').json()[0]
        self.assertEqual(archived['employee_name'],'Amina Rahman')
        self.assertEqual(archived['project'],'North Site')
        self.assertEqual(self.client.get('/api/audit/verify').json(),{'valid':True})

    def test_smtp_failure_is_recorded(self):
        r=self.client.post('/api/documents',data={'employee_id':'DEMO002','type':'other','subject':'Synthetic','body':'Test only'})
        id=r.json()['id']
        detail=self.client.get(f'/api/documents/{id}/detail')
        self.assertEqual(detail.status_code,200)
        self.assertEqual(detail.json()['body'],'Test only')
        preview=self.client.get(f'/api/documents/{id}/preview')
        self.assertEqual(preview.status_code,200)
        self.assertTrue(preview.content.startswith(b'%PDF'))
        draft_hash=self.client.get('/api/documents').json()[0]['sha256']
        self.assertEqual(self.client.post(f'/api/documents/{id}/approve').status_code,200)
        self.assertEqual(self.client.get('/api/documents').json()[0]['sha256'],draft_hash)
        with app.db() as c:
            c.execute('UPDATE documents SET recipient=?,cc=? WHERE id=?',('employee@test.example','manager@test.example',id))
        with patch.dict(os.environ,{'SMTP_HOST':'smtp.test','HR_FROM_EMAIL':'hr@test.example'}),patch.object(app.smtplib,'SMTP',FailingSMTP):
            self.assertEqual(self.client.post(f'/api/documents/{id}/send').status_code,502)
        self.assertEqual(self.client.get('/api/documents').json()[0]['status'],'failed')
        self.assertTrue(self.client.get('/api/audit/verify').json()['valid'])

    def test_sap_odata_paging(self):
        mapping={k:k for k in ('id','name','designation','department','project','status','email','manager_name','manager_email')}
        row={'id':'1','name':'Test','designation':'Engineer','department':'HR','project':'P','status':'Active','email':'e@example.com','manager_name':'M','manager_email':'m@example.com'}
        calls=[]
        def opener(req,timeout):
            calls.append(req.full_url)
            if len(calls)==1: return FakeResponse({'d':{'results':[row],'__next':'https://sap.example.com/sap/opu/odata/sap/ZHR_SRV/EmployeeSet?$skiptoken=next'}})
            return FakeResponse({'d':{'results':[]}})
        with patch.dict(os.environ,{'SAP_ODATA_SERVICE_ROOT':'https://sap.example.com/sap/opu/odata/sap/ZHR_SRV/','SAP_ODATA_ENTITY_SET':'EmployeeSet','SAP_ODATA_FIELD_MAP':json.dumps(mapping),'SAP_AUTH_MODE':'bearer','SAP_API_TOKEN':'test'}):
            self.assertEqual(fetch_employees(opener),[row])
            self.assertEqual(len(calls),2)

    def test_signed_delivery_event_and_report(self):
        import hashlib,hmac
        with app.db() as c:
            c.execute('INSERT INTO documents(ref,employee_id,type,subject,body,status,origin,created_by,created_at,sent_at) VALUES(?,?,?,?,?,?,?,?,?,?)',('HR-TEST','DEMO001','warning','Test','','sent','approved_pdf',1,app.now(),app.now()))
        payload=json.dumps({'reference':'HR-TEST','status':'delivered','event_id':'evt-1'}).encode()
        key='event-secret-longer-than-24-characters'
        sig=hmac.new(key.encode(),payload,hashlib.sha256).hexdigest()
        with patch.dict(os.environ,{'EMAIL_EVENT_SECRET':key}):
            self.assertEqual(self.client.post('/api/email-events',content=payload,headers={'X-HR-Signature':'bad'}).status_code,401)
            r=self.client.post('/api/email-events',content=payload,headers={'X-HR-Signature':sig})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.client.get('/api/reports/correspondence.csv').status_code,200)
        self.assertTrue(self.client.get('/api/audit/verify').json()['valid'])

    def test_historical_upload_is_not_sent_and_project_scope_uses_snapshot(self):
        from reportlab.pdfgen.canvas import Canvas
        buffer=io.BytesIO();page=Canvas(buffer);page.drawString(50,750,'Historical test');page.save()
        r=self.client.post('/api/upload',data={'employee_id':'DEMO001','type':'warning'},files={'file':('old-letter.pdf',buffer.getvalue(),'application/pdf')})
        self.assertEqual(r.status_code,200,r.text)
        id=r.json()['id']
        self.assertEqual(self.client.post(f'/api/documents/{id}/send').status_code,409)
        self.client.post('/api/users',data={'email':'project@test.invalid','name':'Project viewer','role':'project_management','project':'North Site','password':'project-password-123'})
        viewer=TestClient(app.app)
        self.assertEqual(viewer.post('/api/login',data={'email':'project@test.invalid','password':'project-password-123'}).status_code,200)
        self.assertEqual(len(viewer.get('/api/documents').json()),1)
        with app.db() as c: c.execute('UPDATE employees SET project=? WHERE id=?',('Changed Site','DEMO001'))
        self.assertEqual(len(viewer.get('/api/documents').json()),1)
        self.assertEqual(viewer.get(f'/api/documents/{id}/download').status_code,200)
        self.assertEqual(len(viewer.get('/api/employees').json()),0)
        self.assertTrue(self.client.get('/api/audit/verify').json()['valid'])

    def test_password_change_invalidates_session(self):
        r=self.client.post('/api/me/password',data={'current_password':os.environ['ADMIN_PASSWORD'],'new_password':'new-password-456'})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.client.get('/api/me').status_code,401)
        self.assertEqual(self.client.post('/api/login',data={'email':os.environ['ADMIN_EMAIL'],'password':'new-password-456'}).status_code,200)

    def test_https_browser_origin_behind_proxy(self):
        with patch.dict(os.environ,{'COOKIE_SECURE':'true'}):
            browser=TestClient(app.app,base_url='https://hr.example.test')
            headers={'Origin':'https://hr.example.test'}
            r=browser.post('/api/login',data={'email':os.environ['ADMIN_EMAIL'],'password':os.environ['ADMIN_PASSWORD']},headers=headers)
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(browser.get('/api/me').status_code,200)
            self.assertEqual(browser.post('/api/logout',headers={'Origin':'https://other.example.test'}).status_code,403)

    def test_admin_settings_are_masked_and_encrypted(self):
        values={'SAP_ODATA_SERVICE_ROOT':'https://sap.example.com/sap/opu/odata/sap/ZHR_SRV/','SAP_ODATA_ENTITY_SET':'EmployeeSet','SAP_ODATA_FIELD_MAP':json.dumps({k:k for k in ('id','name','designation','department','project','status','email','manager_name','manager_email')}),'SAP_AUTH_MODE':'bearer','SAP_API_TOKEN':'synthetic-private-token'}
        r=self.client.post('/api/settings',json=values)
        self.assertEqual(r.status_code,200,r.text)
        visible=self.client.get('/api/settings').json()
        self.assertEqual(visible['SAP_API_TOKEN'],{'configured':True})
        with app.db() as c:
            raw=c.execute('SELECT value FROM integration_settings WHERE key=?',('SAP_API_TOKEN',)).fetchone()[0]
            self.assertNotIn('synthetic-private-token',raw)
            self.assertEqual(app.settings(c)['SAP_API_TOKEN'],'synthetic-private-token')
        self.assertTrue(self.client.get('/api/audit/verify').json()['valid'])

    def test_complete_synthetic_issuance_from_sap_to_delivery(self):
        import hashlib,hmac
        employee={'id':'SAP-TEST-7','name':'Synthetic Employee','designation':'Engineer','department':'Operations','project':'Test Site','status':'Active','email':'employee@example.test','manager_name':'Test Manager','manager_email':'manager@example.test'}
        mapping={k:k for k in employee}
        settings={'SAP_ODATA_SERVICE_ROOT':'https://sap.example.test/sap/opu/odata/sap/ZHR_SRV/','SAP_ODATA_ENTITY_SET':'EmployeeSet','SAP_ODATA_FIELD_MAP':json.dumps(mapping),'SAP_AUTH_MODE':'bearer','SAP_API_TOKEN':'synthetic-token','SMTP_HOST':'smtp.example.test','SMTP_PORT':'587','SMTP_USER':'hr-user','SMTP_PASSWORD':'synthetic-mail-password','SMTP_STARTTLS':'true','HR_FROM_EMAIL':'hr@example.test','EMAIL_EVENT_SECRET':'synthetic-event-secret-over-24-characters'}
        self.assertEqual(self.client.post('/api/settings',json=settings).status_code,200)
        with patch.object(app,'fetch_employees',return_value=[employee]) as fetch:
            r=self.client.post('/api/sap/sync')
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.json()['synchronized'],1)
            self.assertEqual(fetch.call_args.kwargs['config']['SAP_API_TOKEN'],'synthetic-token')
        r=self.client.post('/api/documents',data={'employee_id':employee['id'],'type':'warning','subject':'Synthetic warning','body':'Test correspondence only.'})
        self.assertEqual(r.status_code,200,r.text)
        doc=r.json();id=doc['id']
        self.assertEqual(self.client.post(f'/api/documents/{id}/approve').status_code,200)
        with patch.object(app.smtplib,'SMTP',FakeSMTP):
            r=self.client.post(f'/api/documents/{id}/send')
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(len(FakeSMTP.messages),1)
        msg=FakeSMTP.messages[0]
        self.assertEqual(msg['To'],employee['email'])
        self.assertEqual(msg['Cc'],employee['manager_email'])
        self.assertEqual(msg['From'],'hr@example.test')
        self.assertEqual(len(list(msg.iter_attachments())),1)
        event=json.dumps({'reference':doc['ref'],'status':'delivered','event_id':'test-event'}).encode()
        signature=hmac.new(settings['EMAIL_EVENT_SECRET'].encode(),event,hashlib.sha256).hexdigest()
        self.assertEqual(self.client.post('/api/email-events',content=event,headers={'X-HR-Signature':signature}).status_code,200)
        archived=self.client.get('/api/documents').json()[0]
        self.assertEqual(archived['status'],'delivered')
        pdf=self.client.get(f'/api/documents/{id}/download')
        self.assertEqual(pdf.status_code,200)
        self.assertEqual(hashlib.sha256(pdf.content).hexdigest(),archived['sha256'])
        self.assertIn(doc['ref'],self.client.get('/api/reports/correspondence.csv').text)
        self.assertTrue(self.client.get('/api/audit/verify').json()['valid'])

    def test_archive_integrity_and_audit_write_protection(self):
        r=self.client.post('/api/documents',data={'employee_id':'DEMO001','type':'other','subject':'Integrity check','body':'Synthetic text'})
        id=r.json()['id']
        self.assertEqual(self.client.post(f'/api/documents/{id}/approve').status_code,200)
        with app.db() as c:
            path=Path(c.execute('SELECT pdf_path FROM documents WHERE id=?',(id,)).fetchone()[0])
            audit_id=c.execute('SELECT id FROM audit ORDER BY id LIMIT 1').fetchone()[0]
        path.write_bytes(path.read_bytes()+b'changed')
        self.assertEqual(self.client.get(f'/api/documents/{id}/download').status_code,409)
        with self.assertRaises(Exception):
            with app.db() as c: c.execute('DELETE FROM audit WHERE id=?',(audit_id,))


if __name__=='__main__': unittest.main()
