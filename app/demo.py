"""Seeds the shared demo workspace with the live Supabase demo tables.

Every visitor works in one workspace, so it must always contain a SELECT-only
connection to reconcile_demo, the two live table sources and the expense recipe.
Credentials come from CROSSCHECK_DEMO_SOURCE_URL (a postgresql:// URL for the
read-only role). Without it, an existing saved reconcile_demo connection is copied,
still encrypted, from another workspace. Seeding runs at startup in the background
and again whenever the demo workspace is found without sources.
"""
import json, logging, os, threading, uuid
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit
from app.auth import owner_context

log=logging.getLogger(__name__)
SCHEMA='reconcile_demo'
CONNECTION_NAME='Live demo tables (Supabase)'
SOURCES=[('employee_expenses','Live employee expense claims'),('uploaded_invoices','Live uploaded invoices')]
RECIPE_NAME='Live employee expense audit'

def install_demo(b):
    lock=threading.Lock()
    def kinds(owner):
        with closing(b.storage.connect(b.DB)) as db:
            return {kind:[json.loads(r[0]) for r in db.execute('SELECT payload FROM records WHERE kind=? AND owner=?',(kind,owner)).fetchall()] for kind in ('connection','source','recipe')}
    def connection_from_url(url):
        from app.sources import ConnectionInput
        parts=urlsplit(url)
        return ConnectionInput(name=CONNECTION_NAME,host=parts.hostname or '',port=parts.port or 5432,database=(parts.path or '/postgres').lstrip('/') or 'postgres',username=unquote(parts.username or ''),password=unquote(parts.password or ''),schema_name=SCHEMA)
    def copy_existing_connection(owner):
        # Same APP_SECRET_KEY, so the encrypted credentials stay valid; nothing is decrypted here.
        with closing(b.storage.connect(b.DB)) as db:
            rows=db.execute("SELECT payload FROM records WHERE kind='connection' AND owner<>? ORDER BY rowid DESC",(owner,)).fetchall()
        for (text,) in rows:
            found=json.loads(text)
            if found.get('schema_name')!=SCHEMA:continue
            obj={k:v for k,v in found.items() if k not in ('id','created_at')}|{'name':CONNECTION_NAME,'id':uuid.uuid4().hex,'created_at':datetime.now(timezone.utc).isoformat()}
            with closing(b.storage.connect(b.DB)) as db,db:db.execute('INSERT INTO records (id,kind,payload,owner) VALUES (?,?,?,?)',(obj['id'],'connection',json.dumps(obj),owner))
            return obj
        return None
    def ensure():
        """Create whatever the demo workspace is missing. Returns a short status string."""
        if not lock.acquire(blocking=False):return 'busy'
        owner=b.demo_user['id'];token=owner_context.set(owner)
        try:
            have=kinds(owner)
            if not any(r['name']==RECIPE_NAME for r in have['recipe']):
                b.save('recipe',{'name':RECIPE_NAME,'recipe':json.loads((b.ROOT/'demo/expense_recipe.json').read_text())})
            connection=next((c for c in have['connection'] if c.get('schema_name')==SCHEMA),None)
            if not connection:
                url=os.getenv('CROSSCHECK_DEMO_SOURCE_URL','').strip()
                if url:connection=b.sources.create_connection(connection_from_url(url))
                else:connection=copy_existing_connection(owner)
                if not connection:return 'no_credentials'
            tables={s['table'] for s in have['source'] if s.get('connection_id')==connection['id']}
            from app.sources import SourceInput
            for table,label in SOURCES:
                if table not in tables:b.sources.create_source(SourceInput(name=label,connection_id=connection['id'],table=table))
            return 'ready'
        except Exception as exc:
            log.warning('Demo workspace seeding failed: %s',type(exc).__name__)
            return 'failed'
        finally:
            owner_context.reset(token);lock.release()
    def ensure_in_background():threading.Thread(target=ensure,name='demo-seed',daemon=True).start()
    b.ensure_demo_workspace=ensure
    return ensure_in_background
