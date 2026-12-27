"""Small authenticated self-hosted judgment service and stateless MCP endpoint."""
import argparse
from collections import defaultdict, deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .model import JudgmentError, canonical
from .shared_learning import match, model_configured, start_worker
from .shared_store import SharedStore
from . import shared_oauth


TOOL_SCHEMAS = {
    'proofpress_evaluate': ('Match personal and explicitly selected shared judgments to a bounded task. Returns advisory guidance and conflict requests; never grants action permission.', {
        'visibility':{'type':'string','enum':['personal','team']},'project':{'type':'string'},'task':{'type':'string'},
        'task_id':{'type':'string'},'facts':{'type':'object'}}, []),
    'proofpress_capture': ('Propose a reusable, low-risk judgment from an observed correction or decision. Include a minimal non-secret evidence excerpt and scope. Team scope must be explicitly authorized.', {
        'visibility':{'type':'string','enum':['personal','team']},'project':{'type':'string'},'statement':{'type':'string'},'rationale':{'type':'string'},
        'task_criteria':{'type':'string'},'decision_key':{'type':'string'},'conditions':{'type':'object'},'limits':{'type':'array','items':{'type':'string'}},
        'source_ref':{'type':'string'},'source_excerpt':{'type':'string'},'category':{'type':'string','enum':['preference','practice','principle','other']},
        'revises':{'type':'string'},'base_digest':{'type':'string'}}, ['statement','source_ref','source_excerpt']),
    'proofpress_observe': ('Record sourced qualitative feedback, outcome, correction or discovery. Use the exact judgment ID when known; do not infer success from silence.', {
        'visibility':{'type':'string','enum':['personal','team']},'project':{'type':'string'},'kind':{'type':'string','enum':['feedback','correction','outcome','discovery','task.completed']},
        'note':{'type':'string'},'source_ref':{'type':'string'},'judgment_id':{'type':'string'},'task_id':{'type':'string'},'event_id':{'type':'string'}}, ['kind','source_ref'])}


def dispatch(store, actor, operation, value):
    if not isinstance(value,dict): raise JudgmentError('Expected a JSON object')
    if operation=='evaluate': return store.evaluate(actor,value,match)
    if operation=='capture': return store.capture(actor,value)
    if operation=='observe': return store.observation(actor,value)
    raise JudgmentError('Unknown operation')


