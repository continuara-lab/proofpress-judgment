"""Connect the same Proofpress CLI to a personal/team judgment service."""
import argparse
from datetime import datetime, timedelta, timezone
import getpass
from heapq import nlargest
import json
import os
from pathlib import Path
import re
import shlex
import sys
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from .assessment import NoRedirect
from .hosts import atomic_json
from .model import JudgmentError, digest, instant
from .setup import check_path
from .shared_store import project_name, safe_excerpt


def profile_path():
    return Path(os.getenv('PROOFPRESS_SHARED_PROFILE',str(Path.home()/'.config'/'proofpress'/'shared.json'))).expanduser()


def profile():
    path=profile_path()
    if not path.is_file() or path.is_symlink(): raise JudgmentError('Run proofpress shared connect first')
    config=json.loads(path.read_text())
    if not config.get('url') or not config.get('token'): raise JudgmentError('Invalid shared profile')
    return config


def endpoint(url):
    parsed=urlsplit(url)
    if (parsed.scheme!='https' and not (parsed.scheme=='http' and parsed.hostname in {'localhost','127.0.0.1','::1'})) or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {'','/'}:
        raise JudgmentError('Use an HTTPS base URL or a local development URL')
    return url.rstrip('/')


def request(config, operation, value=None):
    data=json.dumps(value,ensure_ascii=False).encode() if value is not None else None
    req=Request(endpoint(config['url'])+'/v1/'+operation,data=data,headers={'Authorization':'Bearer '+config['token'],'Content-Type':'application/json'})
    try:
        with build_opener(NoRedirect()).open(req,timeout=25) as response:
            return json.loads(response.read(250_000))
    except HTTPError as exc:
        try: info=json.loads(exc.read(4000)); message=info.get('error','Service error')
        except Exception: message='Service error'
        raise JudgmentError(message) from None
    except URLError:
        raise JudgmentError('Shared Proofpress service unavailable') from None


def mcp_stdio():
    config = profile()
    url = endpoint(config['url']) + '/mcp'
    for line in sys.stdin:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value,dict):
            continue
        req = Request(url,data=json.dumps(value).encode(),headers={
            'Authorization':'Bearer '+config['token'],'Content-Type':'application/json',
            'Accept':'application/json, text/event-stream'})
        try:
            with build_opener(NoRedirect()).open(req,timeout=60) as response:
                body = response.read(1_000_000)
            if body and 'id' in value:
                print(json.dumps(json.loads(body),ensure_ascii=False),flush=True)
        except (OSError,ValueError):
            if 'id' in value:
                print(json.dumps({'jsonrpc':'2.0','id':value['id'],
                    'error':{'code':-32000,'message':'Proofpress service unavailable or connection expired'}}),flush=True)


def connected_project(config, cwd, host=None):
    root=Path(cwd).resolve()
    matches=[(path,entry) for path,entry in config.get('projects',{}).items() if root.is_relative_to(Path(path))]
    if not matches:
        defaults = config.get('global_hooks',{}).get(host,{})
        return {'visibility':'personal','project':'','include_task_text':False, **defaults}
    return max(matches,key=lambda item:len(item[0]))[1]


def install(args):
    config = profile()
    user_scope = args.user_scope or (args.project is None and not args.name and args.visibility=='personal')
    if args.learn_from_prompts and not args.include_task_text:
        raise JudgmentError('--learn-from-prompts requires --include-task-text')
    options = {'include_task_text':args.include_task_text,'learn_from_prompts':args.learn_from_prompts}
    command_args = [sys.executable,'-m','judgment_layer.shared_client','hook','--host',args.host]
    if user_scope:
        if args.name or args.visibility=='team':
            raise JudgmentError('Global hooks use personal guidance by default; configure team scope per project')
        codex = args.host=='codex'
        host_directory = (os.getenv('CODEX_HOME') or '~/.codex') if codex else (os.getenv('CLAUDE_CONFIG_DIR') or '~/.claude')
        directory = Path(host_directory).expanduser().resolve()
        path = directory / ('hooks.json' if codex else 'settings.json')
        check_path(path,directory)
        config.setdefault('global_hooks',{})[args.host] = options
        entry = {'visibility':'personal','project':'',**options}
    else:
        root = Path(args.project or '.').resolve()
        if not root.is_dir(): raise JudgmentError('Project must exist')
        if args.visibility=='team' and not request(config,'profile').get('team'):
            raise JudgmentError('Create an agent connection token with team access')
        entry = {'visibility':args.visibility,'project':project_name(args.name or root.name),**options}
        config.setdefault('projects',{})[str(root)] = entry
        path = root/('.codex/hooks.json' if args.host=='codex' else '.claude/settings.local.json')
        check_path(path,root)
        command_args.extend(['--project',str(root)])
    raw=json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(raw,dict) or not isinstance(raw.get('hooks',{}),dict): raise JudgmentError('Unsupported hook settings')
    command=shlex.join(command_args)
    handler={'hooks':[{'type':'command','command':command,'timeout':30}]}
    for name in ('UserPromptSubmit','Stop'):
        hooks=raw.setdefault('hooks',{}).setdefault(name,[])
        if not isinstance(hooks,list): raise JudgmentError('Unsupported hook list')
        if handler not in hooks: hooks.append(handler)
    if args.confirm:
        atomic_json(path,raw)
        atomic_json(profile_path(),config)
    return {'configured':args.confirm,'scope':'user' if user_scope else 'project','path':str(path),'project':entry,'host':args.host,
            'boundary':'Advisory task guidance and cooperative evidence capture. Trust the new hook in the agent before use.'}


