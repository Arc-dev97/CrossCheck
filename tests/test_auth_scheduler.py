import json,time,sqlite3
from contextlib import closing
from fastapi.testclient import TestClient
from fastapi import HTTPException
import test_api
import unittest
import server
from app.auth import owner_context

class AuthSchedulerTests(unittest.TestCase):
    upload=test_api.ApiTests.upload
    preview=test_api.ApiTests.preview
    tearDown=test_api.ApiTests.tearDown
    def setUp(self):
        test_api.ApiTests.setUp(self)
        self.bclient=TestClient(server.app)
        self.bclient.cookies.set('reconcile_session',server.issue_session({'id':'test-user-b','email':'b@example.test','name':'QA B'}))
    def test_visitors_share_demo_workspace_without_sign_in(self):
        demo=server.demo_user['id']
        anonymous=TestClient(server.app)
        home=anonymous.get('/');self.assertEqual(home.status_code,200);self.assertNotIn('Continue with Google',home.text)
        me=anonymous.get('/api/auth/me').json();self.assertTrue(me['authenticated']);self.assertTrue(me['shared_demo']);self.assertEqual(me['user']['id'],demo)
        for path in ['/api/datasets','/api/recipes','/api/runs','/api/jobs','/api/events']:
            self.assertEqual(anonymous.get(path).status_code,200,path)
        # Two visitors see the same workspace.
        dataset=anonymous.post('/api/datasets',json={'name':'shared.csv','text':'id\n1\n'}).json()
        self.assertEqual(TestClient(server.app).get('/api/datasets/'+dataset['id']).status_code,200)
        # MCP still requires an OAuth bearer token, even for browser visitors.
        self.assertEqual(anonymous.get('/mcp/').status_code,401)
        anonymous.cookies.set('reconcile_session','forged')
        self.assertEqual(anonymous.get('/api/auth/me').json()['user']['id'],demo)
        # Old sign-in links go straight to the app.
        self.assertEqual(anonymous.get('/auth/google?next=/oauth/consent?request_id=x',follow_redirects=False).headers['location'],'/oauth/consent?request_id=x')
        self.assertEqual(anonymous.get('/auth/google?next=//evil.example',follow_redirects=False).headers['location'],'/')
        self.assertEqual(self.client.get('/api/auth/me').json()['user']['id'],'test-user-a')
        self.client.post('/auth/logout',follow_redirects=False)
        self.assertEqual(self.client.get('/api/auth/me').json()['user']['id'],demo)
    def test_owner_isolation(self):
        self.assertEqual(self.bclient.get('/api/datasets').json(),[])
        self.assertEqual(self.bclient.get('/api/datasets/'+self.a).status_code,404)
        p=self.preview();run=self.client.post('/api/runs',json={'preview_id':p['preview_id']}).json()
        self.assertEqual(self.bclient.get('/api/runs/'+run['id']).status_code,404)
        self.assertEqual(self.bclient.get('/api/runs/'+run['id']+'/export').status_code,404)
        self.assertEqual(self.bclient.post('/api/runs',json={'preview_id':p['preview_id']}).status_code,404)
        self.assertEqual(self.bclient.get('/api/runs').json(),[])
    def job(self,enabled=True,recipe=None):
        rid=self.client.post('/api/recipes',json={'name':'Recipe','recipe':recipe or self.recipe}).json()['id']
        payload={'name':'Daily QA check','left_id':self.a,'right_id':self.b,'recipe_id':rid,'interval_seconds':15,'enabled':enabled}
        response=self.client.post('/api/jobs',json=payload)
        self.assertEqual(response.status_code,200,response.text)
        return response.json(),payload
    def test_demo_jobs_turn_off_after_15_minutes(self):
        job,_=self.job()
        start=time.time();self.assertAlmostEqual(job['auto_pause_at'],start+900,delta=5)
        server.scheduler.tick(start+20)
        self.assertTrue(self.client.get('/api/jobs').json()[0]['enabled'])
        server.scheduler.tick(start+901)
        paused=self.client.get('/api/jobs').json()[0]
        self.assertFalse(paused['enabled']);self.assertEqual(paused['state'],'paused');self.assertTrue(paused['auto_paused'])
        runs=len(self.client.get('/api/runs').json());server.scheduler.tick(start+2000)
        self.assertEqual(len(self.client.get('/api/runs').json()),runs)
        resumed=self.client.post('/api/jobs/'+job['id']+'/enabled',json={'enabled':True}).json()
        self.assertTrue(resumed['enabled']);self.assertFalse(resumed['auto_paused']);self.assertGreater(resumed['auto_pause_at'],time.time()+800)
        self.assertIsNone(self.client.post('/api/jobs/'+job['id']+'/enabled',json={'enabled':False}).json()['auto_pause_at'])
    def test_jobs_enabled_before_the_cap_get_a_window(self):
        job,_=self.job()
        with closing(sqlite3.connect(server.DB)) as db,db:
            data=json.loads(db.execute('SELECT payload FROM records WHERE id=?',(job['id'],)).fetchone()[0]);data.pop('auto_pause_at')
            db.execute('UPDATE records SET payload=? WHERE id=?',(json.dumps(data),job['id']))
        now=time.time();server.scheduler.tick(now)
        self.assertAlmostEqual(self.client.get('/api/jobs').json()[0]['auto_pause_at'],now+900,delta=5)
    def test_scheduled_job_lifecycle(self):
        job,payload=self.job(enabled=False)
        self.assertEqual(self.bclient.get('/api/jobs').json(),[])
        self.assertEqual(self.bclient.post('/api/jobs/'+job['id']+'/run').status_code,404)
        self.assertEqual(self.bclient.post('/api/jobs',json=payload).status_code,404)
        run=self.client.post('/api/jobs/'+job['id']+'/run').json()
        self.assertEqual(run['last_status'],'completed_with_discrepancies')
        self.assertEqual(run['state'],'paused')
        events=self.client.get('/api/events').json()
        self.assertEqual(events[0]['delivery_status'],'not_connected')
        self.assertEqual(self.bclient.get('/api/events').json(),[])
        self.client.post('/api/jobs/'+job['id']+'/enabled',json={'enabled':True})
        with closing(sqlite3.connect(server.DB)) as db,db:
            data=json.loads(db.execute('SELECT payload FROM records WHERE id=?',(job['id'],)).fetchone()[0]);data['next_run_at']=0
            db.execute('UPDATE records SET payload=? WHERE id=?',(json.dumps(data),job['id']))
        server.scheduler.tick()
        self.assertEqual(len(self.client.get('/api/events').json()),2)
        server.scheduler.tick()
        self.assertEqual(len(self.client.get('/api/events').json()),2)
        self.client.post('/api/jobs/'+job['id']+'/enabled',json={'enabled':False})
        self.assertEqual(self.client.get('/api/jobs').json()[0]['state'],'paused')
    def test_failure_and_lease(self):
        # Reference exists but column mapping is incompatible: job emits a real failure.
        recipe=self.recipe|{'left_key':'missing_column'}
        job,payload=self.job(enabled=False,recipe=recipe)
        result=self.client.post('/api/jobs/'+job['id']+'/run').json()
        self.assertEqual(result['last_status'],'failed')
        self.assertIn('matching column',result['last_error'])
        self.assertIsNone(result['last_run_id'])
        with closing(sqlite3.connect(server.DB)) as db,db:
            data=json.loads(db.execute('SELECT payload FROM records WHERE id=?',(job['id'],)).fetchone()[0]);data['lease_until']=time.time()+100
            db.execute('UPDATE records SET payload=? WHERE id=?',(json.dumps(data),job['id']))
        self.assertEqual(self.client.post('/api/jobs/'+job['id']+'/run').status_code,409)
        self.assertEqual(self.client.put('/api/jobs/'+job['id'],json=payload).status_code,409)
    def test_interval_and_expired_session(self):
        job,payload=self.job()
        for interval in [0,1,14,604801]:
            self.assertEqual(self.client.post('/api/jobs',json=payload|{'interval_seconds':interval}).status_code,422)
        with closing(sqlite3.connect(server.DB)) as db,db:db.execute('UPDATE sessions SET expires=0 WHERE user_id=?',('test-user-a',))
        # An expired QA session falls back to the shared demo workspace, never to the old owner.
        self.assertNotIn(job['id'],[j['id'] for j in self.client.get('/api/jobs').json()])
