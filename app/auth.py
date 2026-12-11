"""Shared demo access: every browser visitor works in one demo workspace, with no sign-in.

Google sign-in was removed so every visitor gets the same experience with the live
demo tables. Server-side sessions remain only for test and QA tooling, and existing
ones are cleared at startup. MCP clients still authorize through OAuth; consent is
granted for the shared demo workspace.
"""
import hashlib, os, secrets, time
from contextvars import ContextVar
from contextlib import closing
from pathlib import Path
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware
from dotenv import load_dotenv

owner_context=ContextVar('reconcile_owner',default=None)
DEMO_USER={'id':os.getenv('CROSSCHECK_DEMO_OWNER','shared-demo-workspace'),'email':'Shared demo workspace','name':'Demo visitor'}
def require_owner():
    owner=owner_context.get()
    if not owner: raise HTTPException(401,'Sign in to access your workspace.')
    return owner

def install_auth(app,b):
    load_dotenv(b.ROOT/'.env')
    base=(os.getenv('APP_BASE_URL') or os.getenv('RENDER_EXTERNAL_URL') or 'http://localhost:8000').rstrip('/')
    secure=base.startswith('https://')
    key_path=b.DATA/'session-signing.key'
    material=os.getenv('APP_SECRET_KEY','')
    if material and len(material)<32:raise RuntimeError('APP_SECRET_KEY must have at least 32 characters.')
    if not material:
        if not key_path.exists():key_path.write_text(secrets.token_urlsafe(48))
        material=key_path.read_text().strip()
    b.secret_material=material.encode()
    app.add_middleware(SessionMiddleware,secret_key=material,session_cookie='oidc_flow',max_age=600,same_site='lax',https_only=secure)
    with closing(b.storage.connect(b.DB)) as db,db:
        db.execute('CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT NOT NULL, name TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires DOUBLE PRECISION NOT NULL)')
        # Old Google sessions would keep a visitor in a private workspace; everyone now shares the demo.
        db.execute('DELETE FROM sessions')
        db.execute('INSERT INTO users(id,email,name) VALUES (?,?,?) ON CONFLICT(id) DO NOTHING',(DEMO_USER['id'],DEMO_USER['email'],DEMO_USER['name']))
    b.demo_user=DEMO_USER;b.base_url=base
    b.public_base_url=(os.getenv('PUBLIC_BASE_URL') or base).rstrip('/')
    def issue_session(user):
        token=secrets.token_urlsafe(40)
        with closing(b.storage.connect(b.DB)) as db,db:
            db.execute('INSERT INTO users(id,email,name) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET email=excluded.email,name=excluded.name',(user['id'],user['email'],user['name']))
            db.execute('INSERT INTO sessions VALUES (?,?,?)',(hashlib.sha256(token.encode()).hexdigest(),user['id'],time.time()+7*86400))
        return token
    b.issue_session=issue_session
    def resolve_session(token):
        if not token:return None
        with closing(b.storage.connect(b.DB)) as db:
            row=db.execute('SELECT users.id,users.email,users.name FROM sessions JOIN users ON users.id=sessions.user_id WHERE token_hash=? AND expires>?',(hashlib.sha256(token.encode()).hexdigest(),time.time())).fetchone()
        return dict(zip(('id','email','name'),row)) if row else None
    b.resolve_session=resolve_session
    @app.middleware('http')
    async def identity(request,call_next):
        path=request.url.path
        request.state.mcp_token=None
        try:
            if path.startswith('/mcp'):
                # MCP stays behind OAuth bearer tokens; the browser demo identity does not apply.
                user=None
                if request.headers.get('authorization','').lower().startswith('bearer '):
                    access=await b.mcp_oauth.load_access_token(request.headers['authorization'][7:])
                    if access:
                        user={'id':access.subject,'email':'MCP connection','name':'Authorized MCP client'}
                        request.state.mcp_token=access
            else:
                # Test/QA tooling may still issue explicit sessions; every real visitor is the demo user.
                user=resolve_session(request.cookies.get('reconcile_session')) or DEMO_USER
        except b.storage.DatabaseUnavailable:return b.storage.unavailable_response(request)
        request.state.user=user
        token=owner_context.set(user['id'] if user else None)
        try:
            path=request.url.path
            if (path.startswith('/api/') and path!='/api/auth/me') or path.startswith('/mcp') or path in ('/docs','/openapi.json','/redoc'):
                if not user:
                    headers={'WWW-Authenticate':'Bearer resource_metadata="'+b.public_base_url+'/.well-known/oauth-protected-resource/mcp"'} if path.startswith('/mcp') else {}
                    return JSONResponse({'error':'Authentication required.'},status_code=401,headers=headers)
            response=await call_next(request)
            response.headers['Cache-Control']='no-store'
            if request.url.scheme=='https':
                response.raw_headers=[(k,v+b'; Secure' if k.lower()==b'set-cookie' and b'; secure' not in v.lower() else v) for k,v in response.raw_headers]
            return response
        finally:owner_context.reset(token)
    @app.get('/api/auth/me')
    def me(request:Request):
        user=request.state.user
        return {'authenticated':bool(user),'user':user,'shared_demo':bool(user) and user['id']==DEMO_USER['id']}
    def safe_next(request):
        value=request.query_params.get('next','/')
        return value if value.startswith('/') and not value.startswith('//') else '/'
    # Old sign-in links and MCP consent redirects land straight in the shared workspace.
    @app.get('/auth/google')
    def login(request:Request):return RedirectResponse(safe_next(request),status_code=303)
    @app.get('/auth/google/callback')
    def callback():return RedirectResponse('/',status_code=303)
    @app.post('/auth/logout')
    def logout(request:Request):
        origin=request.headers.get('origin')
        if origin and origin not in (base,b.public_base_url):raise HTTPException(403,'Invalid origin')
        token=request.cookies.get('reconcile_session','')
        with closing(b.storage.connect(b.DB)) as db,db:db.execute('DELETE FROM sessions WHERE token_hash=?',(hashlib.sha256(token.encode()).hexdigest(),))
        response=RedirectResponse('/',status_code=303);response.delete_cookie('reconcile_session');return response
