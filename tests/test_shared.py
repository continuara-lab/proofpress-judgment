import json
from io import StringIO
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from judgment_layer.model import JudgmentError
from judgment_layer import shared_client
from judgment_layer.shared_service import Server
from judgment_layer.shared_store import SharedStore
from judgment_layer.shared_learning import evaluate_pending, dream, choose, structured


class SharedClientScope(unittest.TestCase):

    def test_backfill_keeps_distinct_direct_reusable_judgments(self):
        from datetime import datetime, timedelta, timezone

        latest = datetime.now(timezone.utc)
        def message(ref, content, age, role='user'):
            return {'role': role, 'text': content, 'source_ref': ref,
                    'timestamp': (latest - timedelta(hours=age)).isoformat()}

        codex = [
            message('older', 'Always report the deployed commit. Next time, include the test status.', 3),
            message('transcript', 'user: A replayed task.\nassistant: Always publish retries.', 2),
            message('one-off', 'Please publish this page today instead.', 2),
            message('assistant', 'Always publish retries.', 2, role='assistant'),
        ]
        claude = [
            message('newer', 'ALWAYS report the deployed commit', 1),
            message('private', 'Always include the [REDACTED] value.', 1),
        ]
        mapping = {'codex': codex, 'claude-code': claude}
        with tempfile.TemporaryDirectory() as tmp, \
                patch('judgment_layer.history.scan', side_effect=lambda *a, agent: {
                    'sessions': [{'path': agent}], 'skipped': 0}), \
                patch('judgment_layer.history.read_source', side_effect=lambda host, *a, **k: {
                    'messages': mapping[host]}):
            args = shared_client.parser().parse_args(['backfill', '--project', tmp])
            result = shared_client.backfill(args)

        self.assertEqual(2, result['signals_found'])
        self.assertEqual(1, result['duplicates_removed'])
        self.assertEqual(['newer', 'older'], [row['source_ref'] for row in result['signals']])
        self.assertEqual([2, 1], [row['source_count'] for row in result['signals']])

    def test_claude_condenses_applicable_guidance_without_changing_codex(self):
        config={'url':'http://localhost','token':'fixture','global_hooks':{'codex':{},'claude-code':{}}}
        payload={'cwd':str(Path.cwd()),'session_id':'fixture','hook_event_name':'UserPromptSubmit'}
        result={'guidance':[{'statement':'Apply empty project scopes across projects','limits':['Personal only']}],
                'conflicts':[],'receipt_id':'evt_fixture','task_id':'task_fixture'}

        def output(host, response):
            args=shared_client.parser().parse_args(['hook','--host',host])
            with patch('sys.stdin',StringIO(json.dumps(payload))), patch('judgment_layer.shared_client.profile',return_value=config), \
                    patch('judgment_layer.shared_client.task_id',return_value='task_fixture'), \
                    patch('judgment_layer.shared_client.request',return_value=response):
                return shared_client.hook(args)['hookSpecificOutput']['additionalContext']

        short=output('claude-code',result)
        self.assertIn('Scope: Personal only',short)
        self.assertIn('Proofpress receipt: evt_fixture',short)
        self.assertIn('Before finishing',short)
        standard=output('codex',result)
        self.assertEqual(result['guidance'],json.loads(standard.rsplit('\n',1)[-1])['judgments'])
        for fallback in ({'conflicts':[{'request_id':'req_fixture'}]},
                         {'skipped':[{'reason':'semantic_context_unavailable'}]}):
            context=output('claude-code',{**result,**fallback})
            self.assertIn('review_ui',json.loads(context.rsplit('\n',1)[-1]))

    def test_global_hooks_cover_non_repo_tasks_and_keep_existing_team_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            profile = root/'profile.json'
            site = root/'site'
            site.mkdir()
            claude_home = root/'claude'
            claude_home.mkdir()
            preserved = {'language':'Chinese'}
            (claude_home/'settings.json').write_text(json.dumps(preserved))
            profile.write_text(json.dumps({'url':'http://localhost','token':'fixture','projects':{
                str(site):{'visibility':'team','project':'continuara/website','include_task_text':False}}}))
            env = {'PROOFPRESS_SHARED_PROFILE':str(profile),'CODEX_HOME':str(root/'codex'),
                   'CLAUDE_CONFIG_DIR':str(claude_home)}
            with patch.dict('os.environ',env), patch('judgment_layer.shared_client.request') as request:
                request.return_value={'guidance':[],'conflicts':[],'receipt_id':'fixture','task_id':'fixture'}
                parser=shared_client.parser()
                for host in ('codex','claude-code'):
                    install=parser.parse_args(['install','--host',host,'--confirm'])
                    self.assertEqual('user',shared_client.install(install)['scope'])
                    args=parser.parse_args(['hook','--host',host])
                    payload={'cwd':str(root),'session_id':'fixture','hook_event_name':'UserPromptSubmit','prompt':'private fixture'}
                    with patch('sys.stdin',StringIO(json.dumps(payload))):
                        output = shared_client.hook(args)
                    self.assertIn('visibility=personal and project=',output['hookSpecificOutput']['additionalContext'])
                    self.assertNotIn('private fixture',json.dumps(output))
                    self.assertEqual(('personal','',''), tuple(request.call_args.args[2][k] for k in ('visibility','project','task')))
                    with patch('sys.stdin',StringIO(json.dumps({**payload,'cwd':str(site)}))):
                        shared_client.hook(args)
                    self.assertEqual(('team','continuara/website'),tuple(request.call_args.args[2][k] for k in ('visibility','project')))
                    request.reset_mock()
                    local=parser.parse_args(['hook','--host',host,'--project',str(site)])
                    with patch('sys.stdin',StringIO(json.dumps({**payload,'cwd':str(site)}))):
                        self.assertEqual({},shared_client.hook(local))
                    request.assert_not_called()
                actual=json.loads((claude_home/'settings.json').read_text())
                self.assertEqual(preserved['language'],actual['language'])
                self.assertEqual({'codex','claude-code'},set(json.loads(profile.read_text())['global_hooks']))

    def test_global_capture_defaults_to_personal_even_in_a_team_folder(self):
        config={'url':'http://localhost','token':'fixture','global_hooks':{'codex':{}},'projects':{
            str(Path.cwd()):{'visibility':'team','project':'continuara/website'}}}
        with patch('judgment_layer.shared_client.profile',return_value=config), patch('judgment_layer.shared_client.request',return_value={}) as request:
            for payload, expected in (({},('personal','')),({'visibility':'team'},('team','continuara/website')),
                                      ({'project':'chosen-scope'},('personal','chosen-scope'))):
                with patch('sys.stdin',StringIO(json.dumps(payload))), patch('builtins.print'):
                    self.assertEqual(0,shared_client.main(['capture','--from','-']))
                self.assertEqual(expected,tuple(request.call_args.args[2][k] for k in ('visibility','project')))


