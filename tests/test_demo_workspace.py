import json,os,unittest
from contextlib import closing,contextmanager
from unittest.mock import patch
from fastapi.testclient import TestClient
import test_api,server
from test_live_sources import FixtureCursor

class DemoWorkspaceTests(unittest.TestCase):
    tearDown=test_api.ApiTests.tearDown
    upload=test_api.ApiTests.upload
    def setUp(self):
        test_api.ApiTests.setUp(self)
        cols=[('row_id','bigint'),('expense_id','text'),('claimed_amount','numeric')]
        self.fixture={'schema':{'employee_expenses':cols,'uploaded_invoices':cols,'unrelated':cols}}
        @contextmanager
        def session(connection):yield FixtureCursor(self.fixture)
        self.mock=patch.object(server.sources,'session',session);self.mock.start();self.addCleanup(self.mock.stop)
        self.visitor=TestClient(server.app)
    def sources(self):return {s['table'] for s in self.visitor.get('/api/sources').json()}
    def test_copies_existing_demo_connection_and_registers_live_tables(self):
        # The owner's original connection (another workspace) is reused, still encrypted.
        self.client.post('/api/connections',json={'name':'Original','host':'aws-1-test.pooler.supabase.com','username':'reader.ref','password':'not-a-real-password'})
        with patch.dict(os.environ,{'CROSSCHECK_DEMO_SOURCE_URL':''}):
            self.assertEqual(self.sources(),{'employee_expenses','uploaded_invoices'})
        connections=self.visitor.get('/api/connections').json()
        self.assertEqual([c['name'] for c in connections],['Live demo tables (Supabase)'])
        self.assertNotIn('credentials',connections[0])
        self.assertEqual([r['name'] for r in self.visitor.get('/api/recipes').json()],['Live employee expense audit'])
        self.assertEqual(server.ensure_demo_workspace(),'ready')
        self.assertEqual(len(self.visitor.get('/api/sources').json()),2)  # idempotent
    def test_uses_configured_reader_url(self):
        url='postgresql://reader.ref:p%40ss@aws-1-test.pooler.supabase.com:5432/postgres'
        with patch.dict(os.environ,{'CROSSCHECK_DEMO_SOURCE_URL':url}):
            self.assertEqual(self.sources(),{'employee_expenses','uploaded_invoices'})
        connection=self.visitor.get('/api/connections').json()[0]
        with closing(server.storage.connect(server.DB)) as db:payload=json.loads(db.execute('SELECT payload FROM records WHERE id=?',(connection['id'],)).fetchone()[0])
        stored=server.sources.decrypt(payload['credentials'])
        self.assertEqual((stored['user'],stored['password'],stored['host']),('reader.ref','p@ss','aws-1-test.pooler.supabase.com'))
    def test_without_credentials_stays_empty(self):
        with patch.dict(os.environ,{'CROSSCHECK_DEMO_SOURCE_URL':''}):
            self.assertEqual(self.visitor.get('/api/sources').json(),[])
            self.assertEqual(server.ensure_demo_workspace(),'no_credentials')

if __name__=='__main__':unittest.main()
