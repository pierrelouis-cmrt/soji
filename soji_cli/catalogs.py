"""Part-based session/Trash catalogs and native document/runtime inspection."""
from __future__ import annotations
import dataclasses
import os
import stat
import time
from pathlib import Path
from .levels import SESSION_FLOOR_HOURS, normalize_mode
from .platform import native
from .policy import ACTIVE_USE
from .safety import SafetyRefusal
from .util import json_command,command

# Only quite old coding-agent threads are eligible: never Careful, 60 d Balanced, 30 d Aggressive.
SESSION_BALANCED_HOURS = 60 * 24
SESSION_AGGRESSIVE_HOURS = 30 * 24


def codex_profile_root(path,home,catalog_root=None,catalog=None):
    """Owning Codex profile directory derived from the catalog-matched session root."""
    h=str(home)
    if catalog is None:
        from .engine import Catalog
        catalog=Catalog(h)
    if catalog_root is not None:
        match=catalog.match(str(catalog_root))
        if match and match[0]['id']=='codex-sessions':return str(Path(catalog_root).parent)
    p=Path(path)
    for candidate in (p,*p.parents):
        match=catalog.match(str(candidate))
        if match and match[0]['id']=='codex-sessions':return str(candidate.parent)
        if str(candidate)==h:break
    # Fallback for synthetic paths outside catalog patterns: outermost sessions dir under home.
    matched=None
    for candidate in (p,*p.parents):
        if candidate.name.casefold() in ('sessions','archived_sessions'):matched=str(candidate.parent)
        if str(candidate)==h:break
    return matched or str(Path(os.environ.get('CODEX_HOME') or Path(home)/'.codex'))


def read_codex_locks(home,profile=None):
    """Read writer locks for `profile` (or default Codex profile); returns (ids, error)."""
    default_base=str(Path(os.environ.get('CODEX_HOME') or Path(home)/'.codex'))
    try:
        if profile is None or os.path.realpath(str(profile))==os.path.realpath(default_base):
            return codex_writer_ids(home),None
        return codex_writer_ids(home,base=profile),None
    except OSError as exc:
        return set(),str(exc) or 'unreadable'


def _rollout_lookup(state,path,target_identity=None):
    from .activity import ZSTD_SUFFIX, rollout_keys
    rollouts=state.get('rollouts') or {};invalid=state.get('invalid_rollouts') or set()
    key_map=state.get('rollout_keys') or {};bad_keys=state.get('invalid_rollout_keys') or set()
    hit=None;bad=False
    for key in rollout_keys(path,target_identity=target_identity,include_zst_plain=True):
        val=key_map.get(key)
        if val is not None and (hit is None or val>hit):hit=val
        if key in bad_keys:bad=True
    real=os.path.realpath(path)
    for cand in (real,real[:-len('.zst')] if real.endswith(ZSTD_SUFFIX) else None):
        if cand is None:continue
        val=rollouts.get(cand)
        if val is not None and (hit is None or val>hit):hit=val
        if cand in invalid:bad=True
    return hit,bad


def is_session_protected_path(path,catalog,nodes=None,findings=None,home=None):
    """True when `path` is, lies inside, or encloses a Claude/Codex session catalog root or custom CODEX_HOME session root."""
    from .activity import codex_profile_bases
    from .models import SESSION_HINTS
    real=os.path.realpath(str(path))
    h=os.path.realpath(str(home)) if home is not None else None
    p=Path(real)
    if catalog is not None:
        for candidate in (p,*p.parents):
            c=str(candidate)
            match=catalog.match(c)
            if match and match[0]['id'] in SESSION_HINTS:return True
            if h is not None and c==h:break
    prefix=real.rstrip('/')+'/'
    # Also protect session roots of every configured Codex profile (including custom CODEX_HOME).
    profile_bases=codex_profile_bases(home) if home is not None else ([Path(os.environ['CODEX_HOME'])] if os.environ.get('CODEX_HOME') else [])
    ancestor_ids=None
    try:
        tst=os.lstat(real);target_fs_id=(tst.st_dev,tst.st_ino)
    except OSError:target_fs_id=None
    for base in profile_bases:
        real_base=os.path.realpath(str(base))
        for sub in ('sessions','archived_sessions'):
            sroot=os.path.realpath(str(Path(real_base)/sub))
            sprefix=sroot.rstrip('/')+'/'
            if real==sroot or real.startswith(sprefix) or sroot.startswith(prefix):
                return True
            try:sst=os.lstat(sroot)
            except OSError:sst=None
            if sst is not None:
                if ancestor_ids is None:
                    ancestor_ids=set()
                    for anc in (p,*p.parents):
                        try:ast=os.lstat(anc);ancestor_ids.add((ast.st_dev,ast.st_ino))
                        except OSError:pass
                        if h is not None and str(anc)==h:break
                if (sst.st_dev,sst.st_ino) in ancestor_ids:
                    return True
                if target_fs_id is not None:
                    sp=Path(sroot)
                    for sanc in (sp,*sp.parents):
                        try:
                            sast=os.lstat(sanc)
                            if (sast.st_dev,sast.st_ino)==target_fs_id:return True
                        except OSError:pass
                        if h is not None and str(sanc)==h:break
    for f in (findings or ()):
        fp=os.path.realpath(f.path)
        if f.hint_id in SESSION_HINTS and (fp==real or fp.startswith(prefix)):return True
    if catalog is not None:
        for np,node in (nodes or {}).items():
            if np!=real and not np.startswith(prefix):continue
            if not getattr(node,'directory',True):continue
            match=catalog.match(np)
            if match and match[0]['id'] in SESSION_HINTS:return True
    return False