def task_id(value,host,starting=False):
    import secrets
    session=value.get('session_id')
    if not isinstance(session,str) or not session: raise JudgmentError('Host session is missing')
    if value.get('turn_id'):
        return 'task_'+digest([host,session,value['turn_id']])[7:39]
    path=profile_path().parent/'active-tasks'/('task_'+digest([host,session])[7:39]+'.json')
    if starting:
        identifier='task_'+secrets.token_hex(16)
        atomic_json(path,{'task_id':identifier})
        return identifier
    if path.exists() and not path.is_symlink(): return json.loads(path.read_text())['task_id']
    raise JudgmentError('No observed task start')


FEEDBACK_MARKERS = ('instead', 'next time', 'i prefer', 'please avoid', 'that is wrong',
                    '不对', '不要', '以后', '我更喜欢', '我希望以后', '下次', '应该改成', '我觉得这样不', '反馈')
FEEDBACK_PATTERN = re.compile('|'.join(map(re.escape, FEEDBACK_MARKERS)), re.IGNORECASE)


def feedback_prompt(task):
    # Opportunistic signals only; the learning worker independently evaluates evidence.
    return FEEDBACK_PATTERN.search(task) is not None


REUSABLE_FEEDBACK = re.compile(
    r'^(?:please\s+)?(?:in the future\b|going forward\b|from now on\b|next time\b|'
    r'i prefer\b|always\b|never\b|by default\b|以后|今后|往后|下次|默认|我更喜欢|我一贯)',
    re.IGNORECASE,
)
TRANSCRIPT_ROLE = re.compile(r'^\s*(?:user|assistant|developer|system):', re.IGNORECASE | re.MULTILINE)


def backfill_statements(raw):
    # An exported or quoted conversation is not a direct preference from this turn.
    if raw.lstrip().startswith(('<', '# AGENTS.md instructions')) or '[REDACTED]' in raw or '```' in raw:
        return
    if TRANSCRIPT_ROLE.search(raw):
        return
    for clause in re.split(r'[。！？\n]+|[.!?]\s+', raw):
        statement = ' '.join(clause.split()).strip()
        if 12 <= len(statement) <= 320 and REUSABLE_FEEDBACK.match(statement):
            if not re.search(r'https?://|\b(?:token|password|secret|api key)\b|密码|密钥', statement, re.IGNORECASE):
                yield statement


def backfill(args):
    from .history import MAX_SESSION_BYTES, read_source, scan

    project = Path(args.project).resolve()
    if not project.is_dir():
        raise JudgmentError('Project must exist')
    if args.root and not args.host:
        raise JudgmentError('--root requires an explicit --host')
    latest = datetime.now(timezone.utc)
    hosts = [args.host] if args.host else ['codex', 'claude-code']
    history_by_host = {host: scan(args.root, project, args.days, agent=host) for host in hosts}
    cutoff = latest - timedelta(days=args.days)
    feedback = {}
    sources = set()
    sessions = {}
    for host, found in history_by_host.items():
        sessions[host] = {'found': len(found['sessions']), 'skipped': found['skipped']}
        for session in found['sessions']:
            try:
                batch = read_source(session['path'], project, limit=MAX_SESSION_BYTES, agent=host)
            except (JudgmentError, OSError):
                sessions[host]['skipped'] += 1
                continue
            for message in batch['messages']:
                if message['role'] != 'user':
                    continue
                try:
                    timestamp = instant(message['timestamp'])
                except JudgmentError:
                    continue
                if cutoff <= timestamp <= latest:
                    ref = message['source_ref']
                    timestamp = timestamp.astimezone(timezone.utc)
                    for statement in backfill_statements(message['text']):
                        key = unicodedata.normalize('NFKC', statement).casefold().rstrip(' .。!?！？')
                        if (ref, key) in sources:
                            continue
                        sources.add((ref, key))
                        candidate = feedback.get(key)
                        count = candidate['source_count'] + 1 if candidate else 1
                        if not candidate or timestamp > instant(candidate['timestamp']):
                            feedback[key] = candidate = {
                                'host': host, 'source_ref': ref, 'timestamp': timestamp.isoformat(),
                                'excerpt': statement, 'statement': statement,
                            }
                        candidate['source_count'] = count
    signals = nlargest(50, feedback.values(), key=lambda signal: signal['timestamp'])
    return {'project': str(project), 'days': args.days, 'sessions': sessions,
            'signals_found': len(feedback), 'signals': signals, 'duplicates_removed': len(sources) - len(feedback),
            'truncated': len(feedback) > len(signals),
            'boundary': 'Local preview of distinct reusable judgment candidates. No source history is sent or admitted.'}



