"""Personal and team guidance for the shared dogfood service.

The shared service deliberately uses advisory AJF records. The existing local
runtime owns action verifiers and its separate human authorization boundary.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import uuid

from .model import JudgmentError, applies, canonical, digest, now, validate, validate_facts


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
    personal_auto INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS credentials (
    hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL, label TEXT NOT NULL, team INTEGER NOT NULL,
    expires TEXT, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (hash TEXT PRIMARY KEY, expires TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS revisions (
    id TEXT NOT NULL, version INTEGER NOT NULL, user_id TEXT NOT NULL REFERENCES users(id),
    visibility TEXT NOT NULL, project TEXT NOT NULL, decision_key TEXT NOT NULL,
    body TEXT NOT NULL, digest TEXT NOT NULL, source TEXT NOT NULL,
    status TEXT NOT NULL, evaluation TEXT, authority TEXT, created TEXT NOT NULL,
    PRIMARY KEY(id, version)
);
CREATE INDEX IF NOT EXISTS revisions_scope ON revisions(visibility, project, status);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
    visibility TEXT NOT NULL, project TEXT NOT NULL, kind TEXT NOT NULL,
    body TEXT NOT NULL, created TEXT NOT NULL, processed TEXT
);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
    project TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
    response TEXT, created TEXT NOT NULL
);
"""


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_id(prefix):
    return prefix + '_' + uuid.uuid4().hex


def deadline(hours):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat().replace('+00:00', 'Z')


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    value = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), 600_000).hex()
    return f'{salt}:{value}'


def text(value, name, maximum=2000, optional=False):
    if not isinstance(value, str) or len(value) > maximum or (not optional and not value.strip()):
        raise JudgmentError('Invalid ' + name)
    return value.strip()


def project_name(value):
    value = text(value, 'project', 150, True)
    if value and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:-]{0,149}', value):
        raise JudgmentError('Use a stable project identifier, such as continuara/website')
    return value


def safe_excerpt(value):
    value = text(value, 'evidence excerpt', 1500, True)
    # These are conservative checks on the necessary excerpt, not a complete DLP system.
    if re.search(r'(?i)(-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk|ghp|github_pat|xox[baprs])[-_][a-z0-9_-]{16,}|(?:api[_ -]?key|password|bearer)\s*[:=]\s*\S{8,})', value):
        raise JudgmentError('Remove credentials from evidence before sharing')
    return value


class SharedStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def count_users(self):
        return self.db.execute('SELECT count(*) FROM users').fetchone()[0]

    def register(self, name, password, invite, bootstrap_secret):
        name = text(name, 'name', 80)
        password = text(password, 'password', 200)
        if len(password) < 12:
            raise JudgmentError('Use a password of at least 12 characters')
        invite = text(invite, 'setup or invite code', 300)
        with self.transaction():
            if self.count_users() == 0:
                if not bootstrap_secret or not hmac.compare_digest(invite, bootstrap_secret):
                    raise JudgmentError('Invalid setup code')
            else:
                row = self.db.execute('SELECT expires FROM invites WHERE hash=?', (token_hash(invite),)).fetchone()
                if row is None or row['expires'] <= now():
                    raise JudgmentError('Invalid or expired invite')
                self.db.execute('DELETE FROM invites WHERE hash=?', (token_hash(invite),))
            uid = new_id('usr')
            self.db.execute('INSERT INTO users(id,name,password,created) VALUES(?,?,?,?)',
                            (uid, name, password_hash(password), now()))
        return self.credential(uid, 'session', 'Browser', True, 24)

    def login(self, name, password):
        row = self.db.execute('SELECT * FROM users WHERE name=?', (text(name, 'name', 80),)).fetchone()
        password = text(password, 'password', 200)
        if row is None:
            password_hash(password)
            raise JudgmentError('Invalid login')
        if not hmac.compare_digest(row['password'], password_hash(password, row['password'].split(':')[0])):
            raise JudgmentError('Invalid login')
        return self.credential(row['id'], 'session', 'Browser', True, 24)

    def credential(self, uid, kind, label, team, hours=None):
        secret = secrets.token_urlsafe(40)
        self.db.execute('INSERT INTO credentials VALUES(?,?,?,?,?,?,?)',
                        (token_hash(secret), uid, kind, text(label, 'label', 80), int(team),
                         deadline(hours) if hours else None, now()))
        return secret

    def identity(self, secret, kind):
        if not isinstance(secret, str) or not secret:
            return None
        row = self.db.execute('''SELECT u.id,u.name,u.personal_auto,c.kind,c.label,c.team,c.expires,c.hash
                                FROM credentials c JOIN users u ON u.id=c.user_id WHERE c.hash=? AND c.kind=?''',
                              (token_hash(secret), kind)).fetchone()
        if not row or (row['expires'] and row['expires'] <= now()):
            return None
        return dict(row)

    def agent_tokens(self, actor):
        rows=self.db.execute("SELECT hash,label,team,created FROM credentials WHERE user_id=? AND kind='agent'",(actor['id'],))
        return [dict(row) for row in rows]

    def revoke_token(self, actor, identifier):
        if actor['kind']!='session': raise JudgmentError('Human account required')
        self.db.execute("DELETE FROM credentials WHERE hash=? AND kind='agent' AND user_id=?",(identifier,actor['id']))

    def invite(self):
        secret = secrets.token_urlsafe(32)
        self.db.execute('INSERT INTO invites VALUES(?,?)', (token_hash(secret), deadline(24)))
        return secret

    def setting(self, key, default=''):
        row = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row['value'] if row else default

    def set_policy(self, actor, personal, team):
        if actor['kind'] != 'session':
            raise JudgmentError('A human account must configure automatic learning')
        with self.transaction():
            self.db.execute('UPDATE users SET personal_auto=? WHERE id=?', (int(personal), actor['id']))
            self.db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            ('team_auto', '1' if team else '0'))
            self._event(actor, 'personal', '', 'policy.changed', {'enabled': personal})
            self._event(actor, 'team', '', 'policy.changed', {'enabled': team})

    def policy(self, user_id, visibility):
        if visibility == 'team':
            enabled = self.setting('team_auto') == '1'
        else:
            row = self.db.execute('SELECT personal_auto FROM users WHERE id=?', (user_id,)).fetchone()
            enabled = bool(row and row['personal_auto'])
        history_visibility = 'team' if visibility == 'team' else 'personal'
        row = self.db.execute('''SELECT id FROM events WHERE kind='policy.changed' AND visibility=?
            AND (?='team' OR user_id=?) ORDER BY created DESC LIMIT 1''', (history_visibility, visibility, user_id)).fetchone()
        return {'enabled': enabled, 'visibility': visibility, 'version': row['id'] if row else None}

    def require_visibility(self, actor, value):
        if value not in {'personal', 'team'} or (value == 'team' and not actor['team']):
            raise JudgmentError('This connection cannot access the requested scope')
        return value

    def visible(self, actor, visibility=None, active=False, project=None):
        filters = ['((visibility=\'personal\' AND user_id=?) OR (visibility=\'team\' AND ?=1))']
        args = [actor['id'], int(actor['team'])]
        if visibility == 'personal':
            filters.append("visibility='personal'")
        if active:
            filters.append("status='active'")
        if project is not None:
            filters.append("(project='' OR project=?)")
            args.append(project)
        rows = self.db.execute('SELECT * FROM revisions WHERE ' + ' AND '.join(filters) + ' ORDER BY created DESC', args)
        return [self.unpack(row) for row in rows]

    @staticmethod
    def unpack(row):
        result = dict(row)
        for name in ('body', 'source', 'evaluation', 'authority'):
            result[name] = json.loads(result[name]) if result[name] else None
        return result

    def _event(self, actor, visibility, project, kind, body, event_id=None):
        event_id = event_id or new_id('evt')
        payload = canonical(body)
        previous = self.db.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
        if previous:
            if (previous['user_id'], previous['visibility'], previous['project'], previous['kind'], previous['body']) != (
                    actor['id'], visibility, project, kind, payload):
                raise JudgmentError('Event ID was already used for another event')
            return event_id
        self.db.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?,NULL)',
                        (event_id, actor['id'], visibility, project, kind, payload, now()))
        return event_id

    def capture(self, actor, value):
        visibility = self.require_visibility(actor, value.get('visibility', 'personal'))
        project = project_name(value.get('project', ''))
        if visibility == 'team' and not project:
            raise JudgmentError('Shared judgments need an explicit team project')
        statement = text(value.get('statement'), 'statement', 1000)
        rationale = text(value.get('rationale', ''), 'rationale', 1000, True)
        criteria = text(value.get('task_criteria', ''), 'task criteria', 600, True)
        ref = text(value.get('source_ref'), 'source reference', 300)
        excerpt = safe_excerpt(value.get('source_excerpt', ''))
        limits = value.get('limits', ['Advisory only within the recorded project and condition.'])
        if not isinstance(limits, list) or not 1 <= len(limits) <= 12:
            raise JudgmentError('Invalid limits')
        limits = [text(v, 'limit', 400) for v in limits]
        facts = value.get('conditions', {})
        validate_facts(facts)
        decision_key = text(value.get('decision_key', '') or digest(statement)[7:31], 'decision key', 100)
        category = text(value.get('category', 'preference'), 'category', 40)
        if category not in {'preference', 'practice', 'principle', 'other'}:
            raise JudgmentError('Unsupported category')
        source = {'ref': ref, 'excerpt': excerpt, 'reported_by': actor['label'], 'category': category,
                  'source_type': 'human_direct' if actor['kind']=='session' else 'agent_reported'}
        body = {'ajf_version': '0.4-draft', 'id': new_id('jgm'), 'version': 1,
                'name': statement[:100], 'description': statement,
                'judgment': {'kind': 'conditional_guidance', 'statement': statement, 'rationale': rationale or None},
                'applicability': {'scope': project or 'personal', 'when': [{'field': k, 'equals': v} for k,v in facts.items()],
                                  'limits': limits},
                'provenance': {'origin': 'human_guidance' if actor['kind']=='session' else 'agent_judgment',
                               'recorded_by': actor['id'], 'recorded_at': now(),
                               'capture_method': 'explicit' if actor['kind']=='session' else 'extracted',
                               'source_refs': [ref]}, 'evidence': [{'reference': ref, 'role': 'supports'}], 'links': []}
        if criteria:
            body['applicability']['task_criteria'] = criteria
        with self.transaction():
            previous = value.get('revises')
            if previous:
                history = [x for x in self.visible(actor) if x['id']==previous and x['visibility']==visibility
                           and x['project']==project]
                if not history:
                    raise JudgmentError('Cannot revise an unavailable judgment')
                head = max(history, key=lambda x: x['version'])
                existing = head
                if head['status'] == 'rejected':
                    existing = next((x for x in history if x['status']=='active'), None)
                if not existing or existing['status'] not in {'active','pending'} or value.get('base_digest') != existing['digest']:
                    raise JudgmentError('Judgment changed; re-read the current version')
                body['id'] = previous
                body['version'] = head['version'] + 1
                # AJF links track allocated versions even when editing resumes from an older active base.
                body['links'] = [{'relation':'revises','id':previous,'version':head['version'],'digest':head['digest']}]
                decision_key = existing['decision_key']
                if actor['kind'] != 'session':
                    original = existing['body']['applicability']
                    inherited_facts = {item['field']:item['equals'] for item in original['when']}
                    if any(field in inherited_facts and canonical(inherited_facts[field]) != canonical(fact)
                           for field, fact in facts.items()):
                        raise JudgmentError('An automated revision cannot change an inherited condition')
                    merged_facts = {**inherited_facts, **facts}
                    body['applicability']['when'] = [{'field':field,'equals':fact} for field,fact in merged_facts.items()]
                    merged_limits = list(dict.fromkeys(original['limits'] + (limits if 'limits' in value else [])))
                    if len(merged_limits) > 12:
                        raise JudgmentError('Too many combined limits; review this revision manually')
                    body['applicability']['limits'] = merged_limits
                    for field in ('valid_from', 'valid_until'):
                        if field in original:
                            body['applicability'][field] = original[field]
                    if original.get('task_criteria'):
                        if criteria and criteria != original['task_criteria']:
                            raise JudgmentError('Review changes to inherited task criteria manually')
                        body['applicability']['task_criteria'] = original['task_criteria']
            else:
                for item in self.visible(actor, visibility, project=project):
                    if (item['visibility']==visibility and item['project']==project and item['status'] in {'active','pending'}
                            and item['body']['judgment']['statement']==statement
                            and item['body']['applicability']==body['applicability']):
                        return {'id':item['id'],'version':item['version'],'status':item['status'],'duplicate':True}
            validate(body)
            self.db.execute('INSERT INTO revisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                            (body['id'], body['version'], actor['id'], visibility, project, decision_key, canonical(body),
                             digest(body), canonical(source), 'pending', None, None, now()))
            self._event(actor, visibility, project, 'judgment.captured', {'id':body['id'],'version':body['version'],
                        'digest':digest(body)})
        return {'id':body['id'],'version':body['version'],'status':'pending','digest':digest(body)}

    def candidate_set(self, actor, row):
        # Personal advice can be used alongside team advice. Team admission only
        # considers team records, and visible() still isolates other users' personal records.
        return [x for x in self.visible(actor, active=True, project=row['project'] or None)
                if x['id'] != row['id'] and (row['visibility']=='personal' or x['visibility']=='team')]

    def apply_evaluation(self, row, model_result, policy, compared):
        with self.transaction():
            current = self.db.execute('SELECT * FROM revisions WHERE id=? AND version=?',(row['id'],row['version'])).fetchone()
            head = self.db.execute('SELECT max(version) FROM revisions WHERE id=?', (row['id'],)).fetchone()[0]
            if not current or current['status'] != 'pending' or current['digest'] != row['digest'] or head != row['version']:
                return False
            if (json.loads(current['evaluation']) if current['evaluation'] else None) != row['evaluation']:
                return False
            actor = {'id':row['user_id'],'team':True,'label':'Learning worker','kind':'system'}
            active = self.candidate_set(actor, row)
            if (self.policy(row['user_id'],row['visibility']) != policy or
                    [(x['id'],x['digest']) for x in active] != compared):
                return False
            conflict = any(x['decision_key']==row['decision_key'] and x['body']['judgment']['statement']!=row['body']['judgment']['statement'] for x in active)
            status = 'active' if policy['enabled'] and policy['version'] and model_result.get('choice')=='supported' and not conflict else 'pending'
            authority = {'kind':'configured_policy','policy':policy,'candidate_digest':row['digest'],'evaluation_digest':digest(model_result)} if status=='active' else None
            self.db.execute('UPDATE revisions SET status=?, evaluation=?, authority=? WHERE id=? AND version=?',
                            (status, canonical(model_result), canonical(authority) if authority else None, row['id'],row['version']))
            if status=='active':
                self.db.execute("UPDATE revisions SET status='superseded' WHERE id=? AND version<? AND status='active'",(row['id'],row['version']))
                self._event(actor,row['visibility'],row['project'],'judgment.auto_enabled',{'id':row['id'],'version':row['version'],'policy':policy})
            return status=='active'

    def review(self, actor, jid, version, expected_digest, choice):
        if actor['kind']!='session' or choice not in {'approve','reject','withdraw'}:
            raise JudgmentError('Human review is required')
        with self.transaction():
            item = next((x for x in self.visible(actor) if x['id']==jid and x['version']==version),None)
            if not item or item['digest']!=expected_digest:
                raise JudgmentError('Judgment changed or is unavailable')
            if choice=='withdraw':
                if item['status']!='active': raise JudgmentError('Only active judgments may be withdrawn')
                status = 'withdrawn'
            else:
                if item['status']!='pending': raise JudgmentError('Only pending judgments may be reviewed')
                status = 'active' if choice=='approve' else 'rejected'
                if choice=='approve':
                    head = self.db.execute('SELECT max(version) FROM revisions WHERE id=?',(jid,)).fetchone()[0]
                    if head!=version: raise JudgmentError('Review the latest revision')
            authority = {'kind':'human_reviewed','user_id':actor['id'],'at':now(),'decision':choice}
            self.db.execute('UPDATE revisions SET status=?,authority=? WHERE id=? AND version=?',(status,canonical(authority),jid,version))
            if status=='active':
                self.db.execute("UPDATE revisions SET status='superseded' WHERE id=? AND version<? AND status='active'",(jid,version))
            self._event(actor,item['visibility'],item['project'],'judgment.'+status,{'id':jid,'version':version,'digest':expected_digest})
        return {'id':jid,'status':status}

    def observation(self, actor, value):
        visibility = self.require_visibility(actor, value.get('visibility','personal'))
        project = project_name(value.get('project',''))
        if visibility=='team' and not project:
            raise JudgmentError('Shared observations need an explicit team project')
        kind = value.get('kind')
        if kind not in {'feedback','correction','outcome','discovery','task.completed'}:
            raise JudgmentError('Unknown observation type')
        note = safe_excerpt(value.get('note',''))
        ref = text(value.get('source_ref'), 'source reference',300)
        related = value.get('judgment_id')
        if related and not any(x['id']==related and x['visibility']==visibility for x in self.visible(actor)):
            raise JudgmentError('Unavailable related judgment in this scope')
        body = {'note':note,'source_ref':ref,'judgment_id':related,
                'task_id':text(value.get('task_id',''),'task id',200,True)}
        key = value.get('event_id')
        if key:
            key = 'evt_'+digest([actor['id'],text(key,'event id',200)])[7:39]
        with self.transaction():
            eid = self._event(actor,visibility,project,'observation.'+kind,body,key)
        return {'event_id':eid,'status':'recorded'}

    def evaluate(self, actor, value, semantic_match):
        visibility = self.require_visibility(actor, value.get('visibility','personal'))
        project = project_name(value.get('project',''))
        facts = value.get('facts',{})
        validate_facts(facts)
        task = safe_excerpt(value.get('task',''))
        task_id = text(value.get('task_id','') or new_id('task'),'task id',200)
        records = self.visible(actor, visibility, active=True, project=project)
        matches, skipped = [], []
        for row in records:
            record = row['body']
            reason = applies(record, record['applicability']['scope'], facts)
            if reason:
                skipped.append({'id':row['id'],'reason':reason}); continue
            if record['applicability'].get('task_criteria'):
                if not task or not self.policy(row['user_id'],row['visibility'])['enabled']:
                    skipped.append({'id':row['id'],'reason':'semantic_context_unavailable'}); continue
                result = semantic_match(record, task)
                if result.get('choice')!='apply':
                    skipped.append({'id':row['id'],'reason':result.get('choice','unknown')}); continue
            matches.append(row)
        conflicts, selected = [], []
        for key in sorted({x['decision_key'] for x in matches}):
            group = [x for x in matches if x['decision_key']==key]
            if len({x['body']['judgment']['statement'] for x in group})<=1:
                selected.extend(group); continue
            refs = [{'id':x['id'],'version':x['version'],'digest':x['digest'],'statement':x['body']['judgment']['statement']} for x in group]
            request_id = 'req_'+digest([actor['id'],project,task_id,key,refs])[7:39]
            with self.transaction():
                self.db.execute('INSERT OR IGNORE INTO requests VALUES(?,?,?,?,?,?,?)',
                                (request_id,actor['id'],project,canonical({'task_id':task_id,'options':refs}), 'pending',None,now()))
                request = self.db.execute('SELECT * FROM requests WHERE id=?',(request_id,)).fetchone()
            response = json.loads(request['response']) if request['response'] else None
            if response:
                selected.extend(x for x in group if x['id']==response['choice'] and x['digest']==response['digest'])
            else:
                conflicts.append({'request_id':request_id,'options':refs})
        guidance = [{'id':x['id'],'version':x['version'],'digest':x['digest'],'visibility':x['visibility'],
                     'statement':x['body']['judgment']['statement'],'rationale':x['body']['judgment']['rationale'],
                     'limits':x['body']['applicability']['limits']} for x in selected]
        with self.transaction():
            current = {(x['id'],x['digest']) for x in self.visible(actor,visibility,active=True,project=project)}
            guidance = [x for x in guidance if (x['id'],x['digest']) in current]
            eid = self._event(actor,'personal',project,'guidance.supplied',{'task_id':task_id,'guidance':[{'id':x['id'],'version':x['version'],'digest':x['digest']} for x in guidance],
                            'conflicts':[x['request_id'] for x in conflicts],'skipped':skipped})
        return {'task_id':task_id,'receipt_id':eid,'guidance':guidance,'conflicts':conflicts,'skipped':skipped,
                'boundary':'Advisory guidance only; no authorization or evidence of adherence.'}

    def resolve(self, actor, request_id, choice, expected_digest):
        if actor['kind']!='session': raise JudgmentError('Human decision required')
        with self.transaction():
            row = self.db.execute('SELECT * FROM requests WHERE id=? AND user_id=?',(request_id,actor['id'])).fetchone()
            if not row or row['status']!='pending': raise JudgmentError('Unknown or resolved request')
            item = next((x for x in json.loads(row['body'])['options'] if x['id']==choice and x['digest']==expected_digest),None)
            if not item: raise JudgmentError('Invalid choice')
            if not any(x['id']==choice and x['digest']==expected_digest for x in self.visible(actor,active=True)):
                raise JudgmentError('Judgment is no longer active')
            self.db.execute("UPDATE requests SET status='resolved',response=? WHERE id=?",(canonical({'choice':choice,'digest':expected_digest,'at':now(),'user':actor['id']}),request_id))
        return {'request_id':request_id,'status':'resolved'}

    def activity(self, actor):
        rows = self.db.execute('''SELECT event.id,event.kind,event.visibility,event.project,event.created,event.body,users.name
            FROM events event JOIN users ON users.id=event.user_id WHERE (event.visibility='personal' AND event.user_id=?)
            OR (event.visibility='team' AND ?=1) ORDER BY event.created DESC LIMIT 100''',(actor['id'],int(actor['team'])))
        return [{**dict(r),'body':json.loads(r['body'])} for r in rows]

    def pending_requests(self, actor):
        return [{**dict(r),'body':json.loads(r['body'])} for r in self.db.execute("SELECT * FROM requests WHERE user_id=? AND status='pending' ORDER BY created DESC",(actor['id'],))]
