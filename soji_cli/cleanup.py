"""Reviewed plans, fresh guard checks, identity-bound moves, journal and undo.
The analysis process never deletes. Only explicit `clean PLAN --apply` mutates
candidate data. No backend or license circumvention is involved.
"""
from __future__ import annotations
import dataclasses
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import time
import uuid
from .util import atomic_json,inside,command


TRASH_NOTICE='Undo works only while the items are still in the Trash. Once the Trash is emptied (by you, or by macOS after 30 days), they cannot be restored.'
# Legacy journal messages written before stable refusal codes were recorded.
LIVE_USE_REASONS=('File open or process working in this folder','Owning application is running','Running: ',
                  'A running program is installed here','Codex session has a writer lock','Codex writer locks unreadable',
                  'Coding agent or editor used this project recently','Codex is running and this session changed recently',
                  'Claude Code is running and this session changed recently',
                  'Contents changed since analysis','identity changed','Identity changed','Target or parent changed',
                  'Session members changed','Target changed before operation')
LIVE_USE_HOLD=86400
from .safety import HIGH_RISK_GROUPS, staged_ancestor, SafetyRefusal, STAGED_PREFIX


def refusal_code(error):
    if isinstance(error,SafetyRefusal):return error.code
    return None

def legacy_refusal_code(error):
    return 'active-use' if any(r in str(error) for r in LIVE_USE_REASONS) else None


def validate_history_record(entry):
    """Every clock usable by cooldown arithmetic must be finite, never bool."""
    members=entry.get('members',[])
    if not isinstance(members,list):raise ValueError('Invalid refusal history members')
    for record in [entry,*members]:
        if not isinstance(record,dict) or not isinstance(record.get('path'),str):
            raise ValueError('Invalid refusal history record')
        for field in ('at','refusalAt'):
            if field not in record:continue  # legacy members inherit the entry clock
            value=record[field]
            try:valid=type(value) in (int,float) and math.isfinite(value)
            except OverflowError:valid=False
            if not valid:raise ValueError('Invalid refusal history timestamp: '+field)


def reject_json_constant(value):
    raise ValueError('Invalid JSON numeric constant: '+value)


def soji_version():
    from . import __version__
    return __version__


def policy_record(f,mode,now=None,source='fresh'):
    """Audit record of the rule, threshold and reason a row was judged by."""
    get=(lambda k,d=None:f.get(k,d)) if isinstance(f,dict) else (lambda k,d=None:getattr(f,k,d))
    levels=get('levels')
    if isinstance(levels,dict):
        threshold={'basis':'levels','hours':levels.get(mode),'levels':{k:v for k,v in levels.items() if k in ('careful','balanced','aggressive')}}
        reason=levels.get('reason')
    else:
        threshold={'basis':'rule','minIdleHours':(get('rule_min_hours') or {}).get(mode),
                   'minProjectIdleHours':(get('rule_project_min_hours') or {}).get(mode),
                   'ruleLevel':get('rule_level'),'projectIdleHours':get('project_idle_hours')}
        reason=get('rule_early_reason') or get('smart_rule') or f"{get('label')} rule ({get('hint_id')}): age and guard checks only"
    agent=next((e.get('judgment') for e in reversed(get('evidence',[]) or []) if e.get('check')=='agent'),None)
    if isinstance(agent,dict):reason=(get('levels') or {}).get('reason') or agent.get('reason') or reason
    decision=get('decision')
    if not isinstance(f,dict) and now is not None:decision=f.decide(mode,now)[1]
    return {'source':source,'rule':get('hint_id'),'label':get('label'),'group':get('group'),'mode':mode,
            'threshold':threshold,'reason':reason,'decision':decision,'matchedPattern':get('matched_pattern'),
            **({'findingSource':get('source'),'recommendation':get('recommendation'),'confidence':get('confidence'),'agentJudgment':agent} if isinstance(agent,dict) else {})}


# Rollback outcomes where a staged .soji-removing-* object was left in place.
ROLLBACK_KEPT=('conflict','refused','unavailable','failed')


def recoverability(entry):
    """Whether a journal entry (or member) can still be undone."""
    status=entry.get('status');method=entry.get('method')
    if entry.get('rollback') in ROLLBACK_KEPT:
        if entry.get('stagedPath'):return 'staged copy kept for manual review: '+str(entry.get('stagedPath'))
        if entry.get('trashedTo'):return 'trashed copy kept for manual review: '+str(entry.get('trashedTo'))
        return 'rollback copy kept for manual review'
    if entry.get('rollback')=='restored-other-identity':return 'not removed (rollback restored a different object to the original path)'
    if status=='restored':return 'restored'
    if status not in ('done','partial'):return None
    if method=='permanent' or entry.get('stagedName'):return 'unrecoverable (removed permanently)'
    if method!='trash':return 'not a Trash move'
    target=entry.get('trashedTo')
    if not target:return 'unrecoverable (no Trash location recorded)'
    try:current=file_identity(target)
    except FileNotFoundError:return 'unrecoverable (Trash emptied)'
    except OSError:return 'Trash unreadable; status unknown'
    expected=entry.get('trashedIdentity')
    if not expected:return 'Trash identity unrecorded; status unknown'
    if not same_trash_identity(current,expected):return 'Trash item replaced or changed; not recoverable by Sōji'
    return 'recoverable while in Trash'


from .identity import file_identity, same_trash_identity, digest