def verify_codex_live_before_move(path,home,mode,now=None,catalog_root=None,catalog=None,target_identity=None):
    """Final live Codex DB and writer-lock verification immediately before moving a rollout.

    Reads DB state first and writer locks last so the lock check sits as close
    to the filesystem rename/trash call as possible.
    """
    from .activity import read_codex_state_dbs
    profile=codex_profile_root(path,home,catalog_root=catalog_root,catalog=catalog)
    db_state=read_codex_state_dbs(profile,home,target_path=path,target_identity=target_identity)
    if db_state['errors']:raise SafetyRefusal('Activity source verification incomplete: '+db_state['errors'][0],ACTIVE_USE)
    db_at,invalid=_rollout_lookup(db_state,path,target_identity=target_identity)
    if invalid:raise SafetyRefusal('Codex DB timestamp unreadable or invalid',ACTIVE_USE)
    if db_at is not None:
        normalized=normalize_mode(mode)
        required=SESSION_BALANCED_HOURS if normalized=='balanced' else SESSION_AGGRESSIVE_HOURS if normalized=='aggressive' else None
        if required is None:raise SafetyRefusal('Sessions are never cleaned automatically at '+normalized,ACTIVE_USE)
        current=time.time() if now is None else now
        if not ((current-db_at)/3600>=max(SESSION_FLOOR_HOURS,required)):
            raise SafetyRefusal('Codex session activity updated in DB before move',ACTIVE_USE)
    locks,locks_error=read_codex_locks(home,profile)
    if locks_error:raise SafetyRefusal('Codex writer locks unreadable: '+locks_error,ACTIVE_USE)
    if any(key in Path(path).name for key in locks):raise SafetyRefusal('Codex session has a writer lock',ACTIVE_USE)


def child_paths(scanner,folder):
    """Measured direct children of `folder`, even when `folder` itself was not walked."""
    node=scanner.nodes.get(folder)
    if node is not None:return node.children
    return [p for p in scanner.nodes if os.path.dirname(p)==folder]


