from contextlib import closing
import tempfile, unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient
import server
from app import storage

class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.old=server.DB;server.DB=Path(self.temp.name)/'test.sqlite'
        with closing(server.sqlite3.connect(server.DB)) as db,db:
            db.execute('CREATE TABLE users(id TEXT PRIMARY KEY,email TEXT,name TEXT)')
            db.execute('CREATE TABLE sessions(token_hash TEXT PRIMARY KEY,user_id TEXT,expires REAL)')
        self.client=TestClient(server.app)
    def tearDown(self):server.DB=self.old;self.temp.cleanup()
    def down(self,*args,**kwargs):raise storage.DatabaseUnavailable('connection refused')
    def test_healthz_reports_database(self):
        r=self.client.get('/healthz');self.assertEqual(r.status_code,200);self.assertEqual(r.json(),{'ok':True,'database':'ok'})
        self.assertEqual(self.client.head('/healthz').status_code,200)
        with mock.patch.object(storage,'connect',self.down):
            r=self.client.get('/healthz')
        self.assertEqual(r.status_code,503);self.assertFalse(r.json()['ok'])
    def test_signed_in_visitor_gets_503_not_500_when_database_is_down(self):
        self.client.cookies.set('reconcile_session','stale-token')
        with mock.patch.object(storage,'connect',self.down):
            page=self.client.get('/',headers={'accept':'text/html'})
            api=self.client.get('/api/runs')
        self.assertEqual(page.status_code,503);self.assertIn('waking up',page.text);self.assertEqual(page.headers['retry-after'],'30')
        self.assertEqual(api.status_code,503);self.assertIn('temporarily unavailable',api.json()['error'])
    def test_route_level_database_error_is_503(self):
        self.client.cookies.set('reconcile_session',server.issue_session({'id':'u','email':'u@example.test','name':'U'}))
        real=storage.connect;calls={'n':0}
        def flaky(*a,**k):
            calls['n']+=1
            if calls['n']>1:raise storage.DatabaseUnavailable('pool timeout')
            return real(*a,**k)
        with mock.patch.object(storage,'connect',flaky):r=self.client.get('/api/runs')
        self.assertEqual(r.status_code,503)

if __name__=='__main__':unittest.main()