def create_plan(scanner,mode,paths=None,method='trash',extra_warnings=(),**metadata):
    selected=[f for f in scanner.decisions(mode) if f.selected and (paths is None or f.path in paths)]
    items=[]
    for f in selected:
        if not f.identity:continue
        items.append({'path':f.path,'identity':f.identity,'size':f.size,'newest':f.newest,'files':f.files,'hint':f.hint_id,'group':f.group,'action':({} if method=='trash' and f.action.get('kind')=='official-command' else f.action),'method':method,'finding':dataclasses.asdict(f),
                      **({'members':[{'path':m['path'],'role':m['role'],'identity':m['identity'],'size':m['size'],'files':m['files'],'newest':m['newest']} for m in f.members]} if f.members else {})})
    risky=sorted({f.group for f in selected if f.group in HIGH_RISK_GROUPS})
    no_vcs=[f.path for f in selected if f.group=='Project dependencies' and not any(e.get('check')=='git' and (e.get('state') or {}).get('repository') for e in f.evidence)]
    extra=[]
    if risky:extra.append('High-risk groups selected: '+', '.join(risky)+'. Software may need reinstalling or rebuilding.')
    if no_vcs:extra.append(f'{len(no_vcs)} dependency folder(s) outside a VCS checkout: review them before applying.')
    from .plans import build_plan
    return build_plan(items=items,roots=scanner.roots,home=scanner.home,mode=mode,method=method,protected=scanner.protected,warnings=['Review paths before applying. Trash is reversible while its item exists; permanent cleanup is not.',TRASH_NOTICE,*extra,*extra_warnings],**metadata)


def validate_plan(plan):
    if not isinstance(plan,dict) or plan.get('format')!='soji-clean-plan/1':raise ValueError('Unsupported plan')
    copy=dict(plan);expected=copy.pop('digest',None)
    if expected!=digest(copy):raise ValueError('Plan contents changed; generate a new plan')
    if time.time()-plan['createdAt']>3600:raise ValueError('Plan expired; rescan and create a fresh plan')
    from .plans import resource_identity
    keys=[resource_identity(x) for x in plan['items']]
    if len(keys)!=len(set(keys)):raise ValueError('Duplicate cleanup actions')
    by_path={}
    for item in plan['items']:by_path.setdefault(item['path'],[]).append(item)
    for path,items in by_path.items():
        if len(items)>1 and not all(i.get('action',{}).get('kind')=='document-version' and i['action'].get('document')==path for i in items):
            raise ValueError('Duplicate plan paths')
    paths=set(by_path)
    for item in plan['items']:
        if 'members' not in item:continue
        session_members(item)
        for m in item['members']:
            if m['path']!=item['path']:
                if m['path'] in paths:raise ValueError('Duplicate plan paths')
                paths.add(m['path'])
    # Check ancestors rather than every pair (millions of pairs for session batches).
    normalized={os.path.abspath(p).replace('//','/') for p in paths}
    if len(normalized)!=len(paths):raise ValueError('Overlapping cleanup targets')
    for path in normalized:
        parent=os.path.dirname(path)
        while parent!=path:
            if parent in normalized:raise ValueError('Overlapping cleanup targets')
            path,parent=parent,os.path.dirname(parent)
    return plan


SESSION_SIDECARS=('subagents','tool-results')


def session_members(item):
    """Structural check: transcript plus only its own sidecar folders."""
    members=item.get('members')
    if not isinstance(members,list) or not members:raise ValueError('Compound session has no members')
    path=item['path']
    if item.get('hint')!='claude-sessions' or not path.endswith('.jsonl'):raise ValueError('Compound members are only supported for Claude sessions')
    allowed={path}|{path[:-len('.jsonl')]+'/'+name for name in SESSION_SIDECARS}
    seen=[m.get('path') for m in members]
    if seen[0]!=path or len(seen)!=len(set(seen)) or not set(seen)<=allowed:raise ValueError('Compound session members are not the transcript and its sidecars')
    if any(part.casefold() in ('memory','memories') for p in seen for part in Path(p).parts):raise ValueError('Memory folders are never session members')
    return members


def parent_fd(path):
    """Open each parent component without following symlinks."""
    p=Path(os.path.abspath(path));fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY)
    try:
        for part in p.parent.parts[1:]:
            nxt=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=nxt
        return fd
    except BaseException:os.close(fd);raise


def _target_identity(fd,name):
    st=os.stat(name,dir_fd=fd,follow_symlinks=False)
    parent=os.fstat(fd)
    return st,{'device':st.st_dev,'inode':st.st_ino,'type':stat.S_IFMT(st.st_mode),
               'parentDevice':parent.st_dev,'parentInode':parent.st_ino,
               'mtimeNs':st.st_mtime_ns,'ctimeNs':st.st_ctime_ns}


def _assert_no_memory_in_open_dir(root_fd,max_entries=100000):
    """Verify an open Claude sidecar directory is flat (no nested dirs, no memory) and unchanged during scan.

    Holding sidecars with any nested directory eliminates multi-directory TOCTOU
    races: when a sidecar contains only non-directory entries, any concurrent
    creation of a `memory/` folder or subdirectory mutates `root_fd` directly
    and is caught atomically by `fstat(root_fd)`.
    """
    before=os.fstat(root_fd)
    before_key=(before.st_dev,before.st_ino,before.st_mtime_ns,before.st_ctime_ns)
    try:
        with os.scandir(root_fd) as it:
            names=[e.name for e in it]
    except OSError as exc:
        raise SafetyRefusal('Session sidecar memory check incomplete; cleanup blocked','members-changed') from exc
    if len(names)>max_entries:
        raise SafetyRefusal('Session sidecar memory check incomplete; cleanup blocked','members-changed')
    for child_name in names:
        if child_name.casefold() in ('memory','memories'):
            raise SafetyRefusal('Contains agent memory; never cleaned automatically','members-changed')
        try:st=os.stat(child_name,dir_fd=root_fd,follow_symlinks=False)
        except OSError as exc:
            raise SafetyRefusal('Session sidecar memory check incomplete; cleanup blocked','members-changed') from exc
        if stat.S_ISDIR(st.st_mode):
            raise SafetyRefusal('Session sidecar contains nested directory; never cleaned automatically','members-changed')
    after=os.fstat(root_fd)
    if (after.st_dev,after.st_ino,after.st_mtime_ns,after.st_ctime_ns)!=before_key:
        raise SafetyRefusal('Session sidecar changed during memory check','members-changed')


