"""Restricted public-client OAuth authorization for the personal MCP connector."""

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

from .model import JudgmentError, now
from .shared_store import deadline, token_hash


SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, redirects TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_requests (
    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL,
    challenge TEXT NOT NULL, state TEXT NOT NULL, expires TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL, challenge TEXT NOT NULL, expires TEXT NOT NULL
);
"""


def origin(server):
    configured = os.getenv('PROOFPRESS_PUBLIC_URL') or os.getenv('RENDER_EXTERNAL_URL')
    if configured:
        parsed = urlsplit(configured)
        if parsed.scheme=='https' and parsed.netloc and parsed.path in ('','/') and not (
            parsed.username or parsed.password or parsed.query or parsed.fragment):
            return configured.rstrip('/')
        raise JudgmentError('Invalid public service URL')
    if not server.secure_cookie:
        return 'http://127.0.0.1:'+str(server.server_port)
    raise JudgmentError('Set PROOFPRESS_PUBLIC_URL for OAuth')


GROK_CALLBACKS = {
    'https://www.cursor.com/agents/mcp/oauth/callback',
    'https://www.cursor.com/bot/mcp/oauth/callback',
}


def allowed_redirect(value):
    if not isinstance(value,str) or len(value)>500 or any(ord(c)<33 or ord(c)==127 for c in value):
        return False
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.fragment:
        return False
    if value in GROK_CALLBACKS:
        return True
    if parsed.scheme=='https' and parsed.netloc=='chatgpt.com':
        return parsed.path.startswith('/connector/oauth/') and not parsed.query
    return (parsed.scheme=='http' and parsed.hostname in {'127.0.0.1','localhost','::1'}
            and parsed.path.startswith('/') and not parsed.query)


def form(handler):
    if handler.headers.get_content_type()!='application/x-www-form-urlencoded':
        raise JudgmentError('Expected form data')
    size = int(handler.headers.get('Content-Length','0'))
    if not 0<size<=16000:
        raise JudgmentError('Invalid request length')
    return {k:v[0] for k,v in parse_qs(handler.rfile.read(size).decode(),keep_blank_values=True).items()
            if len(v)==1}


def metadata(base, resource=False):
    if resource:
        return {'resource':base+'/mcp','authorization_servers':[base],'scopes_supported':['personal'],
                'bearer_methods_supported':['header']}
    return {'issuer':base,'authorization_endpoint':base+'/oauth/authorize',
            'token_endpoint':base+'/oauth/token','registration_endpoint':base+'/oauth/register',
            'response_types_supported':['code'],'grant_types_supported':['authorization_code'],
            'token_endpoint_auth_methods_supported':['none'],'code_challenge_methods_supported':['S256'],
            'scopes_supported':['personal']}


def register(store, value):
    if not isinstance(value,dict):
        raise JudgmentError('Invalid client registration')
    redirects = value.get('redirect_uris',[])
    if (not isinstance(redirects,list) or not 1<=len(redirects)<=8
            or not all(allowed_redirect(uri) for uri in redirects)
            or value.get('token_endpoint_auth_method','none')!='none'
            or value.get('grant_types',['authorization_code'])!=['authorization_code']):
        raise JudgmentError('Unsupported public client registration')
    client = secrets.token_urlsafe(24)
    name = str(value.get('client_name','MCP connector'))[:75]
    store.db.execute('INSERT INTO oauth_clients VALUES(?,?,?)',(client,name,json.dumps(redirects)))
    return {'client_id':client,'client_name':name,'redirect_uris':redirects,
            'token_endpoint_auth_method':'none','grant_types':['authorization_code'],'response_types':['code']}


def authorize(store, values, base):
    client = store.db.execute('SELECT * FROM oauth_clients WHERE id=?',(values.get('client_id'),)).fetchone()
    redirect = values.get('redirect_uri','')
    challenge = values.get('code_challenge','')
    if (not client or redirect not in json.loads(client['redirects'])
            or values.get('response_type')!='code' or values.get('code_challenge_method')!='S256'
            or not re.fullmatch(r'[A-Za-z0-9_-]{43}',challenge)
            or values.get('resource',base+'/mcp')!=base+'/mcp'
            or values.get('scope','personal') not in ('','personal') or len(values.get('state',''))>1024):
        raise JudgmentError('Invalid authorization request')
    pending = secrets.token_urlsafe(32)
    store.db.execute('DELETE FROM oauth_requests WHERE expires<=?',(now(),))
    store.db.execute('DELETE FROM oauth_codes WHERE expires<=?',(now(),))
    store.db.execute('INSERT INTO oauth_requests VALUES(?,?,?,?,?,?)',
                     (pending,client['id'],redirect,challenge,values.get('state',''),deadline(1/6)))
    return ('<!doctype html><html><head><meta charset="utf-8"><title>Connect Proofpress</title></head><body>'
            '<h1>Connect Proofpress</h1><p>Connect '+html.escape(client['name'])+
            ' to your personal judgment library. It may retrieve guidance and submit candidate judgments or observations.</p>'
            '<form method="post" action="/oauth/authorize"><input type="hidden" name="request" value="'+pending+
            '"><label>Username <input name="name" autocomplete="username" required></label><br>'
            '<label>Password <input name="password" type="password" autocomplete="current-password" required></label><br>'
            '<button>Sign in and connect</button></form></body></html>').encode()


def consent(store, values):
    pending = store.db.execute('SELECT * FROM oauth_requests WHERE id=?',(values.get('request'),)).fetchone()
    if not pending or pending['expires']<=now():
        raise JudgmentError('Authorization request expired')
    session = store.login(values.get('name'),values.get('password'))
    actor = store.identity(session,'session')
    code = secrets.token_urlsafe(32)
    with store.transaction():
        consumed = store.db.execute('DELETE FROM oauth_requests WHERE id=? AND expires>?',(pending['id'],now()))
        if consumed.rowcount!=1:
            raise JudgmentError('Authorization request already used')
        store.db.execute('DELETE FROM credentials WHERE hash=?',(token_hash(session),))
        store.db.execute('INSERT INTO oauth_codes VALUES(?,?,?,?,?,?)',
                         (token_hash(code),actor['id'],pending['client_id'],pending['redirect_uri'],
                          pending['challenge'],deadline(1/12)))
    return pending['redirect_uri']+'?'+urlencode({'code':code,'state':pending['state']})


def browser_return(location):
    callback = location.partition('?')[0]
    if callback not in GROK_CALLBACKS:
        return None
    # End the form submission on our origin before navigating through the
    # connector's callback and any redirects performed by the connector.
    href = html.escape(location, quote=True)
    return ('<!doctype html><html><head><meta charset="utf-8"><title>Return to Grok</title></head>'
            '<body><p><a id="oauth-return" rel="noreferrer" href="'+href+'">Continue to Grok</a></p>'
            '<script>location.replace(document.getElementById("oauth-return").href)</script>'
            '</body></html>').encode()


def exchange(store, values, base):
    verifier = values.get('code_verifier','')
    if (values.get('grant_type')!='authorization_code'
            or values.get('resource',base+'/mcp')!=base+'/mcp'
            or not re.fullmatch(r'[A-Za-z0-9._~-]{43,128}',verifier)):
        raise JudgmentError('invalid_grant')
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    with store.transaction():
        row = store.db.execute('SELECT * FROM oauth_codes WHERE hash=?',(token_hash(values.get('code','')),)).fetchone()
        if (not row or row['expires']<=now() or row['client_id']!=values.get('client_id')
                or row['redirect_uri']!=values.get('redirect_uri') or not hmac.compare_digest(row['challenge'],challenge)):
            raise JudgmentError('invalid_grant')
        store.db.execute('DELETE FROM oauth_codes WHERE hash=?',(row['hash'],))
        client = store.db.execute('SELECT name FROM oauth_clients WHERE id=?',(row['client_id'],)).fetchone()
        token = store.credential(row['user_id'],'agent',client['name'] or 'MCP connector',False,24*30)
    return {'access_token':token,'token_type':'Bearer','expires_in':30*86400,'scope':'personal'}