def claude_guidance(judgments, receipt):
    lines = ['Applicable Proofpress judgments for this task (advisory)']
    for judgment in judgments:
        lines.append('- ' + judgment['statement'])
        if judgment['limits']:
            lines.append('  Scope: ' + ' '.join(judgment['limits']))
    lines.extend([
        'Before finishing, check that the changed work follows these judgments within their scope.',
        'For requested captures or observations, use proofpress shared capture or observe with bounded, non-sensitive evidence.',
        'Proofpress receipt: ' + receipt,
    ])
    return '\n'.join(lines)


def hook(args):
    try:
        value=json.load(sys.stdin); config=profile()
        user_scope = args.project is None
        user_hook_installed = args.host in config.get('global_hooks',{})
        if user_scope != user_hook_installed: return {}
        cwd=Path(value.get('cwd') or '')
        if not cwd.is_absolute(): return {}
        if not user_scope and not cwd.resolve().is_relative_to(Path(args.project).resolve()): return {}
        entry=connected_project(config,cwd,host=args.host); kind=value.get('hook_event_name','')
        if kind=='UserPromptSubmit':
            task=''
            if entry.get('include_task_text'):
                try: task=safe_excerpt(str(value.get('prompt',''))[:1500])
                except JudgmentError: task=''
            tid=task_id(value,args.host,starting=True)
            result=request(config,'evaluate',{'visibility':entry['visibility'],'project':entry['project'],'task':task,'task_id':tid})
            if entry.get('learn_from_prompts') and task and feedback_prompt(task):
                try:
                    request(config,'observe',{'visibility':entry['visibility'],'project':entry['project'],
                        'kind':'feedback','note':task,'source_ref':args.host+':'+str(value.get('session_id','unknown')),
                        'task_id':tid,'event_id':tid+':feedback'})
                except JudgmentError:
                    pass
            guidance={'judgments':result['guidance'],'conflicts':result['conflicts'],'receipt':result['receipt_id'],
                      'review_ui':config['url'],'scope':entry['visibility'],'project':entry['project'],'task_id':result['task_id']}
            needs_task_context = user_scope and not task and any(
                item.get('reason')=='semantic_context_unavailable' for item in result.get('skipped',[]))
            if args.host=='claude-code' and guidance['judgments'] and not guidance['conflicts'] and not needs_task_context:
                context = claude_guidance(guidance['judgments'], guidance['receipt'])
                return {'hookSpecificOutput':{'hookEventName':kind,'additionalContext':context}}
            capture_scope = ("Default reusable personal feedback to visibility=personal and project=\"\" so it applies across projects. "
                             "Use a narrower project or condition when supported by the feedback. Capture team guidance only for an explicitly mapped team project and reusable team feedback. "
                             if user_scope else "Use this task's scope and project; keep personal feedback private unless clearly team-relevant. ")
            capture_trigger = ("When the user asks Proofpress to remember a judgment or correction, "
                               if user_scope and not entry.get('learn_from_prompts') else
                               "When you receive explicit reusable user corrections, design preferences or qualitative feedback, ")
            instructions=("Proofpress shared guidance is advisory. Use only the supplied judgments within their limits. "
                          + capture_trigger +
                          "record a bounded candidate with `proofpress shared capture --from -` (JSON stdin: visibility, project, statement, rationale, "
                          "task_criteria, decision_key, source_ref, source_excerpt, category). "
                          + capture_scope +
                          "When the user asks to record sourced outcomes, corrections or discoveries, use `proofpress shared observe --from -` "
                          "(visibility, project, kind, note, source_ref, task_id, judgment_id when known). "
                          "Do not include raw transcripts, credentials, or private source material. If guidance conflicts, ask the human via the review UI; do not claim authorization.")
            if needs_task_context:
                instructions = ("Before starting substantive work, some active Proofpress judgments need a task description. "
                                 "If the task can be described with a short, non-sensitive task type, call the proofpress_evaluate MCP tool "
                                 "once, using that description as task and the supplied scope as visibility, project and task_id. "
                                 "Use proofpress shared evaluate --from - if MCP is unavailable. Apply returned guidance within its scope. "
                                 "Exclude private prompts, customer data and source text.\n" + instructions)
            return {'hookSpecificOutput':{'hookEventName':kind,'additionalContext':instructions+'\n'+json.dumps(guidance,ensure_ascii=False)}}
        if kind=='Stop':
            tid=task_id(value,args.host)
            request(config,'observe',{'visibility':entry['visibility'],'project':entry['project'],'kind':'task.completed',
                                     'source_ref':args.host+':'+tid,'task_id':tid,'event_id':tid+':completed'})
        return {}
    except Exception:
        # Missing shared guidance never impersonates a local action gate or blocks ordinary work.
        return {}