def assert_no_memory_descendants(fd,name,max_entries=100000):
    """Descriptor-relative check that a session sidecar contains no memory/memories entry and did not mutate during scan."""
    if name.casefold() in ('memory','memories'):
        raise SafetyRefusal('Contains agent memory; never cleaned automatically','members-changed')
    try:st=os.stat(name,dir_fd=fd,follow_symlinks=False)
    except OSError as exc:raise SafetyRefusal('Session sidecar memory check incomplete; cleanup blocked','members-changed') from exc
    if not stat.S_ISDIR(st.st_mode):return
    try:child_fd=os.open(name,os.O_RDONLY|os.O_DIRECTORY|getattr(os,'O_NOFOLLOW',0),dir_fd=fd)
    except OSError as exc:raise SafetyRefusal('Session sidecar memory check incomplete; cleanup blocked','members-changed') from exc
    try:
        actual=os.fstat(child_fd)
        if (actual.st_dev,actual.st_ino)!=(st.st_dev,st.st_ino):
            raise SafetyRefusal('Session sidecar changed during memory check','members-changed')
        _assert_no_memory_in_open_dir(child_fd,max_entries=max_entries)
        post=os.stat(name,dir_fd=fd,follow_symlinks=False)
        if (post.st_dev,post.st_ino,post.st_mtime_ns,post.st_ctime_ns)!=(actual.st_dev,actual.st_ino,actual.st_mtime_ns,actual.st_ctime_ns):
            raise SafetyRefusal('Session sidecar changed during memory check','members-changed')
    finally:os.close(child_fd)


def remove_at(fd,name,expected=None,device=None,reject_memory=False,_depth=0):
    """Descriptor-relative recursive removal; symlinks are unlinked, never followed."""
    if reject_memory and name.casefold() in ('memory','memories'):
        raise SafetyRefusal('Contains agent memory; never cleaned automatically','members-changed')
    s=os.stat(name,dir_fd=fd,follow_symlinks=False)
    if expected and (s.st_dev,s.st_ino)!=expected:raise SafetyRefusal('Removal identity changed','identity-changed')
    if device is None:device=s.st_dev
    if s.st_dev!=device:raise ValueError('Removal crosses a mount boundary')
    if stat.S_ISDIR(s.st_mode):
        if reject_memory and _depth>0:
            raise SafetyRefusal('Session sidecar contains nested directory; never cleaned automatically','members-changed')
        child=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
        try:
            actual=os.fstat(child)
            if (actual.st_dev,actual.st_ino)!=(s.st_dev,s.st_ino):raise ValueError('Directory changed while opening')
            for entry in os.listdir(child):remove_at(child,entry,device=device,reject_memory=reject_memory,_depth=_depth+1)
        finally:os.close(child)
        after=os.stat(name,dir_fd=fd,follow_symlinks=False)
        if (after.st_dev,after.st_ino)!=(s.st_dev,s.st_ino):raise ValueError('Directory name changed before removal')
        os.rmdir(name,dir_fd=fd)
    else:os.unlink(name,dir_fd=fd)

def compound_status(entry):
    """Summarize member outcomes without ever claiming partial success as done."""
    members=entry['members'];done=[m for m in members if m['status'] in ('done','restored')]
    uncertain=[m for m in members if m['status']=='prepared']
    if any(m.get('partialDeletionPossible') for m in members):entry['partialDeletionPossible']=True
    if len(done)==len(members):
        entry['status']='done';entry['method']=members[0].get('method',entry.get('method'));entry.pop('error',None)
    elif uncertain:
        entry['status']='prepared';entry['error']=f'Session member outcome uncertain: {len(done)} of {len(members)} members cleaned'
    elif done or entry.get('partialDeletionPossible'):
        entry['status']='partial';entry['partial']=True
        failed=next((m for m in members if m['status']=='failed'),None)
        entry['error']=f'Partial session cleanup: {len(done)} of {len(members)} members cleaned'+(f'; {failed["path"]}: {failed.get("error")}' if failed else '')
    else:
        entry['status']='failed';failed=next((m for m in members if m.get('error')),{})
        entry['error']=failed.get('error','No session member was cleaned')
    return entry