def expand_catalogs(scanner,findings=None):
    """Split session and Trash catalog rows into their part rows."""
    result=[]
    locks_cache={}
    codex_running=any(Path(p).name.casefold()=='codex' for p in scanner.processes if isinstance(p,str))
    claude_running=any(Path(p).name.casefold()=='claude' for p in scanner.processes if isinstance(p,str))
    activity_incomplete=bool(getattr(scanner.activity,'errors',None))
    fresh_db=getattr(scanner,'fresh_codex_db',None)
    for finding in (scanner.findings if findings is None else findings):
        if finding.hint_id in ('claude-sessions','codex-sessions'):
            prefix=finding.path.rstrip('/')+'/'
            parts=[n for p,n in scanner.nodes.items() if p.startswith(prefix) and not n.directory
                   and (p.endswith('.jsonl') or finding.hint_id=='codex-sessions' and p.endswith('.jsonl.zst'))
                   and not any(part.casefold() in ('memory','memories') for part in Path(p).parts)]
            units={}
            if finding.hint_id=='claude-sessions':
                units=claude_session_units(scanner,finding.path)
                covered=[m.path for members in units.values() for m in members[1:]]
                parts=[n for n in parts if not any(n.path==c or n.path.startswith(c+'/') for c in covered)]
            if not parts:result.append(finding);continue
            live_codex=set();locks_error=None;profile=None
            if finding.hint_id=='codex-sessions':
                profile=codex_profile_root(finding.path,scanner.home,catalog_root=finding.path)
                preset_base=getattr(scanner,'writer_ids_base',None)
                preset_error=getattr(scanner,'writer_ids_error',None)
                if (scanner.writer_ids is not None or preset_error is not None) and (preset_base is None or os.path.realpath(str(preset_base))==os.path.realpath(profile)):
                    live_codex=scanner.writer_ids or set();locks_error=preset_error
                else:
                    key=os.path.realpath(profile)
                    if key not in locks_cache:locks_cache[key]=read_codex_locks(scanner.home,profile)
                    live_codex,locks_error=locks_cache[key]
            for n in parts:
                f=scanner.classify(n);f.group='Agent and editor history';f.label=Path(n.path).name
                if n.path in units:compound_session(scanner,f,units[n.path])
                f.hint_id=finding.hint_id;f.tier='userData';f.list_only=False;f.managed=True;f.comes_back='gone'
                f.recommendation='trash';f.source='catalog'
                if finding.smart_rule:f.smart_rule=finding.smart_rule
                if activity_incomplete and 'Activity source verification incomplete' not in f.holds:
                    f.holds.append('Activity source verification incomplete')
                if finding.hint_id=='claude-sessions':
                    f.levels={'balanced':SESSION_BALANCED_HOURS,'aggressive':SESSION_AGGRESSIVE_HOURS,
                              'reason':'Claude session idle policy: never Careful, 60 days Balanced, 30 days Aggressive'}
                else:
                    f.levels={'balanced':SESSION_BALANCED_HOURS,'aggressive':SESSION_AGGRESSIVE_HOURS,
                              'reason':'Codex session idle policy: never Careful, 60 days Balanced, 30 days Aggressive'}
                for member in (f.members or [{'path':n.path}]):
                    activity=scanner.activity.last(member['path']) if scanner.activity else None
                    if activity and activity.at>(f.last_activity or 0):f.last_activity=activity.at
                if finding.hint_id=='codex-sessions':
                    db_at=None;db_invalid=False
                    if fresh_db is not None:
                        if fresh_db['errors'] and 'Activity source verification incomplete' not in f.holds:
                            f.hold('Activity source verification incomplete',ACTIVE_USE)
                        db_at,db_invalid=_rollout_lookup(fresh_db,n.path)
                    elif scanner.activity and hasattr(scanner.activity,'rollout_last'):
                        db_at=scanner.activity.rollout_last(n.path)
                        db_invalid=bool(getattr(scanner.activity,'rollout_has_invalid_clock',lambda _:False)(n.path))
                    if db_invalid:
                        f.hold('Codex DB timestamp unreadable or invalid',ACTIVE_USE)
                        f.evidence.append({'check':'codexDbActivity','invalid':True})
                    elif db_at is not None:
                        if f.last_activity is None or db_at>f.last_activity:f.last_activity=db_at
                        f.evidence.append({'check':'codexDbActivity','at':db_at})
                if finding.hint_id=='codex-sessions' and locks_error:
                    f.hold('Codex writer locks unreadable: '+locks_error,ACTIVE_USE)
                    f.evidence.append({'check':'codexWriterLock','available':False,'error':locks_error})
                if finding.hint_id=='codex-sessions' and any(key in Path(n.path).name for key in live_codex):
                    f.last_activity=scanner.now
                    f.evidence.append({'check':'codexWriterLock','active':True})
                    f.hold('Codex session has a writer lock',ACTIVE_USE)
                if finding.hint_id=='codex-sessions' and codex_running:
                    freshness=codex_process_freshness(scanner.recent_activity_hours)
                    if scanner.now-f.newest<freshness:
                        f.hold('Codex is running and this session changed recently',ACTIVE_USE)
                        f.evidence.append({'check':'codexProcessFreshness','active':True,'seconds':freshness})
                if finding.hint_id=='claude-sessions' and claude_running:
                    freshness=codex_process_freshness(scanner.recent_activity_hours)
                    if scanner.now-f.newest<freshness:
                        f.hold('Claude Code is running and this session changed recently',ACTIVE_USE)
                        f.evidence.append({'check':'claudeProcessFreshness','active':True,'seconds':freshness})
                # Associate cwd via bounded metadata parser; running/open-file guard
                # on the exact transcript remains authoritative.
                from .activity import ActivityIndex
                probe=ActivityIndex(scanner.home,scanner.now);probe.jsonl_metadata(n.path,'session')
                if probe.records:
                    cwd=probe.records[0].path
                    exists=Path(cwd).exists()
                    if not exists and finding.hint_id=='claude-sessions':
                        # Activity records hold cwd and time only: they cannot
                        # prove the project was deleted rather than moved or
                        # renamed, so the normal session policy stays.
                        f.evidence.append({'check':'sessionProjectMoved','gone':None,
                                           'basis':'no recorded repository identity; a missing folder may be a moved or renamed project'})
                    f.evidence.append({'check':'sessionProject','path':cwd,'exists':exists})
                # Never auto-selected at Careful; hard 14-day floor applies across all modes.
                f.mode_holds['careful']='Sessions are never cleaned automatically at careful'
                f.levels={**f.levels,'balanced':max(SESSION_FLOOR_HOURS,f.levels['balanced']),
                          'aggressive':max(SESSION_FLOOR_HOURS,f.levels['aggressive'])}
                f.catalog_min_hours={'careful':None,'balanced':f.levels['balanced'],'aggressive':f.levels['aggressive']}
                result.append(f)
        elif finding.group=='Trash':
            children=child_paths(scanner,finding.path)
            if not children:result.append(finding);continue
            for path in children:
                f=scanner.classify(scanner.nodes[path]);f.group='Trash';f.label=Path(path).name;f.hint_id='trash-item';f.tier='userData'
                f.managed=scanner.tick_trash;f.list_only=not f.managed
                f.levels={'careful':720,'balanced':168,'aggressive':24,'reason':'Old-Trash policy'}
                f.action={'kind':'empty-trash'};f.recommendation='remove';result.append(f)
        else:result.append(finding)
    return result