class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self, address, database, secret, secure_cookie):
        super().__init__(address, Handler)
        self.database=database; self.secret=secret; self.secure_cookie=secure_cookie
        self.attempts=defaultdict(deque); self.attempt_lock=threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version='Proofpress'
    sys_version=''
    def log_message(self, format, *args):
        # No request URI, credentials, or evidence in logs.
        return

    def respond(self, status, value=None, *, content_type='application/json; charset=utf-8', cookie=None, headers=None,
                form_callback=None):
        if value is None: body=b''
        elif isinstance(value,bytes): body=value
        else: body=canonical(value).encode()
        self.send_response(status)
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        form_sources="'self'"
        if (form_callback and form_callback not in shared_oauth.GROK_CALLBACKS
                and shared_oauth.allowed_redirect(form_callback)):
            parsed=urlsplit(form_callback)
            form_sources+=' '+parsed.scheme+'://'+parsed.netloc
        self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; form-action "+form_sources+"; frame-ancestors 'none'; base-uri 'none'")
        if cookie is not None: self.send_header('Set-Cookie',cookie)
        for name, value in (headers or {}).items():
            self.send_header(name,value)
        self.end_headers()
        if body: self.wfile.write(body)

    def json_body(self):
        if self.headers.get_content_type()!='application/json': raise JudgmentError('Use application/json')
        try: length=int(self.headers.get('Content-Length','0'))
        except ValueError: raise JudgmentError('Invalid request length') from None
        if not 0<length<=64_000: raise JudgmentError('Invalid request length')
        try: return json.loads(self.rfile.read(length))
        except (UnicodeError,ValueError): raise JudgmentError('Invalid JSON') from None

    def cookie(self, value, age=86400):
        secure='; Secure' if self.server.secure_cookie else ''
        return f'proofpress_session={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{secure}'

    def actor(self, store, kind):
        if kind=='agent':
            auth=self.headers.get('Authorization','')
            secret=auth[7:] if auth.startswith('Bearer ') else ''
        else:
            jar=SimpleCookie()
            try: jar.load(self.headers.get('Cookie',''))
            except Exception: return None
            secret=jar['proofpress_session'].value if 'proofpress_session' in jar else ''
        return store.identity(secret,kind)

    def guard_auth(self):
        key=self.client_address[0]; current=time.monotonic()
        with self.server.attempt_lock:
            queue=self.server.attempts[key]
            while queue and queue[0]<current-300: queue.popleft()
            if len(queue)>=30: raise JudgmentError('Too many authentication attempts; try again later')
            queue.append(current)

    def do_GET(self):
        path=urlsplit(self.path).path
        if path in {'/.well-known/oauth-protected-resource','/.well-known/oauth-protected-resource/mcp',
                    '/.well-known/oauth-authorization-server','/oauth/authorize'}:
            try:
                base=shared_oauth.origin(self.server)
                if path.startswith('/.well-known/'):
                    return self.respond(200,shared_oauth.metadata(base,'protected-resource' in path))
                self.guard_auth()
                store=SharedStore(self.server.database)
                try:
                    store.db.executescript(shared_oauth.SCHEMA)
                    values={k:v[0] for k,v in parse_qs(urlsplit(self.path).query,keep_blank_values=True).items() if len(v)==1}
                    page=shared_oauth.authorize(store,values,base)
                    return self.respond(200,page,content_type='text/html; charset=utf-8',form_callback=values.get('redirect_uri'))
                finally: store.close()
            except (JudgmentError,ValueError):
                return self.respond(400,{'error':'Invalid authorization request'})
        if path=='/': return self.respond(200,files('judgment_layer').joinpath('shared_ui.html').read_bytes(),content_type='text/html; charset=utf-8')
        if path=='/healthz': return self.respond(200,{'ok':True})
        if path=='/readyz':
            try:
                store=SharedStore(self.server.database); store.db.execute('SELECT count(*) FROM revisions').fetchone(); store.close()
                return self.respond(200,{'ok':True,'service':'proofpress-judgment'})
            except Exception: return self.respond(503,{'ok':False})
        if path=='/mcp': return self.respond(405,{'error':'Use JSON-RPC POST for this stateless MCP server'})
        if path=='/v1/profile':
            store=SharedStore(self.server.database)
            try:
                actor=self.actor(store,'agent')
                if not actor: return self.respond(401,{'error':'Authentication required'})
                return self.respond(200,{'name':actor['name'],'label':actor['label'],'team':bool(actor['team'])})
            finally: store.close()
        if path!='/api/dashboard': return self.respond(404,{'error':'Not found'})
        store=SharedStore(self.server.database)
        try:
            actor=self.actor(store,'session')
            if not actor: return self.respond(401,{'error':'Authentication required'})
            return self.respond(200,{'name':actor['name'],'personal_auto':bool(actor['personal_auto']),
                'team_auto':store.setting('team_auto')=='1','model_configured':model_configured(),
                'judgments':store.visible(actor),'requests':store.pending_requests(actor),'activity':store.activity(actor),
                'tokens':store.agent_tokens(actor)})
        finally: store.close()

    def do_POST(self):
        path=urlsplit(self.path).path
        store=SharedStore(self.server.database)
        try:
            if path in {'/oauth/register','/oauth/authorize','/oauth/token'}:
                store.db.executescript(shared_oauth.SCHEMA)
                if path=='/oauth/register':
                    self.guard_auth()
                    return self.respond(201,shared_oauth.register(store,self.json_body()))
                values=shared_oauth.form(self)
                if path=='/oauth/authorize':
                    self.guard_auth()
                    location=shared_oauth.consent(store,values)
                    continuation=shared_oauth.browser_return(location)
                    if continuation is not None:
                        return self.respond(200,continuation,content_type='text/html; charset=utf-8')
                    return self.respond(303,headers={'Location':location})
                try:
                    return self.respond(200,shared_oauth.exchange(store,values,shared_oauth.origin(self.server)))
                except JudgmentError:
                    return self.respond(400,{'error':'invalid_grant'})
            value=self.json_body()
            if path=='/mcp':
                actor=self.actor(store,'agent')
                # Discovery contains no personal data. Authenticate at the only dispatch
                # entry point so optional discovery probes can negotiate without a token.
                if not actor and isinstance(value,dict) and value.get('method')=='tools/call':
                    base=shared_oauth.origin(self.server)
                    return self.respond(401,{'error':'Authentication required'},headers={
                        'WWW-Authenticate':'Bearer resource_metadata="'+base+'/.well-known/oauth-protected-resource/mcp"'})
                return self.mcp(store,actor,value)
            if path.startswith('/v1/'):
                actor=self.actor(store,'agent')
                if not actor: return self.respond(401,{'error':'Authentication required'})
                return self.respond(200,dispatch(store,actor,path[4:],value))
            if not path.startswith('/api/') or self.headers.get('X-Proofpress-UI')!='1':
                return self.respond(403,{'error':'Use the authenticated Proofpress interface'})
            if not isinstance(value,dict): raise JudgmentError('Expected a JSON object')
            operation=path[5:]
            if operation in {'register','login'}:
                self.guard_auth()
                if operation=='register': token=store.register(value.get('name'),value.get('password'),value.get('invite'),self.server.secret)
                else: token=store.login(value.get('name'),value.get('password'))
                return self.respond(200,{'ok':True},cookie=self.cookie(token))
            actor=self.actor(store,'session')
            if not actor: return self.respond(401,{'error':'Authentication required'})
            if operation=='logout':
                store.db.execute('DELETE FROM credentials WHERE hash=?',(actor['hash'],))
                return self.respond(200,{'ok':True},cookie=self.cookie('',0))
            if operation=='policy':
                if type(value.get('personal')) is not bool or type(value.get('team')) is not bool: raise JudgmentError('Invalid policy')
                store.set_policy(actor,value['personal'],value['team']); result={'ok':True}
            elif operation=='token':
                if type(value.get('team')) is not bool: raise JudgmentError('Invalid agent scope')
                result={'token':store.credential(actor['id'],'agent',value.get('label','Agent'),value['team'])}
            elif operation=='revoke-token':
                store.revoke_token(actor,value.get('id')); result={'ok':True}
            elif operation=='invite': result={'invite':store.invite()}
            elif operation=='capture': result=store.capture(actor,value)
            elif operation=='review': result=store.review(actor,value.get('id'),value.get('version'),value.get('digest'),value.get('choice'))
            elif operation=='resolve': result=store.resolve(actor,value.get('id'),value.get('choice'),value.get('digest'))
            else: return self.respond(404,{'error':'Not found'})
            return self.respond(200,result)
        except (JudgmentError,sqlite3.IntegrityError) as exc:
            return self.respond(400,{'error':str(exc) if isinstance(exc,JudgmentError) else 'Invalid or duplicate record'})
        except (TypeError,KeyError,AttributeError): return self.respond(400,{'error':'Invalid request fields'})
        except Exception: return self.respond(500,{'error':'Request could not be completed'})
        finally: store.close()

    def mcp(self, store, actor, value):
        if not isinstance(value,dict) or value.get('jsonrpc')!='2.0' or not isinstance(value.get('method'),str):
            return self.respond(400,{'jsonrpc':'2.0','id':None,'error':{'code':-32600,'message':'Invalid Request'}})
        method=value['method']; rid=value.get('id'); params=value.get('params',{})
        if 'id' not in value:
            return self.respond(202)
        if not isinstance(params,dict): return self.respond(400,{'jsonrpc':'2.0','id':rid,'error':{'code':-32602,'message':'Invalid params'}})
        if method=='initialize':
            offered=params.get('protocolVersion','2025-03-26')
            version=offered if offered in {'2024-11-05','2025-03-26','2025-06-18','2025-11-25'} else '2025-03-26'
            result={'protocolVersion':version,'capabilities':{'tools':{}},'serverInfo':{'name':'Proofpress Judgment','version':'0.1.0'},
                    'instructions':'Before any meaningful engineering, business or design task call proofpress_evaluate with a short non-sensitive task description. Personal guidance is the default across projects. Apply returned judgments within their limits, and check the finished work against them. Use proofpress_capture or proofpress_observe for meaningful corrections and sourced outcomes. Only send bounded non-secret evidence. The shared library supplies advisory guidance.'}
        elif method=='ping': result={}
        elif method=='resources/list': result={'resources':[]}
        elif method=='resources/templates/list': result={'resourceTemplates':[]}
        elif method=='prompts/list': result={'prompts':[]}
        elif method=='tools/list':
            result={'tools':[{'name':n,'description':a[0],'inputSchema':{'type':'object','properties':a[1],'required':a[2],'additionalProperties':False},
                              'securitySchemes':[{'type':'oauth2','scopes':['personal']}]} for n,a in TOOL_SCHEMAS.items()]}
        elif method=='tools/call' and params.get('name') in TOOL_SCHEMAS:
            try:
                answer=dispatch(store,actor,params['name'].removeprefix('proofpress_'),params.get('arguments',{}))
                result={'content':[{'type':'text','text':canonical(answer)}],'structuredContent':answer,'isError':False}
            except (JudgmentError,TypeError,ValueError,KeyError) as exc:
                result={'content':[{'type':'text','text':str(exc) if isinstance(exc,JudgmentError) else 'Invalid arguments'}],'isError':True}
        else: return self.respond(200,{'jsonrpc':'2.0','id':rid,'error':{'code':-32601,'message':'Method not found'}})
        self.respond(200,{'jsonrpc':'2.0','id':rid,'result':result})


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',default=os.getenv('PROOFPRESS_SHARED_DATABASE','shared-judgments.db'))
    parser.add_argument('--host',default='127.0.0.1')
    parser.add_argument('--port',type=int,default=int(os.getenv('PORT','8080')))
    parser.add_argument('--no-worker',action='store_true')
    args=parser.parse_args()
    path=Path(args.database).resolve(); path.parent.mkdir(parents=True,exist_ok=True)
    store=SharedStore(str(path)); initialized=bool(store.count_users()); store.close()
    secret=os.getenv('PROOFPRESS_BOOTSTRAP_TOKEN','')
    if not initialized and len(secret)<20:
        parser.error('Set PROOFPRESS_BOOTSTRAP_TOKEN to a unique secret of at least 20 characters for initial setup')
    server=Server((args.host,args.port),str(path),secret,bool(os.getenv('RENDER') or os.getenv('PROOFPRESS_SECURE_COOKIE')))
    worker=None if args.no_worker else start_worker(str(path))
    print(f'Proofpress Judgment service listening on {args.host}:{args.port}',flush=True)
    try: server.serve_forever()
    finally:
        if worker: worker[0].set()
        server.server_close()


if __name__=='__main__': main()
