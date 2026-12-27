import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from judgment_layer.model import JudgmentError
from judgment_layer.shared_service import Server
from judgment_layer.shared_store import SharedStore
from judgment_layer.shared_learning import evaluate_pending, dream, choose, structured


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