CLAUDE_SIDECARS=('subagents','tool-results')


def claude_session_units(scanner,project):
    """Map each main transcript `<project>/<id>.jsonl` to its member nodes.

    Members are the transcript plus the existing `<id>/subagents` and
    `<id>/tool-results` folders. Never the
    common `<id>` parent, never memory/memories.
    """
    units={}
    for child in child_paths(scanner,project):
        main=scanner.nodes.get(child)
        if not main or main.directory or not child.endswith('.jsonl'):continue
        members=[main];base=child[:-len('.jsonl')]
        for name in CLAUDE_SIDECARS:
            side=scanner.nodes.get(base+'/'+name)
            if side is not None and Path(side.path).name.casefold() not in ('memory','memories'):members.append(side)
        units[child]=members
    return units


def compound_session(scanner,f,members):
    """Turn a transcript row into one unit: sums, newest member, merged holds."""
    records=[]
    for i,n in enumerate(members):
        part=f if i==0 else scanner.classify(n)
        if part is not f:f.merge_holds(part)
        records.append({'path':n.path,'role':'transcript' if i==0 else Path(n.path).name,'size':n.size,'apparent':n.apparent,'files':n.files,'newest':n.newest,'identity':part.identity})
    # Distinct, non-nested paths: each byte is counted once.
    f.size=sum(r['size'] for r in records);f.apparent=sum(r['apparent'] for r in records)
    f.files=sum(r['files'] for r in records);f.newest=max(r['newest'] for r in records)
    f.members=records;f.label=Path(f.path).name+(f' + {len(records)-1} sidecar folder'+('s' if len(records)>2 else '') if len(records)>1 else '')
    has_memory=False;has_nested_dir=False
    for i,n in enumerate(members):
        if any(part.casefold() in ('memory','memories') for part in Path(n.path).parts):
            has_memory=True;break
        if i==0 or not getattr(n,'directory',False):continue
        # Walk only this sidecar's own measured children (never rescan scanner.nodes).
        stack=list(getattr(n,'children',()) or ())
        while stack:
            cp=stack.pop()
            if Path(cp).name.casefold() in ('memory','memories'):
                has_memory=True;break
            cn=scanner.nodes.get(cp)
            if cn is not None and getattr(cn,'directory',False):
                has_nested_dir=True
                stack.extend(getattr(cn,'children',()) or ())
        if has_memory:break
    if has_memory:
        f.hold('Contains agent memory; never cleaned automatically')
    elif has_nested_dir:
        f.hold('Session sidecar contains nested directory; never cleaned automatically')
    f.evidence.append({'check':'sessionMembers','paths':[r['path'] for r in records]})


def codex_process_freshness(recent_activity_hours):
    """Live Codex process excludes rollouts younger than this many seconds."""
    return max(300,recent_activity_hours*3600)