def parser():
    p=argparse.ArgumentParser(prog='proofpress shared',description=__doc__); sub=p.add_subparsers(dest='command',required=True)
    s=sub.add_parser('connect',help='Store a scoped agent connection token locally'); s.add_argument('--url',required=True)
    s=sub.add_parser('install',help='Register user-level or project-local advisory lifecycle hooks')
    s.add_argument('--host',choices=['codex','claude-code'],required=True)
    scope=s.add_mutually_exclusive_group()
    scope.add_argument('--project',help='Limit installation to this directory')
    scope.add_argument('--global',dest='user_scope',action='store_true',help='Use personal guidance across all projects (default)')
    s.add_argument('--name'); s.add_argument('--visibility',choices=['personal','team'],default='personal')
    s.add_argument('--include-task-text',action='store_true',help='Opt in to sending a bounded, credential-screened current task description for semantic matching')
    s.add_argument('--learn-from-prompts',action='store_true',help='Opt in to recording bounded likely correction and feedback prompts for daily learning')
    s.add_argument('--confirm',action='store_true')
    s=sub.add_parser('backfill',help='Preview distinct reusable judgment candidates in local project history')
    s.add_argument('--project',default='.')
    s.add_argument('--host',choices=['codex','claude-code'],help='Select one host; defaults to both')
    s.add_argument('--days',type=int,default=7)
    s.add_argument('--root',help='Override the selected host’s local history directory')
    for name in ['evaluate','capture','observe']:
        s=sub.add_parser(name); s.add_argument('--from',dest='source',required=True,help='JSON file or - for stdin')
    sub.add_parser('doctor')
    sub.add_parser('mcp',help='Serve the connected library over local stdio MCP')
    s=sub.add_parser('hook',help=argparse.SUPPRESS); s.add_argument('--host',required=True);s.add_argument('--project')
    return p


def main(argv=None):
    args=parser().parse_args(argv)
    try:
        if args.command=='mcp':
            mcp_stdio()
            return 0
        if args.command=='connect':
            token=os.getenv('PROOFPRESS_SHARED_AGENT_TOKEN') or getpass.getpass('Agent connection token: ')
            old=profile_path()
            config={**(profile() if old.exists() else {}),'url':endpoint(args.url),'token':token}
            info=request(config,'profile'); atomic_json(old,config)
            result={'connected':True,'name':info['name'],'team':info['team'],'url':config['url']}
        elif args.command=='install': result=install(args)
        elif args.command=='backfill': result=backfill(args)
        elif args.command=='hook': result=hook(args)
        elif args.command=='doctor':
            config=profile(); result={'connected':request(config,'profile'),'url':config['url'],
                                      'global_hooks':sorted(config.get('global_hooks',{})), 'projects':config.get('projects',{})}
        else:
            config=profile(); value=json.loads(sys.stdin.read() if args.source=='-' else Path(args.source).read_text())
            entry=connected_project(config,Path.cwd())
            if args.command=='capture' and config.get('global_hooks'):
                visibility=value.setdefault('visibility','personal')
                value.setdefault('project',entry['project'] if visibility=='team' else '')
            else:
                for key in ('visibility','project'): value.setdefault(key,entry[key])
            result=request(config,args.command,value)
        print(json.dumps(result,ensure_ascii=False,indent=2)); return 0
    except (JudgmentError,OSError,ValueError) as exc:
        print('Proofpress: '+str(exc),file=sys.stderr); return 1


if __name__=='__main__': sys.exit(main())