class Cleaner:
    def __init__(self,state,*,context=True,trash_directory=None,eligibility=None):
        self.state=Path(state).expanduser().resolve();self.state.mkdir(parents=True,exist_ok=True)
        self.journal=self.state/'journal.jsonl';self.context=context;self.trash_directory=trash_directory
        self.eligibility=eligibility
        self._batch=None

    def checkpoint(self,entry):
        try:self.append(entry)
        except Exception as exc:
            entry['journalError']=str(exc)
            raise

    def append(self,entry):
        fd=os.open(self.journal,os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_NOFOLLOW,0o600)
        try:
            with os.fdopen(fd,'a') as f:f.write(json.dumps(entry)+'\n');f.flush();os.fsync(f.fileno())
        except BaseException:raise
    def live_use_refusal(self,path):
        """Recent journal refusal of `path` for live use, or None."""
        batch=self._batch
        refusals=batch.get('refusals') if batch is not None else None
        if refusals is None:
            refusals={}
            now=time.time()
            for e in self.entries(strict=True):
                for rec in [e,*e.get('members',[])]:
                    error=rec.get('error') or '';at=rec.get('refusalAt',rec.get('at',e.get('at',0)))
                    if rec.get('status')=='failed' and now-at<LIVE_USE_HOLD and (rec.get('refusalCode') or ('refusalCode' not in rec and legacy_refusal_code(error))):
                        if at>refusals.get(rec['path'],(0,''))[0]:refusals[rec['path']]=(at,error)
            if batch is not None:batch['refusals']=refusals
        return max((v for p,v in refusals.items() if inside(path,p) or inside(p,path)),default=None)
    def fresh(self,item,plan):
        from .engine import Scanner
        path=item['path'];self._fresh_finding=None;self._fresh_policy=None
        staged=staged_ancestor(path)
        if staged:raise SafetyRefusal('Sōji staged object requires manual review: '+staged,'staged-copy')
        from .safety import agent_worktree_boundary, WORKTREE_DISABLED
        if (item.get('action') or {}).get('kind')=='git-worktree' or item.get('group')=='Agent worktrees' or agent_worktree_boundary(path,plan['home']):
            raise ValueError(WORKTREE_DISABLED)
        refused=self.live_use_refusal(path)
        if refused:
            hours=(time.time()-refused[0])/3600
            raise SafetyRefusal(f'In use {hours:.1f} h ago ({refused[1].removeprefix("Fresh guards refuse: ")}); skipped for 24 h rather than retried until a momentary check passes',at=refused[0])
        if not any(inside(path,r) for r in plan['roots']):raise ValueError('Outside scan roots')
        if path in plan['roots']:raise ValueError('Refusing a scan root itself')
        uninstall_action=(item.get('action') or {}).get('kind')=='uninstall'
        native_action=(item.get('action') or {}).get('kind') in ('document-version','simulator-runtime')
        if not inside(path,plan['home']) and not native_action and not uninstall_action:raise ValueError('System/outside-home filesystem cleanup is not enabled')
        if inside(path,str(self.state)):raise ValueError('Cannot clean own state')
        if any(inside(path,p) or inside(p,path) for p in plan.get('protected',[])):raise ValueError('Protected path overlap')
        identity=file_identity(path)
        if identity!=item['identity']:raise SafetyRefusal('File or parent identity changed since analysis','identity-changed')
        members=session_members(item) if 'members' in item else None
        for m in members or ():
            if any(inside(m['path'],p) or inside(p,m['path']) for p in plan.get('protected',[])):raise ValueError('Protected path overlap')
            try:current=file_identity(m['path'])
            except OSError:raise ValueError('Session member missing since analysis: '+m['path'])
            if current!=m['identity']:raise SafetyRefusal('Session member identity changed since analysis: '+m['path'],'identity-changed')
        if (uninstall_action or native_action) and stat.S_ISDIR(identity['type']):
            # These paths return before Scanner measurement. Protect staged
            # copies here too, with an incomplete inventory treated as unknown.
            seen=0
            def unreadable(error):raise SafetyRefusal('Staged-copy inventory unreadable; cleanup blocked','staged-unknown') from error
            for folder,dirs,files in os.walk(path,followlinks=False,onerror=unreadable):
                seen+=len(dirs)+len(files)
                if seen>100000:raise SafetyRefusal('Staged-copy inventory incomplete; cleanup blocked','staged-unknown')
                if any(name.startswith(STAGED_PREFIX) for name in [*dirs,*files]):
                    raise SafetyRefusal('Contains a Sōji staged object; review with `soji recover`','staged-copy')
        if uninstall_action:
            from .uninstall import verify_uninstall
            evidence=verify_uninstall(item,plan['home'])
            self._fresh_policy={'source':'fresh','verifier':'uninstall','rule':'explicit-uninstall','mode':plan.get('mode'),'threshold':None,'reason':'Fresh app identity, running-app availability and attribution verified','evidence':evidence}
            return identity
        if native_action:
            from .nativeplans import verify_native
            evidence=verify_native(item)
            self._fresh_policy={'source':'fresh','verifier':item['action']['kind'],'rule':item.get('hint') or item['action']['kind'],'mode':plan.get('mode'),'threshold':None,'reason':'Fresh native catalog eligibility verified','evidence':evidence}
            return identity
        from .revalidation import RevalidationContext,TargetSpec
        result=Scanner.revalidate_target(TargetSpec(item,plan),RevalidationContext(self.context,self._batch if self._batch is not None else {})).require()
        scan,f=result.scanner,result.finding
        self._fresh_finding=f
        return identity
    def apply(self,plan,*,permanent=False,execute_tools=False,progress=None):
        # An outdated Sōji (see update.py) may scan and plan but never delete.
        from .update import ensure_cleaning_allowed
        ensure_cleaning_allowed(self.state,self.eligibility)
        # Caches never survive a batch, including on an interrupted/failed apply.
        self._batch={}
        try:return self._apply(plan,permanent=permanent,execute_tools=execute_tools,progress=progress)
        finally:self._batch=None

    def _apply(self,plan,*,permanent=False,execute_tools=False,progress=None):
        def report(phase,completed,path=''):
            if progress:
                # Display failures must not alter a filesystem operation's outcome.
                try:progress({'phase':phase,'completed':completed,'total':len(plan['items']),'path':path})
                except Exception:pass
        report('verify',0)
        validate_plan(plan)
        entries=[]
        for item in plan['items']:
            report('verify',len(entries),item['path'])
            entry={'id':uuid.uuid4().hex,'plan':plan['id'],'path':item['path'],'group':item['group'],'sizeBytes':item['size'],'at':time.time(),'identity':item['identity'],'method':item.get('method','trash'),'status':'prepared','refusalCode':None,
                   'mode':plan.get('mode'),'version':soji_version(),'planCreatedAt':plan.get('createdAt'),'planVersion':plan.get('version'),
                   'rule':item.get('hint'),'policy':policy_record(item.get('finding') or {},plan.get('mode'),source='plan')}
            try:
                self._fresh_finding=None;self._fresh_policy=None
                self.fresh(item,plan)
                if self._fresh_finding is not None:
                    entry['planPolicy']=entry['policy']
                    entry['policy']=policy_record(self._fresh_finding,plan['mode'],time.time())
                if self._fresh_policy is not None:
                    entry['planPolicy']=entry['policy'];entry['policy']=self._fresh_policy
                report('clean',len(entries),item['path'])
                action=item.get('action') or {}
                if action.get('kind') in ('simulator-device','simulator-runtime','document-version','official-command','git-worktree'):
                    if not execute_tools or not permanent:raise ValueError('Native tool cleanup requires --execute-tools and --permanent')
                    self.checkpoint(entry)
                    if action['kind']=='official-command':
                        from .commands import CommandPolicy,may_remove_permanently
                        if not may_remove_permanently(item['finding']):raise ValueError('Official command requires regenerable remove recommendation without holds')
                        entry['toolResult']=CommandPolicy().execute(action,item['path'],plan['home'])
                    else:self.tool_action(action)
                    entry['status']='done';entry['method']=action['kind']
                else:
                    want_permanent=item.get('method')=='permanent' or action.get('kind')=='empty-trash'
                    if want_permanent and not permanent:raise ValueError('Permanent cleanup requires --permanent')
                    if item.get('members'):
                        # One journal entry; sidecars first so a failure leaves
                        # the transcript itself in place.
                        entry['members']=[{'path':m['path'],'role':m.get('role',''),'identity':m['identity'],'sizeBytes':m['size'],'status':'prepared','refusalCode':None} for m in item['members']]
                        self.checkpoint(entry)
                        order=list(range(1,len(entry['members'])))+[0]
                        for k,i in enumerate(order):
                            rec=entry['members'][i]
                            if not self.move(rec,f"{entry['id']}-{i}",entry,plan,want_permanent):
                                for j in order[k+1:]:entry['members'][j].update(status='skipped',error='Not attempted after an earlier member failed')
                                break
                        compound_status(entry)
                    else:self.move(entry,entry['id'],entry,plan,want_permanent)
                # The filesystem outcome is final here; a journal failure must not relabel it.
                self._journal_best_effort(entry)
            except Exception as e:
                kept=[r for r in [entry,*entry.get('members',[])] if r.get('rollback') not in (None,'restored')]
                entry['status']='failed'
                # Never drop the note that a refused rollback left a staged object behind.
                entry['error']=str(e) if not kept else f"{kept[0]['error']}; then {e}"
                code=refusal_code(e)
                if code:
                    entry['refusalCode']=code
                    if isinstance(e,SafetyRefusal) and e.at is not None:entry['refusalAt']=e.at
                self._journal_best_effort(entry)
            entries.append(entry)
            report('clean',len(entries),item['path'])
        report('done',len(entries))
        return {'entries':entries,'notice':TRASH_NOTICE if any(e.get('method')=='trash' and e['status'] in ('done','partial') for e in entries) else None,
                'completed':sum(e['status']=='done' for e in entries),
                'partial':sum(e['status']=='partial' for e in entries),
                'failed':sum(e['status']!='done' for e in entries),
                'journalError':next((e['journalError'] for e in entries if e.get('journalError')),None)}
    def _pre_move_session_guard(self,rec,entry,plan,fd,name,original):
        """Final reviewed-identity and live session checks executed after checkpointing, immediately before mutation."""
        current_st,current_id=_target_identity(fd,name)
        if current_id!=rec['identity']:
            raise SafetyRefusal('Target or parent changed before operation','identity-changed')
        if entry.get('rule')=='codex-sessions':
            from .catalogs import verify_codex_live_before_move
            catalog=self._batch.get('catalog') if self._batch is not None else None
            verify_codex_live_before_move(rec['path'],plan['home'],plan['mode'],catalog=catalog,target_identity=(original.st_dev,original.st_ino))
        elif entry.get('rule')=='claude-sessions' and stat.S_ISDIR(current_st.st_mode):
            assert_no_memory_descendants(fd,name)
        _,final_id=_target_identity(fd,name)
        if final_id!=rec['identity']:
            raise SafetyRefusal('Target or parent changed before operation','identity-changed')

    def _rollback_trashed(self,tfd,dest,fd,name,rec,entry,original,exc,*,other_identity=False):
        """Restore a just-trashed object back to (fd, name) exclusively; return True if it remains in Trash."""
        from .platform import rename_exclusive,ExclusiveRenameUnavailable
        trashed_path=rec.get('trashedTo')
        try:
            rename_exclusive(tfd,dest,fd,name)
            rec.pop('trashedTo',None);rec.pop('trashApi',None)
            if other_identity:
                rec['rollback']='restored-other-identity'
                rec['error']=f'{exc}; rollback restored a different object than the reviewed one to {rec["path"]}; nothing was removed'
                self._journal_best_effort(entry)
            else:rec['rollback']='restored'
            return False
        except FileExistsError:
            rec['rollback']='conflict';reason='original path was recreated meanwhile; trashed copy kept'
        except ExclusiveRenameUnavailable as x:
            rec['rollback']='unavailable';reason=f'no atomic no-replace rename ({x.strerror}); trashed copy kept'
        except OSError as x:
            if x.errno==errno.ENOTEMPTY:rec['rollback']='conflict';reason='original path was recreated meanwhile; trashed copy kept'
            else:rec['rollback']='failed';reason=f'rollback failed ({x.strerror or x}); trashed copy kept'
        try:
            if trashed_path:rec['trashedIdentity']=file_identity(trashed_path)
        except OSError:pass
        rec['phase']='rollback-'+rec['rollback']
        if other_identity:reason+=' (the trashed object is not the reviewed one; it may be new user data)'
        rec['error']=f'{exc}; rollback {rec["rollback"]}: {reason}; trashed item at {trashed_path}'
        self._journal_best_effort(entry)
        return True

    def system_trash(self,rec,entry,plan,fd,name,original):
        """FileManager.trashItem via the native helper, bound to the verified identity."""
        from .platform import native
        rec['trashApi']='FileManager.trashItem';self.checkpoint(entry)
        try:
            self._pre_move_session_guard(rec,entry,plan,fd,name,original)
        except BaseException:
            rec.pop('trashApi',None);raise
        result=native('trash',rec['path'])
        if not isinstance(result,dict) or not result.get('trashedTo'):
            raise ValueError('System Trash failed: '+str(result.get('error') if isinstance(result,dict) else result))
        rec['trashedTo']=result['trashedTo'];self.checkpoint(entry)
        trashed=file_identity(rec['trashedTo'])
        trashed_st=os.lstat(rec['trashedTo'])
        other_identity=(trashed['device'],trashed['inode'])!=(original.st_dev,original.st_ino)
        try:
            if other_identity:
                raise SafetyRefusal('Trashed item identity differs; inspect '+rec['trashedTo'],'identity-changed')
            if trashed['mtimeNs']!=original.st_mtime_ns or trashed['type']!=stat.S_IFMT(original.st_mode) or (stat.S_ISREG(original.st_mode) and trashed_st.st_size!=original.st_size):
                raise SafetyRefusal('Target changed during Trash move','identity-changed')
            if entry.get('rule')=='claude-sessions' and stat.S_ISDIR(original.st_mode):
                try:moved_fd=os.open(rec['trashedTo'],os.O_RDONLY|os.O_DIRECTORY|getattr(os,'O_NOFOLLOW',0))
                except OSError as exc:raise SafetyRefusal('Session sidecar memory check incomplete; cleanup blocked','members-changed') from exc
                try:
                    mst=os.fstat(moved_fd)
                    if (mst.st_dev,mst.st_ino)!=(original.st_dev,original.st_ino):
                        raise SafetyRefusal('Trashed session sidecar identity changed','identity-changed')
                    _assert_no_memory_in_open_dir(moved_fd)
                finally:os.close(moved_fd)
        except SafetyRefusal as exc:
            source=rec['trashedTo'];tfd=None
            try:tfd=parent_fd(source);sname=Path(source).name
            except PermissionError:tfd=None;sname=source
            try:still_moved=self._rollback_trashed(-2 if tfd is None else tfd,sname,fd,name,rec,entry,original,exc,other_identity=other_identity)
            finally:
                if tfd is not None:os.close(tfd)
            if not still_moved:rec.pop('trashedTo',None)
            raise
        rec['trashedIdentity']=trashed;rec['method']='trash';rec['status']='done'
        return True
    def move(self,rec,tag,entry,plan,want_permanent):
        """Identity-bound Trash move or staged removal of rec['path'].

        Outcome is recorded on rec (the entry itself or one of its members);
        entry is journaled at each checkpoint. Returns True when done.
        """
        staged=None;fd=None;removal_started=False;moved=False
        try:
            fd=parent_fd(rec['path']);name=Path(rec['path']).name
            original,current=_target_identity(fd,name)
            expected=rec['identity']
            if current!=expected:raise SafetyRefusal('Target or parent changed before operation','identity-changed')
            if want_permanent:
                from .platform import rename_exclusive
                staging=STAGED_PREFIX+tag;rec['stagedName']=staging;self.checkpoint(entry)
                # Exclusive: never replaces an existing name; unavailable means nothing moved.
                try:
                    self._pre_move_session_guard(rec,entry,plan,fd,name,original)
                    rename_exclusive(fd,name,fd,staging)
                except BaseException:rec.pop('stagedName',None);raise
                staged=staging
                staged_stat=os.stat(staged,dir_fd=fd,follow_symlinks=False)
                if staged_stat.st_ino!=original.st_ino or staged_stat.st_dev!=original.st_dev or stat.S_IFMT(staged_stat.st_mode)!=stat.S_IFMT(original.st_mode):
                    raise ValueError('Staged identity mismatch')
                if staged_stat.st_mtime_ns!=original.st_mtime_ns or (stat.S_ISREG(original.st_mode) and staged_stat.st_size!=original.st_size):
                    raise SafetyRefusal('Target changed during staging','identity-changed')
                if entry.get('rule')=='claude-sessions' and stat.S_ISDIR(staged_stat.st_mode):
                    assert_no_memory_descendants(fd,staged)
                rec.update(phase='removing',stagedPath=str(Path(rec['path']).parent/staged))
                self.checkpoint(entry)
                def check_staged():
                    cur=os.stat(staged,dir_fd=fd,follow_symlinks=False)
                    if (cur.st_dev,cur.st_ino,stat.S_IFMT(cur.st_mode),cur.st_mtime_ns,cur.st_ctime_ns)!=(staged_stat.st_dev,staged_stat.st_ino,stat.S_IFMT(staged_stat.st_mode),staged_stat.st_mtime_ns,staged_stat.st_ctime_ns) or (stat.S_ISREG(original.st_mode) and cur.st_size!=original.st_size):
                        raise SafetyRefusal('Staged target changed before removal','identity-changed')
                    return cur
                post_cp=check_staged()
                if entry.get('rule')=='codex-sessions':
                    from .catalogs import verify_codex_live_before_move
                    catalog=self._batch.get('catalog') if self._batch is not None else None
                    verify_codex_live_before_move(rec['path'],plan['home'],plan['mode'],catalog=catalog,target_identity=(original.st_dev,original.st_ino))
                elif entry.get('rule')=='claude-sessions' and stat.S_ISDIR(post_cp.st_mode):
                    assert_no_memory_descendants(fd,staged)
                check_staged()
                removal_started=True
                if entry.get('rule')=='claude-sessions':
                    remove_at(fd,staged,(original.st_dev,original.st_ino),reject_memory=True)
                else:
                    remove_at(fd,staged,(original.st_dev,original.st_ino))
                staged=None;rec['method']='permanent';rec['status']='done'
            else:
                trash=Path(self.trash_directory or Path(plan['home'])/'.Trash')
                trash.mkdir(mode=0o700,parents=True,exist_ok=True)
                if trash.is_symlink():raise ValueError('Trash cannot be a symlink')
                try:tfd=os.open(trash,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                except PermissionError:
                    # macOS privacy protection denies opening ~/.Trash without Full
                    # Disk Access; the system Trash API is still permitted.
                    if self.trash_directory:raise
                    try:self.system_trash(rec,entry,plan,fd,name,original)
                    except Exception:
                        moved=bool(rec.get('trashedTo'));raise
                    return True
                try:
                    if os.fstat(tfd).st_dev!=original.st_dev:raise ValueError('Cross-volume Trash move needs native-volume support; no copy/delete fallback')
                    dest=name+'.soji-'+tag;rec['trashedTo']=str(trash/dest);self.checkpoint(entry)
                    try:self._pre_move_session_guard(rec,entry,plan,fd,name,original)
                    except BaseException:rec.pop('trashedTo',None);raise
                    os.rename(name,dest,src_dir_fd=fd,dst_dir_fd=tfd);moved=True
                    other_identity=False
                    try:
                        trashed_st=os.stat(dest,dir_fd=tfd,follow_symlinks=False)
                        other_identity=(trashed_st.st_dev,trashed_st.st_ino)!=(original.st_dev,original.st_ino)
                        if other_identity or stat.S_IFMT(trashed_st.st_mode)!=stat.S_IFMT(original.st_mode) or trashed_st.st_mtime_ns!=original.st_mtime_ns or (stat.S_ISREG(original.st_mode) and trashed_st.st_size!=original.st_size):
                            raise SafetyRefusal('Target changed during Trash move','identity-changed')
                        if entry.get('rule')=='claude-sessions' and stat.S_ISDIR(trashed_st.st_mode):
                            assert_no_memory_descendants(tfd,dest)
                    except SafetyRefusal as exc:
                        moved=self._rollback_trashed(tfd,dest,fd,name,rec,entry,original,exc,other_identity=other_identity)
                        raise
                    rec['trashedIdentity']=file_identity(trash/dest);rec['method']='trash';rec['status']='done'
                finally:os.close(tfd)
            return True
        except Exception as e:
            rec['status']='prepared' if moved else 'failed'
            if not rec.get('error'):rec['error']=str(e)
            code=refusal_code(e)
            rec['refusalCode']=code
            if code:rec['refusalCode']=code;entry['refusalCode']=code
            if staged and fd is not None and not removal_started:
                self.rollback_staged(fd,staged,rec,entry,original)
            if removal_started:rec['partialDeletionPossible']=True
            return False
        finally:
            if fd is not None:os.close(fd)
    def rollback_staged(self,fd,staged,rec,entry,original):
        """Put a staged, not-yet-removed object back without replacing anything.

        Only an atomic no-replace rename is used. If the original name was
        recreated meanwhile, or the rename cannot be done exclusively, both
        objects are kept, the staged path is recorded (best-effort: the
        journal may be what failed) and rec['error'] says so.
        """
        from .platform import rename_exclusive,ExclusiveRenameUnavailable
        name=Path(rec['path']).name;staged_path=str(Path(rec['path']).parent/staged)
        rec['stagedPath']=staged_path
        other=False
        try:
            try:now=os.stat(staged,dir_fd=fd,follow_symlinks=False)
            except FileNotFoundError:
                rec.pop('stagedPath',None);rec['rollback']='missing';rec['phase']='rollback-missing'
                rec['error']=f"{rec.get('error')}; rollback impossible: staged object {staged_path} no longer exists"
                self._journal_best_effort(entry);return
            # A different object (e.g. an app's atomic save) may have been staged;
            # the exclusive rename cannot replace anything, so put it back too.
            other=(now.st_dev,now.st_ino)!=(original.st_dev,original.st_ino)
            rename_exclusive(fd,staged,fd,name)
            rec.pop('stagedPath',None);rec.pop('phase',None)
            if other:
                rec['rollback']='restored-other-identity'
                rec['error']=f"{rec.get('error')}; rollback restored a different object than the reviewed one to {rec['path']}; nothing was removed"
                self._journal_best_effort(entry)
            else:rec['rollback']='restored'
            return
        except FileExistsError:
            rec['rollback']='conflict';reason='original path was recreated meanwhile; both kept'
        except ExclusiveRenameUnavailable as x:
            rec['rollback']='unavailable';reason=f'no atomic no-replace rename ({x.strerror}); not restored'
        except OSError as x:
            if x.errno==errno.ENOTEMPTY:rec['rollback']='conflict';reason='original path was recreated meanwhile; both kept'
            else:rec['rollback']='failed';reason=f'rollback failed ({x.strerror or x})'
        rec['phase']='rollback-'+rec['rollback']
        if other:reason+=' (the staged object is not the reviewed one; it may be new user data)'
        rec['error']=f"{rec.get('error')}; rollback {rec['rollback']}: {reason}; staged object left at {staged_path}"
        self._journal_best_effort(entry)
    def _journal_best_effort(self,entry):
        """Append, recording rather than raising a journal failure on the entry."""
        if entry.get('refusalCode') and self._batch is not None:self._batch.pop('refusals',None)
        try:self.append(entry);return True
        except Exception as x:
            entry['journalError']=f'Journal could not be written: {x}';return False
    def tool_action(self,action):
        if action['kind']=='git-worktree':
            from .safety import WORKTREE_DISABLED
            raise ValueError(WORKTREE_DISABLED)
        elif action['kind']=='simulator-device':argv=['/usr/bin/xcrun','simctl','delete',action['udid']]
        elif action['kind']=='simulator-runtime':argv=['/usr/bin/xcrun','simctl','runtime','delete',action['identifier']]
        elif action['kind']=='document-version':
            from .platform import native
            result=native('remove-version',action['document'],action['version'])
            if isinstance(result,dict) and result.get('removed'):return
            raise ValueError(str(result))
        else:raise ValueError('Unknown action')
        code,_,err=command(argv,timeout=120)
        if code:raise OSError(err)
    def entries(self,strict=False):
        result={}
        try:journal=self.journal.open()
        except FileNotFoundError:return []
        except OSError as exc:
            if strict:raise SafetyRefusal('Refusal history unreadable; cleanup blocked','history-unknown') from exc
            raise
        with journal as f:
            for line in f:
                try:
                    e=json.loads(line,parse_constant=reject_json_constant) if strict else json.loads(line)
                    if not isinstance(e,dict) or not isinstance(e.get('id'),str):raise ValueError('Invalid journal record')
                    if strict:validate_history_record(e)
                    result[e['id']]=e
                except (ValueError,KeyError,TypeError):
                    if strict:raise SafetyRefusal('Refusal history unreadable; cleanup blocked','history-unknown')
                    continue
        return list(result.values())
    def report(self):
        """Journal entries annotated with whether undo can still work."""
        out=[]
        for e in self.entries():
            e=dict(e)
            if e.get('members'):
                e['members']=[{**m,'recovery':recoverability(m)} for m in e['members']]
                states={m['recovery'] for m in e['members'] if m['recovery']}
                e['recovery']=next(iter(states)) if len(states)==1 else ', '.join(sorted(states)) or None
            else:e['recovery']=recoverability(e)
            e['recoverable']=(any(m['recovery']=='recoverable while in Trash' for m in e['members'])
                              if e.get('members') else e['recovery']=='recoverable while in Trash')
            out.append(e)
        return out
    def recover(self,apply=False):
        results=[]
        for e in self.entries():
            kept=[r for r in [e,*e.get('members',[])] if r.get('rollback') in ROLLBACK_KEPT]
            if kept:
                # Report only: a staged or trashed object kept by a refused rollback
                # is never renamed back or removed here; a person must compare both copies.
                has_staged=any(r.get('stagedPath') for r in kept)
                results.append({'id':e['id'],
                                'rollbackKept':[{'path':r['path'],
                                                 **({'stagedPath':r['stagedPath']} if r.get('stagedPath') else {}),
                                                 **({'trashedTo':r['trashedTo']} if r.get('trashedTo') else {}),
                                                 'rollback':r['rollback']} for r in kept],
                                'status':('Rollback did not restore the staged object; it was kept beside the original path for manual review'
                                          if has_staged else
                                          'Rollback did not restore the trashed object; it was kept in Trash for manual review')})
                continue
            if e.get('partialDeletionPossible'):
                results.append({'id':e['id'],'partialDeletionPossible':True,'stagedPath':e.get('stagedPath'),'status':'Permanent removal interrupted; remaining staged data is not an intact undo copy'})
                continue
            if e.get('status')!='prepared':continue
            if e.get('members'):
                result={'id':e['id'],'compound':True,'applied':apply,'members':[]}
                for m in e['members']:
                    if m['status']!='prepared':result['members'].append({'path':m['path'],'status':m['status']});continue
                    candidate=m.get('trashedTo')
                    if candidate and os.path.lexists(candidate) and not os.path.lexists(m['path']):
                        current=file_identity(candidate)
                        if not all(current.get(k)==m['identity'].get(k) for k in ('device','inode','type')):
                            result['members'].append({'path':m['path'],'refused':'Recovery identity mismatch'});continue
                        result['members'].append({'path':m['path'],'recoverableTrashMove':True})
                        if apply:m.update(status='done',recovered=True,trashedIdentity=current,method='trash')
                    else:result['members'].append({'path':m['path'],'status':'Operation outcome uncertain; inspect recorded path/stagedName before taking action'})
                if apply:compound_status(e);self.append(e)
                result['status']=e['status'];results.append(result);continue
            candidate=e.get('trashedTo')
            if candidate and os.path.lexists(candidate) and not os.path.lexists(e['path']):
                current=file_identity(candidate);expected=e.get('identity',{})
                matches=all(current.get(k)==expected.get(k) for k in ('device','inode','type'))
                if not matches:results.append({'id':e['id'],'refused':'Recovery identity mismatch'});continue
                result={'id':e['id'],'recoverableTrashMove':True,'applied':apply}
                if apply:
                    e.update(status='done',recovered=True,trashedIdentity=current);self.append(e)
                results.append(result)
            else:results.append({'id':e['id'],'status':'Operation outcome uncertain; inspect recorded path/stagedName before taking action'})
        return results
    def undo(self,entry_id):
        e=next((e for e in self.entries() if e['id']==entry_id),None)
        if e and e.get('members') and e.get('status') in ('done','partial'):
            todo=[m for m in e['members'] if m['status']=='done' and m.get('method')=='trash']
            if not todo:raise ValueError('Only completed Trash moves can be restored')
            # Transcript (index 0) first, then sidecars: reverse of cleanup order.
            for m in todo:
                try:self.restore(m)
                except Exception as exc:
                    m['restoreError']=str(exc);e['restoreError']=f'Restore incomplete at {m["path"]}: {exc}';self.append(e)
                    raise ValueError(e['restoreError']) from exc
                m.update(status='restored',restoredAt=time.time());self.append(e)
            if all(m['status'] in ('restored','failed','skipped') for m in e['members']):e['status']='restored'
            e['restoredAt']=time.time();self.append(e);return e
        if not e or e.get('status')!='done' or e.get('method')!='trash':raise ValueError('Only completed Trash moves can be restored')
        self.restore(e)
        e.update(status='restored',restoredAt=time.time());self.append(e);return e
    def restore(self,e):
        source=e['trashedTo'];dest=e['path']
        try:current=file_identity(source)
        except FileNotFoundError:raise ValueError('Unrecoverable (Trash emptied): '+source+' no longer exists')
        except OSError as exc:raise ValueError('Trash unreadable; status unknown: '+source) from exc
        def same(current):return same_trash_identity(current,e.get('trashedIdentity'))
        if os.path.lexists(dest):raise ValueError('Original destination exists; refusing overwrite')
        if not same(file_identity(source)):raise ValueError('Trashed item changed')
        # ~/.Trash itself may not be openable (macOS privacy protection); then
        # address the source by absolute path while keeping the destination fd.
        try:sfd=parent_fd(source);sname=Path(source).name
        except PermissionError:sfd=None;sname=source
        dfd=parent_fd(dest)
        try:
            parent=os.fstat(dfd);expected=e['identity']
            if (parent.st_dev,parent.st_ino)!=(expected.get('parentDevice'),expected.get('parentInode')):
                raise ValueError('Original parent changed; refusing restore')
            if not same(file_identity(source)):raise ValueError('Trashed item changed before restore')
            from .platform import rename_exclusive
            rename_exclusive(-2 if sfd is None else sfd,sname,dfd,Path(dest).name)
        finally:
            if sfd is not None:os.close(sfd)
            os.close(dfd)