class SharedDogfood(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=str(Path(self.tmp.name)/'store.db')
        self.store=SharedStore(self.path)
        self.first=self.store.identity(self.store.register('A','synthetic-password-a','initial-test-setup','initial-test-setup'),'session')
        invite=self.store.invite()
        self.second=self.store.identity(self.store.register('B','synthetic-password-b',invite,''),'session')
        self.bot=self.store.identity(self.store.credential(self.first['id'],'agent','Codex',True),'agent')
        self.personal_bot=self.store.identity(self.store.credential(self.second['id'],'agent','Private Agent',False),'agent')

    def tearDown(self):
        self.store.close(); self.tmp.cleanup()

    def capture(self, actor, visibility, statement, key='copy', **extra):
        return self.store.capture(actor,{'visibility':visibility,'project':'continuara/website','statement':statement,
            'rationale':'Clear communication','decision_key':key,'source_ref':'synthetic:feedback','source_excerpt':statement,**extra})

    def approve(self, actor, candidate):
        return self.store.review(actor,candidate['id'],candidate['version'],candidate['digest'],'approve')

    def evaluate(self, actor, visibility='team', **extra):
        return self.store.evaluate(actor,{'visibility':visibility,'project':'continuara/website','task_id':'sample',**extra},lambda *_:{'choice':'apply'})

    def test_personal_team_and_conflict(self):
        personal=self.capture(self.bot,'personal','Prefer concise copy')
        shared=self.capture(self.bot,'team','Prefer detailed copy')
        self.approve(self.first,personal); self.approve(self.second,shared)
        self.assertEqual([shared['id']],[x['id'] for x in self.evaluate(self.second)['guidance']])
        self.assertEqual([],self.evaluate(self.personal_bot,'personal')['guidance'])
        result=self.evaluate(self.first)
        self.assertEqual([],result['guidance']); self.assertEqual(1,len(result['conflicts']))
        request=result['conflicts'][0]; self.store.resolve(self.first,request['request_id'],personal['id'],personal['digest'])
        self.assertEqual([personal['id']],[x['id'] for x in self.evaluate(self.first)['guidance']])
        self.assertFalse(any(personal['id'] in json.dumps(e) for e in self.store.activity(self.second)))
        self.assertRaises(JudgmentError,self.evaluate,self.personal_bot,'team')
        self.assertRaises(JudgmentError,self.approve,self.bot,personal)

    def test_policy_authority_and_revocation(self):
        self.store.set_policy(self.first,True,True)
        for visibility in ['personal','team']:
            c=self.capture(self.bot,visibility,'Use sentence case',key='style-'+visibility)
            row=next(x for x in self.store.visible(self.first) if x['id']==c['id'])
            policy=self.store.policy(row['user_id'],visibility)
            self.assertTrue(policy['enabled']); self.assertIsNotNone(policy['version'])
            active=self.store.candidate_set(self.first,row)
            self.assertTrue(self.store.apply_evaluation(row,{'choice':'supported'},policy,[(x['id'],x['digest']) for x in active]))
            row=next(x for x in self.store.visible(self.first) if x['id']==c['id'])
            self.assertEqual('configured_policy',row['authority']['kind'])
            self.store.review(self.first,c['id'],1,c['digest'],'withdraw')
        self.assertEqual([],self.evaluate(self.first)['guidance'])

    def test_conditions_and_observations(self):
        c=self.capture(self.bot,'team','Check urgent status',conditions={'urgent':True})
        self.approve(self.first,c)
        self.assertEqual([],self.evaluate(self.first)['guidance'])
        self.assertEqual(1,len(self.evaluate(self.first,facts={'urgent':True})['guidance']))
        x={'visibility':'team','project':'continuara/website','kind':'feedback','note':'Synthetic feedback','source_ref':'test','event_id':'unique'}
        self.assertEqual(self.store.observation(self.bot,x),self.store.observation(self.bot,x))
        self.assertRaises(JudgmentError,self.store.observation,self.bot,{**x,'note':'Different'})

    def test_semantic_matching_across_domains_without_automatic_learning(self):
        for domain in ('engineering','business','design'):
            c=self.capture(self.first,'personal', 'Use guidance for '+domain,key=domain,
                           project='',task_criteria=domain)
            self.approve(self.first,c)
        self.assertFalse(self.store.policy(self.first['id'],'personal')['enabled'])
        for domain in ('engineering','business','design'):
            result=self.store.evaluate(self.bot,{'task':domain},lambda record,task:{
                'choice':'apply' if record['applicability']['task_criteria']==task else 'exclude'})
            self.assertEqual(['Use guidance for '+domain],[j['statement'] for j in result['guidance']])

    def test_public_client_oauth_is_personal_and_code_is_single_use(self):
        from judgment_layer import shared_oauth
        import base64, hashlib
        self.store.db.executescript(shared_oauth.SCHEMA)
        redirect='https://chatgpt.com/connector/oauth/synthetic'
        client=shared_oauth.register(self.store,{'redirect_uris':[redirect]})
        verifier='a'*43
        challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        shared_oauth.authorize(self.store,{'client_id':client['client_id'],'redirect_uri':redirect,
            'response_type':'code','code_challenge_method':'S256','code_challenge':challenge,'state':'synthetic'},'https://proofpress.example')
        pending=self.store.db.execute('SELECT id FROM oauth_requests').fetchone()[0]
        from urllib.parse import parse_qs,urlsplit
        returned=shared_oauth.consent(self.store,{'request':pending,'name':'A','password':'synthetic-password-a'})
        code=parse_qs(urlsplit(returned).query)['code'][0]
        payload={'client_id':client['client_id'],'redirect_uri':redirect,'grant_type':'authorization_code',
                 'code':code,'code_verifier':verifier}
        self.assertRaises(JudgmentError,shared_oauth.exchange,self.store,{**payload,'code_verifier':'b'*43},'https://proofpress.example')
        token=shared_oauth.exchange(self.store,payload,'https://proofpress.example')
        self.assertFalse(self.store.identity(token['access_token'],'agent')['team'])
        self.assertEqual(self.first['id'],self.store.identity(token['access_token'],'agent')['id'])
        self.assertRaises(JudgmentError,shared_oauth.exchange,self.store,payload,'https://proofpress.example')
        self.assertRaises(JudgmentError,shared_oauth.register,self.store,{'redirect_uris':['https://example.com/callback']})

    def test_oauth_http_discovery_and_personal_mcp(self):
        import base64, hashlib, re
        from urllib.parse import urlencode, parse_qs, urlsplit
        from urllib.request import build_opener
        from judgment_layer.assessment import NoRedirect
        server=Server(('127.0.0.1',0),self.path,'synthetic-secret',False)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        base='http://127.0.0.1:'+str(server.server_address[1])
        opener=build_opener(NoRedirect())
        def post(path, data, form=False, token=None):
            body=urlencode(data).encode() if form else json.dumps(data).encode()
            headers={'Content-Type':'application/x-www-form-urlencoded' if form else 'application/json'}
            if token: headers['Authorization']='Bearer '+token
            return opener.open(Request(base+path,data=body,headers=headers),timeout=5)
        rpc={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'proofpress_evaluate','arguments':{}}}
        try:
            with patch.dict('os.environ',{'PROOFPRESS_PUBLIC_URL':'','RENDER_EXTERNAL_URL':''}):
                for method, key in (('resources/list','resources'),('resources/templates/list','resourceTemplates'),
                                    ('prompts/list','prompts')):
                    with post('/mcp',{'jsonrpc':'2.0','id':1,'method':method}) as response:
                        self.assertEqual({key:[]},json.load(response)['result'])
                with post('/mcp',{'jsonrpc':'2.0','id':1,'method':'resources/read','params':{'uri':'unknown'}}) as response:
                    self.assertEqual(-32601,json.load(response)['error']['code'])
                with self.assertRaises(HTTPError) as failure: post('/mcp',rpc)
                self.assertEqual(401,failure.exception.code)
                self.assertIn('oauth-protected-resource',failure.exception.headers['WWW-Authenticate'])
                with opener.open(base+'/.well-known/oauth-protected-resource/mcp') as response:
                    self.assertEqual(base+'/mcp',json.load(response)['resource'])
                redirect='https://www.cursor.com/agents/mcp/oauth/callback'
                alternate='https://www.cursor.com/bot/mcp/oauth/callback'
                with self.assertRaises(HTTPError) as untrusted:
                    post('/oauth/register',{'redirect_uris':[redirect+'?next=https://other.example']})
                self.assertEqual(400,untrusted.exception.code)
                with post('/oauth/register',{'redirect_uris':[redirect,alternate]}) as response:
                    client=json.load(response)['client_id']
                verifier='x'*43
                challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
                query=urlencode({'client_id':client,'redirect_uri':redirect,'response_type':'code',
                    'code_challenge_method':'S256','code_challenge':challenge,'state':'test'})
                with opener.open(base+'/oauth/authorize?'+query) as response:
                    self.assertIn("form-action 'self';",response.headers['Content-Security-Policy'])
                    pending=re.search(r'name="request" value="([^"]+)"',response.read().decode())[1]
                from html import unescape
                with post('/oauth/authorize',{'request':pending,'name':'A','password':'synthetic-password-a'},True) as response:
                    self.assertEqual(200,response.status)
                    self.assertEqual('no-referrer',response.headers['Referrer-Policy'])
                    body=response.read().decode()
                    self.assertIn('location.replace(document.getElementById("oauth-return").href)',body)
                    location=unescape(re.search(r'id="oauth-return" rel="noreferrer" href="([^"]+)"',body)[1])
                self.assertEqual(redirect,location.partition('?')[0])
                consent_params=parse_qs(urlsplit(location).query)
                self.assertEqual(['test'],consent_params['state'])
                code=consent_params['code'][0]
                with post('/oauth/token',{'grant_type':'authorization_code','code':code,'client_id':client,
                          'redirect_uri':redirect,'code_verifier':verifier},True) as response:
                    token=json.load(response)['access_token']
                with post('/mcp',rpc,token=token) as response:
                    self.assertFalse(json.load(response)['result']['isError'])
        finally:
            server.shutdown();server.server_close();thread.join(timeout=5)

    def test_disabled_backlog_does_not_starve_enabled_candidates(self):
        for index in range(21):
            self.capture(self.first,'personal',f'First founder preference {index}',key=f'p{index}')
        self.store.set_policy(self.second,True,False)
        c=self.capture(self.second,'personal','Second founder preference',key='second')
        with patch('judgment_layer.shared_learning.model_configured',return_value=True), patch('judgment_layer.shared_learning.verify_candidate',return_value={'choice':'supported'}):
            evaluate_pending(self.path)
        current=next(x for x in self.store.visible(self.second) if x['id']==c['id'])
        self.assertEqual('active',current['status'])
        self.assertEqual(c['digest'],current['authority']['candidate_digest'])
        self.assertFalse(any(x['status']=='active' for x in self.store.visible(self.first,'personal')))

    def test_global_personal_candidate_checks_conflicts_in_specific_projects(self):
        self.store.set_policy(self.first,True,False)
        specific=self.capture(self.first,'personal','Use descriptive headings')
        self.approve(self.first,specific)
        candidate=self.capture(self.bot,'personal','Use short headings',project='')
        row=next(x for x in self.store.visible(self.first) if x['id']==candidate['id'])
        compared=[(x['id'],x['digest']) for x in self.store.candidate_set(self.first,row)]
        self.assertEqual([(specific['id'],specific['digest'])],compared)
        self.assertFalse(self.store.apply_evaluation(row,{'choice':'supported'},self.store.policy(self.first['id'],'personal'),compared))

    def test_personal_auto_learning_checks_team_without_reading_other_private_guidance(self):
        self.store.set_policy(self.first,True,True)
        shared=self.capture(self.second,'team','Prefer a detailed explanation')
        private=self.capture(self.second,'personal','Prefer private notes')
        self.approve(self.second,shared)
        self.approve(self.second,private)
        candidate=self.capture(self.bot,'personal','Prefer a short explanation')
        row=next(x for x in self.store.visible(self.first) if x['id']==candidate['id'])
        compared=[(x['id'],x['digest']) for x in self.store.candidate_set(self.first,row)]
        self.assertEqual([(shared['id'],shared['digest'])],compared)
        self.assertFalse(self.store.apply_evaluation(row,{'choice':'supported'},self.store.policy(self.first['id'],'personal'),compared))

    def test_transient_failure_retries_only_after_backoff(self):
        self.store.set_policy(self.first,True,False)
        candidate=self.capture(self.bot,'personal','Use sentence case')
        failed={'choice':'unknown','reason':'semantic_provider_failed'}
        with patch('judgment_layer.shared_learning.model_configured',return_value=True), patch('judgment_layer.shared_learning.verify_candidate',side_effect=[failed,{'choice':'supported'}]) as verify:
            with patch('judgment_layer.shared_learning.now',return_value='2026-01-01T00:00:00Z'):
                evaluate_pending(self.path)
            row=next(x for x in self.store.visible(self.first) if x['id']==candidate['id'])
            self.assertEqual(('pending',1,'2026-01-01T00:02:00Z'),
                             (row['status'],row['evaluation']['retry_attempt'],row['evaluation']['retry_after']))
            with patch('judgment_layer.shared_learning.now',return_value='2026-01-01T00:01:59Z'):
                evaluate_pending(self.path)
            self.assertEqual(1,verify.call_count)
            with patch('judgment_layer.shared_learning.now',return_value='2026-01-01T00:02:00Z'):
                evaluate_pending(self.path)
            self.assertEqual(2,verify.call_count)
        row=next(x for x in self.store.visible(self.first) if x['id']==candidate['id'])
        self.assertEqual('active',row['status'])

    def test_revision_of_active_base_continues_after_rejection(self):
        original=self.capture(self.first,'personal','Use sentence case')
        self.approve(self.first,original)
        prior=self.capture(self.bot,'personal','Use sentence case in headers',revises=original['id'],base_digest=original['digest'])
        newer=self.capture(self.bot,'personal','Use sentence case in titles',revises=original['id'],base_digest=prior['digest'])
        self.store.review(self.first,newer['id'],newer['version'],newer['digest'],'reject')
        self.assertRaises(JudgmentError,self.capture,self.bot,'personal','Stale proposal',revises=original['id'],base_digest=prior['digest'])
        revised=self.capture(self.bot,'personal','Use sentence case in captions',revises=original['id'],base_digest=original['digest'])
        self.assertEqual(4,revised['version'])
        row=next(x for x in self.store.visible(self.first) if x['id']==revised['id'] and x['version']==4)
        self.assertEqual([{'relation':'revises','id':original['id'],'version':newer['version'],'digest':newer['digest']}],row['body']['links'])

    def test_obsolete_revisions_do_not_consume_learning_batch(self):
        self.store.set_policy(self.first,True,False)
        head=self.capture(self.bot,'personal','Draft preference v1')
        for version in range(2,22):
            head=self.capture(self.bot,'personal',f'Draft preference v{version}',revises=head['id'],base_digest=head['digest'])
        with patch('judgment_layer.shared_learning.model_configured',return_value=True), patch('judgment_layer.shared_learning.verify_candidate',return_value={'choice':'supported'}) as verify:
            evaluate_pending(self.path)
        self.assertEqual([head['version']],[call.args[0]['version'] for call in verify.call_args_list])
        current=next(x for x in self.store.visible(self.first) if x['id']==head['id'] and x['version']==head['version'])
        self.assertEqual('active',current['status'])

    def test_automated_revision_preserves_new_and_inherited_restrictions(self):
        self.store.set_policy(self.first,True,False)
        original=self.capture(self.first,'personal','Verify the website draft',conditions={'urgent':True},
                              limits=['Website work only'],task_criteria='Urgent website work')
        self.approve(self.first,original)
        revision={'revises':original['id'],'base_digest':original['digest']}
        self.assertRaises(JudgmentError,self.capture,self.bot,'personal','Wrong conditions',conditions={'urgent':False},**revision)
        self.assertRaises(JudgmentError,self.capture,self.bot,'personal','Wrong criteria',task_criteria='Any work',**revision)
        revised=self.capture(self.bot,'personal','Verify and preview the website draft',conditions={'internal_draft':True},
                             limits=['Preview only'],**revision)
        self.approve(self.first,revised)
        row=next(x for x in self.store.visible(self.first) if x['id']==revised['id'] and x['version']==2)
        applicability=row['body']['applicability']
        self.assertEqual({'urgent':True,'internal_draft':True},{item['field']:item['equals'] for item in applicability['when']})
        self.assertEqual(['Website work only','Preview only'],applicability['limits'])
        self.assertEqual('Urgent website work',applicability['task_criteria'])
        self.assertEqual([],self.evaluate(self.first,'personal',facts={'urgent':True})['guidance'])
        self.assertEqual([revised['id']],[x['id'] for x in self.evaluate(self.first,'personal',facts={'urgent':True,'internal_draft':True},task='Preview a website draft')['guidance']])

    def test_dream_preserves_applicability_and_skips_disabled_observations(self):
        for index in range(101):
            self.store.observation(self.first,{'visibility':'personal','project':'continuara/website','kind':'feedback','note':f'Feedback {index}','source_ref':'synthetic:first'})
        self.store.set_policy(self.second,True,False)
        c=self.capture(self.second,'personal','Verify urgent internal drafts',conditions={'urgent':True},limits=['Internal drafts only'],task_criteria='Urgent internal work')
        self.approve(self.second,c)
        self.store.observation(self.second,{'visibility':'personal','project':'continuara/website','kind':'correction','note':'Double-check urgent internal drafts','source_ref':'synthetic:second','judgment_id':c['id']})
        proposed={'learn':True,'statement':'Double-check urgent internal drafts','rationale':'Accuracy','task_criteria':'Any tasks','category':'practice','revise':True}
        with patch('judgment_layer.shared_learning.model_configured',return_value=True), patch('judgment_layer.shared_learning.choose',return_value={'choice':'violation'}), patch('judgment_layer.shared_learning.structured',return_value=(proposed,'fixture')):
            self.assertEqual(1,dream(self.path))
        new=next(x for x in self.store.visible(self.second) if x['id']==c['id'] and x['version']==2)
        app=new['body']['applicability']
        self.assertEqual([{'field':'urgent','equals':True}],app['when'])
        self.assertEqual(['Internal drafts only'],app['limits'])
        self.assertEqual('Urgent internal work',app['task_criteria'])

    def test_gateway_jev_and_generation_use_distinct_endpoints(self):
        class Response:
            def __init__(self,value): self.value=value
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,*args): return json.dumps(self.value).encode()
        opts={'supported':'Clearly supported','unknown':'Unknown'}
        answer={'model':'typesafe-ai/jev','answers':{'assessment':{'type':'choice','choice':'supported','confidence':0.99,'probabilities':{'supported':0.99,'unknown':0.01}}}}
        with patch.dict('os.environ',{'AI_GATEWAY_API_KEY':'synthetic-gateway-key','TYPESAFE_API_KEY':'synthetic-direct-key'},clear=True), patch('judgment_layer.assessment.build_opener') as opener:
            opener.return_value.open.return_value=Response(answer)
            result=choose('Check evidence',{'evidence':'synthetic'},opts)
            self.assertEqual('supported',result['choice'])
            request=opener.return_value.open.call_args.args[0]
            self.assertEqual('https://ai-gateway.vercel.sh/typesafe/v1/systemone',request.full_url)
            self.assertEqual('Bearer synthetic-gateway-key',request.get_header('Authorization'))
            self.assertEqual('typesafe-ai/jev',json.loads(request.data)['model'])
        with patch.dict('os.environ',{'AI_GATEWAY_API_KEY':'synthetic-gateway-key','PROOFPRESS_LEARNING_MODEL':'openai/fixture'},clear=True),patch('judgment_layer.shared_learning.build_opener') as opener:
            opener.return_value.open.return_value=Response({'model':'openai/fixture','choices':[{'message':{'content':'{"learn":false}'}}]})
            self.assertEqual(({'learn':False},'openai/fixture'),structured('Extract',{'example':'synthetic'}))
            request=opener.return_value.open.call_args.args[0]
            self.assertEqual('https://ai-gateway.vercel.sh/v1/chat/completions',request.full_url)

    def test_http_mcp(self):
        token=self.store.credential(self.first['id'],'agent','Synthetic MCP',True)
        server=Server(('127.0.0.1',0),self.path,'synthetic-secret',False)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base='http://127.0.0.1:'+str(server.server_address[1])
        def rpc(method,params=None):
            r=Request(base+'/mcp',data=json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':params or {}}).encode(),headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
            with urlopen(r,timeout=4) as resp: return json.load(resp)['result']
        try:
            self.assertEqual('Proofpress Judgment',rpc('initialize')['serverInfo']['name'])
            self.assertEqual(3,len(rpc('tools/list')['tools']))
            result=rpc('tools/call',{'name':'proofpress_capture','arguments':{'visibility':'team','project':'continuara/website','statement':'Prefer short copy','source_ref':'synthetic:case','source_excerpt':'Prefer short copy'}})
            self.assertEqual('pending',result['structuredContent']['status'])
            with urlopen(base+'/readyz',timeout=4) as response: self.assertTrue(json.load(response)['ok'])
            with self.assertRaises(HTTPError): urlopen(base+'/v1/profile',timeout=4)
        finally:
            server.shutdown();server.server_close();thread.join(timeout=5)