def codex_writer_ids(home,max_entries=100000,base=None):
    """Return writer lock filename stems, without reading lock or session bodies.

    SessionCatalog codexRows strips the filename extension and rejects identifiers
    shorter than eight characters. Existing lock names conservatively retain the
    associated rollout; this is not proof that its process is still alive.
    Absent directory returns an empty set; unreadable, symlinked or oversized
    lock directories raise OSError so callers fail closed.
    """
    profile=Path(base) if base is not None else Path(os.environ.get('CODEX_HOME') or Path(home)/'.codex')
    root=profile/'thread-writer-locks'
    try:info=os.lstat(root)
    except FileNotFoundError:return set()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise OSError('Codex writer locks path is not a regular directory')
    result=set()
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|getattr(os,'O_NOFOLLOW',0))
    try:
        with os.scandir(fd) as entries:
            for i,entry in enumerate(entries):
                if i>=max_entries:raise OSError('Codex writer locks entry limit exceeded')
                key=Path(entry.name).stem
                if len(key)>=8:result.add(key)
    finally:os.close(fd)
    return result


def document_versions(path):
    data=native('versions',path)
    if not isinstance(data,list):
        return {**(data if isinstance(data,dict) else {}),'available':False,'error':data.get('error','Document versions unavailable') if isinstance(data,dict) else 'Document versions unavailable'}
    ordered=sorted(data,key=lambda v:v.get('modified',0),reverse=True)
    for i,version in enumerate(ordered):
        version['retained']=i==0 or bool(version.get('conflict')) or bool(version.get('current'))
    return {'available':True,'document':path,'versions':ordered,'policy':'Keep current document, newest older version, and all conflicts'}


def runtime_catalog():
    images=json_command(['/usr/bin/xcrun','simctl','runtime','list','--json'],timeout=15)
    devices=json_command(['/usr/bin/xcrun','simctl','list','devices','--json'],timeout=15)
    # Read process executable names only, never arguments/environment. Native
    # Snapshot.busy additionally filters xcodebuild argv against runtime IDs and
    # simctl runtime add/delete. Holding any such process is conservative until
    # the native snapshot supplies its exact predicate.
    code,out,error=command(['/bin/ps','-axo','pid=,comm='],timeout=5)
    processes=[];processes_available=code==0 and bool(out.strip())
    if processes_available:
        for line in out.splitlines():
            fields=line.strip().split(None,1)
            if len(fields)!=2 or not fields[0].isdigit():
                processes_available=False;break
            name=Path(fields[1]).name
            if name.casefold() in ('xcodebuild','simctl'):
                processes.append({'pid':int(fields[0]),'name':name})
    services_available=images is not None and devices is not None
    # Existing plan/verify callers already gate on available. Do not let a busy
    # or unavailable process snapshot accidentally authorize runtime removal.
    return {'images':images,'devices':devices,
            'servicesAvailable':services_available,'processesAvailable':processes_available,
            'busyProcesses':processes,'busy':bool(processes) if processes_available else None,
            'processPolicy':'Conservatively hold all xcodebuild and simctl processes',
            'observedAt':time.time(),
            'error':('Runtime process snapshot unavailable' if not processes_available else
                     'Simulator runtime tools are busy' if processes else
                     'Runtime/device service unavailable' if not services_available else None),
            'available':services_available and processes_available and not processes}


def measure_catalog_target(scan,path,root,hint):
    from .util import inside as within
    """Measure a catalog unit and discover its current session sidecars."""
    from .models import Node
    for parent in Path(path).parents:
        if str(parent)==root:break
        if scan.private(str(parent)):raise ValueError('Protected session ancestor')
    targets=[path]
    if hint=='claude-sessions':
        relative=Path(path).relative_to(root)
        base=str(Path(root)/relative.parts[0])
        transcript=base if base.endswith('.jsonl') else base+'.jsonl'
        stem=transcript[:-len('.jsonl')]
        targets=([p for p in [transcript,stem+'/subagents',stem+'/tool-results'] if os.path.lexists(p)]
                 if os.path.lexists(transcript) else [path])
        if not any(within(path,p) for p in targets):targets.append(path)
    for target in targets:scan.visit(target)
    scan.nodes[root]=Node(root,directory=True,children=targets,
                          size=sum(scan.nodes[p].size for p in targets),
                          newest=max((scan.nodes[p].newest for p in targets),default=0))
    scan.roots=[root]
