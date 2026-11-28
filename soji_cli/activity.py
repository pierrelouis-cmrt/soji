"""Coding-agent and editor activity sources, normalized to project/time pairs.
No transcript text, credentials, or model output is returned by these adapters.
"""
from __future__ import annotations
import dataclasses
import json
import os
import math
import re
import stat
import datetime as dt
from pathlib import Path
import sqlite3
import time
from .util import read_json, ro_sqlite, timestamp, inside, SubtreeIndex
try:  # Python 3.14+ standard library; older Pythons rely on the Codex state DB.
    from compression import zstd as _zstd
except ImportError:
    _zstd = None

ZSTD_SUFFIX = '.jsonl.zst'


def compressed_head(fileobj, limit):
    """First `limit` decompressed bytes of a zstd stream, or None without zstd.
    Output is capped, so a hostile file cannot expand past the head budget."""
    if _zstd is None:
        return None
    decoder = _zstd.ZstdDecompressor(); out = b''
    while len(out) < limit and not decoder.eof:
        chunk = fileobj.read(65536)
        if not chunk:
            break
        out += decoder.decompress(chunk, max_length=limit - len(out))
        while len(out) < limit and not decoder.needs_input and not decoder.eof:
            more = decoder.decompress(b'', max_length=limit - len(out))
            if not more:
                break
            out += more
    return out[:limit]

@dataclasses.dataclass
class Activity:
    path: str
    at: float
    source: str
    active: bool=False

def codex_profile_bases(home):
    """Codex profile directories to inspect: CODEX_HOME (when set) plus ~/.codex."""
    bases=[]
    seen=set()
    override=os.environ.get('CODEX_HOME')
    for candidate in ([Path(override)] if override else [])+[Path(home)/'.codex']:
        key=os.path.realpath(str(candidate))
        if key not in seen:
            seen.add(key);bases.append(candidate)
    return bases


def _expand_home_path(raw,home):
    if raw=='~':return str(home)
    if raw.startswith('~/'):return os.path.join(str(home),raw[2:])
    return raw


def _is_case_insensitive_dir(folder):
    """True when `folder` resides on a case-insensitive volume, False otherwise."""
    try:st=os.lstat(folder)
    except OSError:return False
    dev=st.st_dev
    cur=Path(folder)
    while True:
        try:cur_st=os.lstat(cur)
        except OSError:break
        if cur_st.st_dev!=dev:break
        name=cur.name;swapped=name.swapcase()
        if swapped!=name and cur.parent!=cur:
            try:alt_st=os.lstat(cur.parent/swapped)
            except FileNotFoundError:return False
            except OSError:pass
            else:return (alt_st.st_dev,alt_st.st_ino)==(cur_st.st_dev,cur_st.st_ino)
        if cur.parent==cur:break
        cur=cur.parent
    return False


def rollout_keys(path,*,target_identity=None,include_zst_plain=False):
    """Lookup keys for a rollout: realpath, filesystem identity, and volume-case-aware parent/name."""
    real=os.path.realpath(str(path))
    keys=[('path',real)]
    if target_identity is not None:
        keys.append(('id',target_identity))
    else:
        try:
            st=os.lstat(real)
            keys.append(('id',(st.st_dev,st.st_ino)))
        except OSError:pass
    parent=os.path.dirname(real);base=os.path.basename(real)
    ci=False;pst=None
    try:
        pst=os.lstat(parent)
        ci=_is_case_insensitive_dir(parent)
        keys.append(('parent',pst.st_dev,pst.st_ino,base.casefold() if ci else base))
    except OSError:pass
    if include_zst_plain and (real.endswith(ZSTD_SUFFIX) or (ci and real.casefold().endswith(ZSTD_SUFFIX))):
        plain=real[:-len('.zst')]
        keys.append(('path',plain))
        try:
            st2=os.lstat(plain)
            keys.append(('id',(st2.st_dev,st2.st_ino)))
        except OSError:pass
        if pst is not None:
            plain_base=os.path.basename(plain)
            keys.append(('parent',pst.st_dev,pst.st_ino,plain_base.casefold() if ci else plain_base))
    return keys


def _scan_toml_string(s,pos):
    """Scan a single-line TOML basic ("...") or literal ('...') string starting at pos."""
    quote=s[pos]
    if s[pos:pos+3]==quote*3:raise ValueError('multiline TOML string unverifiable without tomllib')
    i=pos+1
    while i<len(s):
        ch=s[i]
        if quote=='"' and ch=='\\':
            i+=2;continue
        if ch==quote:
            raw=s[pos:i+1]
            val=json.loads(raw) if quote=='"' else s[pos+1:i]
            return val,i+1
        i+=1
    raise ValueError('unterminated TOML string')


def _check_single_line_toml_value(s):
    """Verify a non-sqlite_home TOML RHS is a complete single-line value; raise ValueError otherwise."""
    if not s:raise ValueError('empty TOML value')
    i=0;n=len(s);brackets=0;braces=0
    while i<n:
        ch=s[i]
        if ch=='#':break
        if ch in ('"',"'"):
            if s[i:i+3]==ch*3:raise ValueError('multiline TOML string unverifiable without tomllib')
            _,i=_scan_toml_string(s,i)
            continue
        if ch=='[':brackets+=1
        elif ch==']':
            brackets-=1
            if brackets<0:raise ValueError('unbalanced ] in TOML value')
        elif ch=='{':braces+=1
        elif ch=='}':
            braces-=1
            if braces<0:raise ValueError('unbalanced } in TOML value')
        i+=1
    if brackets!=0 or braces!=0:
        raise ValueError('multiline TOML collection unverifiable without tomllib')


def _parse_toml_sqlite_home_fallback(text):
    """Conservative Python 3.10 top-level parser for config.toml sqlite_home; fails closed."""
    normalized=text.replace('\r\n','\n')
    if '\r' in normalized:raise ValueError('invalid bare carriage return in TOML')
    has_key=False;value=None
    for raw_line in normalized.split('\n'):
        line=raw_line.strip(' \t')
        if not line or line.startswith('#'):continue
        if line.startswith('['):break
        if line[0] in ('"',"'"):
            key,idx=_scan_toml_string(line,0)
            rest=line[idx:].lstrip(' \t')
        else:
            m=re.match(r'^([A-Za-z0-9_-]+)(.*)$',line)
            if not m:raise ValueError('unverifiable top-level TOML syntax')
            key,rest=m.group(1),m.group(2).lstrip(' \t')
        if rest.startswith('.'):
            if key=='sqlite_home':raise ValueError('unexpected dotted sqlite_home key')
            eq=rest.find('=')
            if eq<0:raise ValueError('unverifiable dotted TOML assignment')
            _check_single_line_toml_value(rest[eq+1:].lstrip(' \t'))
            continue
        if not rest.startswith('='):raise ValueError('unverifiable top-level TOML assignment')
        val_str=rest[1:].lstrip(' \t')
        if key=='sqlite_home':
            if has_key:raise ValueError('duplicate sqlite_home key')
            has_key=True
            if not val_str or val_str[0] not in ('"',"'"):raise ValueError('unsupported sqlite_home value syntax')
            value,end=_scan_toml_string(val_str,0)
            tail=val_str[end:].lstrip(' \t')
            if tail and not tail.startswith('#'):raise ValueError('unexpected trailing tokens after sqlite_home')
        else:
            _check_single_line_toml_value(val_str)
    return has_key,value


def _codex_sqlite_sources(profile,home=None):
    """Resolve ([(Path, explicit), ...], errors) for a Codex profile, validating explicit sources before deduplication."""
    profile=Path(profile);home_dir=Path(home) if home is not None else profile.parent
    sources=[(profile,False)];errors=[];seen_ids=set()
    try:
        pst=os.lstat(profile)
        if not stat.S_ISLNK(pst.st_mode) and stat.S_ISDIR(pst.st_mode):
            seen_ids.add((pst.st_dev,pst.st_ino))
    except OSError:pass
    def add_explicit(path,label):
        try:st=os.lstat(path)
        except FileNotFoundError:
            errors.append(f'{label} directory missing');return
        except OSError:
            errors.append(f'{label} directory unreadable');return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            errors.append(f'{label} is not a regular directory');return
        ident=(st.st_dev,st.st_ino)
        if ident not in seen_ids:
            seen_ids.add(ident);sources.append((Path(path),True))
    env_dir=os.environ.get('CODEX_SQLITE_HOME')
    if env_dir is not None and env_dir!='':
        if '\x00' in env_dir or not env_dir.strip():
            errors.append('CODEX_SQLITE_HOME is invalid')
        else:
            expanded=_expand_home_path(env_dir.strip(),home_dir)
            if not os.path.isabs(expanded):errors.append('CODEX_SQLITE_HOME is not an absolute path')
            else:add_explicit(expanded,'CODEX_SQLITE_HOME')
    cfg=profile/'config.toml'
    try:info=os.lstat(cfg)
    except FileNotFoundError:info=None
    except OSError:info=None;errors.append('Codex config.toml unreadable for sqlite_home')
    if info is not None:
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size>4_000_000:
            errors.append('Codex config.toml unreadable for sqlite_home')
        else:
            try:
                fd=os.open(cfg,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
                with os.fdopen(fd,'rb') as fh:text=fh.read(4_000_001).decode('utf-8')
                if len(text.encode('utf-8'))>4_000_000:raise ValueError('oversized')
                try:
                    import tomllib
                    parsed=tomllib.loads(text)
                    has_key='sqlite_home' in parsed;value=parsed.get('sqlite_home')
                except ImportError:
                    has_key,value=_parse_toml_sqlite_home_fallback(text)
                if has_key and value is not None:
                    if not isinstance(value,str) or not value.strip() or '\x00' in value:
                        errors.append('Codex config.toml sqlite_home is invalid')
                    else:
                        expanded=_expand_home_path(value.strip(),home_dir)
                        resolved=Path(expanded) if os.path.isabs(expanded) else profile/expanded
                        add_explicit(resolved,'Codex config.toml sqlite_home')
            except (OSError,UnicodeError,ValueError):
                errors.append('Codex config.toml malformed for sqlite_home')
    return sources,errors


def codex_sqlite_dirs(profile,home=None):
    """SQLite directories for a Codex profile: profile itself, config.toml sqlite_home, CODEX_SQLITE_HOME.

    Returns (dirs, errors). Any missing, unreadable, symlinked, malformed or unresolvable
    configured source adds an error so callers fail closed.
    """
    sources,errors=_codex_sqlite_sources(profile,home)
    return [p for p,_ in sources],errors


def read_codex_state_dbs(base,home=None,max_records=100000,*,target_path=None,target_identity=None):
    """Read Codex `state_*.sqlite` `threads` tables under `base` and configured SQLite dirs, failing closed.

    When `target_path` is provided, performs a fresh DB verification scoped to
    matching rows for that target (still validating every configured source,
    schema, budget, and row rollout path format without building filesystem
    keys for unrelated rollouts).
    """
    base=Path(base)
    sources,errors=_codex_sqlite_sources(base,home)
    records=[];rollouts={};invalid_rollouts=set();listed=set()
    rollout_key_map={};invalid_rollout_keys=set();listed_keys=set()
    target_names=None;target_names_ci=None;target_key_set=None;target_id_pairs=set()
    if target_path is not None:
        t_keys=rollout_keys(target_path,target_identity=target_identity,include_zst_plain=True)
        target_key_set=set(t_keys)
        target_id_pairs={k[1] for k in t_keys if k[0]=='id'}
        t_real=os.path.realpath(str(target_path))
        t_base=os.path.basename(t_real)
        t_names={t_base}
        if t_base.casefold().endswith(ZSTD_SUFFIX):t_names.add(t_base[:-len('.zst')])
        target_names=t_names
        t_parent=os.path.dirname(t_real)
        if _is_case_insensitive_dir(t_parent):
            target_names_ci={n.casefold() for n in t_names}
    dir_meta_cache={};dev_ci_cache={};dir_alias_cache={}
    def cached_dir_aliases(r_dir):
        """Per-directory set of symlink names and hardlink names matching target_id_pair (zero lstat per entry)."""
        cached=dir_alias_cache.get(r_dir)
        if cached is not None:return cached
        real_dir=os.path.realpath(r_dir)
        ci=False;dev=None
        try:
            pst=os.lstat(real_dir);dev=pst.st_dev
            ci=dev_ci_cache.get(dev)
            if ci is None:
                ci=_is_case_insensitive_dir(real_dir)
                dev_ci_cache[dev]=ci
        except OSError:
            res=(set(),False,True)
            dir_alias_cache[r_dir]=res
            return res
        aliases=set();scan_failed=False
        try:
            with os.scandir(real_dir) as entries:
                for e in entries:
                    try:
                        is_sym=e.is_symlink()
                        same_ino=(bool(target_id_pairs) and (dev,e.inode()) in target_id_pairs)
                    except OSError:
                        scan_failed=True;continue
                    if is_sym or same_ino:
                        aliases.add(e.name.casefold() if ci else e.name)
        except FileNotFoundError:pass
        except OSError:scan_failed=True
        res=(aliases,ci,scan_failed)
        dir_alias_cache[r_dir]=res
        return res
    def cached_rollout_keys(raw_rollout):
        r_dir,r_base=os.path.split(raw_rollout)
        meta=dir_meta_cache.get(r_dir)
        if meta is None:
            real_dir=os.path.realpath(r_dir)
            pst=None;ci=False
            try:
                pst=os.lstat(real_dir)
                ci=dev_ci_cache.get(pst.st_dev)
                if ci is None:
                    ci=_is_case_insensitive_dir(real_dir)
                    dev_ci_cache[pst.st_dev]=ci
            except OSError:pass
            meta=(real_dir,pst,ci)
            dir_meta_cache[r_dir]=meta
        real_dir,pst,ci=meta
        joined=os.path.join(real_dir,r_base)
        try:
            st=os.lstat(joined)
            if stat.S_ISLNK(st.st_mode):
                real=os.path.realpath(raw_rollout)
                return real,rollout_keys(real)
            keys=[('path',joined),('id',(st.st_dev,st.st_ino))]
            if pst is not None:
                keys.append(('parent',pst.st_dev,pst.st_ino,r_base.casefold() if ci else r_base))
            return joined,keys
        except OSError:
            keys=[('path',joined)]
            if pst is not None:
                keys.append(('parent',pst.st_dev,pst.st_ino,r_base.casefold() if ci else r_base))
            return joined,keys
    for folder,explicit in sources:
        try:info=os.lstat(folder)
        except FileNotFoundError:
            if explicit:errors.append('Configured Codex SQLite directory missing')
            continue
        except OSError:
            errors.append('Codex state directory unreadable');continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            errors.append('Codex state directory is not a regular directory');continue
        try:dir_fd=os.open(folder,os.O_RDONLY|os.O_DIRECTORY|getattr(os,'O_NOFOLLOW',0))
        except OSError:
            errors.append('Codex state directory unreadable');continue
        try:
            dir_st=os.fstat(dir_fd)
            if (dir_st.st_dev,dir_st.st_ino)!=(info.st_dev,info.st_ino):
                errors.append('Codex state directory changed during open');continue
            real_folder=os.path.realpath(str(folder))
            try:
                real_st=os.lstat(real_folder)
                if stat.S_ISLNK(real_st.st_mode) or (real_st.st_dev,real_st.st_ino)!=(dir_st.st_dev,dir_st.st_ino):
                    errors.append('Codex state directory path mismatch');continue
            except OSError:
                errors.append('Codex state directory unreadable');continue
            try:
                with os.scandir(dir_fd) as entries:
                    db_names=sorted(entry.name for entry in entries if entry.name.startswith('state_') and entry.name.endswith('.sqlite'))
            except OSError:
                errors.append('Codex state directory unreadable');continue
            for entry_name in db_names:
                try:entry_st=os.stat(entry_name,dir_fd=dir_fd,follow_symlinks=False)
                except OSError:
                    errors.append('Codex DB unreadable');continue
                if stat.S_ISLNK(entry_st.st_mode) or not stat.S_ISREG(entry_st.st_mode):
                    errors.append('Codex DB is a symlink');continue
                sidecar_bad=False
                for suffix in ('-wal','-shm'):
                    try:
                        sc_st=os.stat(entry_name+suffix,dir_fd=dir_fd,follow_symlinks=False)
                        if stat.S_ISLNK(sc_st.st_mode) or not stat.S_ISREG(sc_st.st_mode):
                            errors.append('Codex DB is a symlink');sidecar_bad=True;break
                    except FileNotFoundError:pass
                    except OSError:
                        errors.append('Codex DB unreadable');sidecar_bad=True;break
                if sidecar_bad:continue
                db_path=os.path.join(real_folder,entry_name)
                expected_id=(entry_st.st_dev,entry_st.st_ino)
                try:
                    with ro_sqlite(db_path,nofollow=True,expected_id=expected_id) as c:
                        names={r[1] for r in c.execute('PRAGMA table_info(threads)')}
                        if not ({'cwd','updated_at','rollout_path'}<=names):
                            errors.append('Codex DB schema unavailable');continue
                        if target_path is not None:
                            rows=c.execute('SELECT updated_at,rollout_path FROM threads LIMIT ?',(max_records+1,)).fetchall()
                        else:
                            rows=c.execute('SELECT cwd,updated_at,rollout_path FROM threads LIMIT ?',(max_records+1,)).fetchall()
                    after_st=os.stat(entry_name,dir_fd=dir_fd,follow_symlinks=False)
                    if stat.S_ISLNK(after_st.st_mode) or (after_st.st_dev,after_st.st_ino)!=expected_id:
                        errors.append('Codex DB changed during verification');continue
                    for suffix in ('-wal','-shm'):
                        try:
                            sc_st=os.stat(entry_name+suffix,dir_fd=dir_fd,follow_symlinks=False)
                            if stat.S_ISLNK(sc_st.st_mode) or not stat.S_ISREG(sc_st.st_mode):
                                errors.append('Codex DB is a symlink');sidecar_bad=True;break
                        except FileNotFoundError:pass
                        except OSError:
                            errors.append('Codex DB unreadable');sidecar_bad=True;break
                    if sidecar_bad:continue
                except (sqlite3.Error,OSError):
                    errors.append('Codex DB schema unavailable');continue
                if len(rows)>max_records:
                    errors.append('Codex DB record budget reached')
                    rows=rows[:max_records]
                if target_path is not None:
                    for at,rollout in rows:
                        if not isinstance(rollout,str) or not rollout.startswith('/') or '\x00' in rollout:
                            errors.append('Codex DB rollout path invalid');continue
                        r_dir,r_base=os.path.split(rollout)
                        if r_base not in ('','.','..'):
                            name_match=(r_base.casefold() in target_names_ci) if target_names_ci is not None else (r_base in target_names)
                            if not name_match:
                                aliases,dir_ci,scan_failed=cached_dir_aliases(r_dir)
                                if not scan_failed:
                                    probe=r_base.casefold() if dir_ci else r_base
                                    if probe not in aliases:continue
                        try:real,keys=cached_rollout_keys(rollout)
                        except (OSError,ValueError):
                            errors.append('Codex DB rollout path invalid');continue
                        if not any(k in target_key_set for k in keys):continue
                        stamp=timestamp(at)
                        valid_at=stamp is not None and math.isfinite(stamp)
                        listed.add(real);listed_keys.update(keys)
                        if valid_at:
                            if stamp>rollouts.get(real,float('-inf')):rollouts[real]=stamp
                            for key in keys:
                                if stamp>rollout_key_map.get(key,float('-inf')):rollout_key_map[key]=stamp
                        else:
                            invalid_rollouts.add(real);invalid_rollout_keys.update(keys)
                else:
                    for cwd,at,rollout in rows:
                        stamp=timestamp(at)
                        valid_at=stamp is not None and math.isfinite(stamp)
                        if valid_at:records.append((cwd,stamp))
                        if not isinstance(rollout,str) or not rollout.startswith('/') or '\x00' in rollout:
                            errors.append('Codex DB rollout path invalid');continue
                        try:real,keys=cached_rollout_keys(rollout)
                        except (OSError,ValueError):
                            errors.append('Codex DB rollout path invalid');continue
                        listed.add(real);listed_keys.update(keys)
                        if valid_at:
                            if stamp>rollouts.get(real,float('-inf')):rollouts[real]=stamp
                            for key in keys:
                                if stamp>rollout_key_map.get(key,float('-inf')):rollout_key_map[key]=stamp
                        else:
                            invalid_rollouts.add(real);invalid_rollout_keys.update(keys)
        finally:os.close(dir_fd)
    return {'records':records,'rollouts':rollouts,'invalid_rollouts':invalid_rollouts,'listed':listed,
            'rollout_keys':rollout_key_map,'invalid_rollout_keys':invalid_rollout_keys,'listed_keys':listed_keys,'errors':errors}


class ActivityIndex:
    def __init__(self,home,now=None,max_records=100000):
        self.home=Path(home);self.now=time.time() if now is None else now;self.max_records=max_records
        self.records=[];self.errors=[];self.sources={};self.visited=0
        self.rollout_activity={};self.rollout_invalid=set()
        self.rollout_key_activity={};self.rollout_key_invalid=set()

    def record_rollout(self,path,at):
        stamp=timestamp(at)
        if not isinstance(path,str) or not path.startswith('/') or stamp is None or not math.isfinite(stamp):return
        real=os.path.realpath(path)
        if stamp>self.rollout_activity.get(real,float('-inf')):self.rollout_activity[real]=stamp
        for key in rollout_keys(real):
            if stamp>self.rollout_key_activity.get(key,float('-inf')):self.rollout_key_activity[key]=stamp

    def rollout_last(self,path):
        hit=None
        for key in rollout_keys(path,include_zst_plain=True):
            val=self.rollout_key_activity.get(key)
            if val is not None and (hit is None or val>hit):hit=val
        real=os.path.realpath(path)
        for cand in (real,real[:-len('.zst')] if real.endswith(ZSTD_SUFFIX) else None):
            if cand is None:continue
            val=self.rollout_activity.get(cand)
            if val is not None and (hit is None or val>hit):hit=val
        return hit

    def rollout_has_invalid_clock(self,path):
        if any(key in self.rollout_key_invalid for key in rollout_keys(path,include_zst_plain=True)):return True
        real=os.path.realpath(path)
        if real in self.rollout_invalid:return True
        if real.endswith(ZSTD_SUFFIX) and real[:-len('.zst')] in self.rollout_invalid:return True
        return False

    def add(self,path,at,source,active=False):
        stamp=timestamp(at)
        if not isinstance(path,str) or not path.startswith('/') or stamp is None or not math.isfinite(stamp):return
        # Future timestamps are kept as recent, never used to age something out.
        self.records.append(Activity(os.path.realpath(path),stamp,source,active))

    def jsonl_metadata(self,path,source,head_bytes=65536):
        """Read only the first cwd string and filesystem mtime, never transcript time.

        Activity readers use 64 KiB for Claude, 16 KiB for Codex. A small JSON
        string extractor also works when the first transcript line exceeds the
        byte budget. No message body is decoded or retained. Codex compresses
        older rollouts to `.jsonl.zst` and keeps their mtime; the budget then
        applies to decompressed bytes. Returns False if the file was unreadable.
        """
        try:
            p=Path(path)
            if p.is_symlink() or not p.is_file():return True
            with p.open('rb') as f:
                if p.name.endswith(ZSTD_SUFFIX):
                    raw=compressed_head(f,head_bytes)
                    if raw is None:return False
                else:raw=f.read(head_bytes)
            head=raw.decode('utf-8',errors='replace')
            match=re.search(r'"cwd"\s*:\s*("(?:[^"\\]|\\.)*")',head)
            if match:
                cwd=json.loads(match.group(1))
                self.add(cwd,p.stat().st_mtime,source)
            return True
        except Exception as e:  # OSError, ValueError, zstd.ZstdError
            self.errors.append(source+': '+type(e).__name__);return True

    def walk(self,root,suffix):
        if not Path(root).exists():return
        for folder,dirs,files in os.walk(root,followlinks=False):
            dirs[:]=[d for d in dirs if not Path(folder,d).is_symlink() and d.lower() not in ('node_modules','.git','memory','memories')]
            for name in files:
                if self.visited>=self.max_records:
                    self.errors.append('Activity record budget reached');return
                if name.endswith(suffix if isinstance(suffix,str) else tuple(suffix)):
                    self.visited+=1;yield Path(folder,name)

    def claude(self):
        # projectFolders includes .claude and sibling .claude-* profiles.
        roots=[p/'projects' for p in self.home.glob('.claude*')
               if p.name=='.claude' or p.name.startswith('.claude-')]
        self.sources['claude']=any(root.is_dir() for root in roots)
        for root in roots:
            for path in self.walk(root,'.jsonl') or []:self.jsonl_metadata(path,'Claude Code')

    def codex(self):
        bases=codex_profile_bases(self.home)
        self.sources['codex']=any((base/'sessions').exists() for base in bases)
        # The activity source visits exactly today and the previous 29 local
        # calendar dates. This is separate from SessionCatalog's recursive scan.
        today=dt.datetime.fromtimestamp(self.now).date()
        unreadable=[];listed=set();listed_keys=set()
        for base in bases:
            root=base/'sessions'
            for offset in range(30):
                day=root/(today-dt.timedelta(days=offset)).strftime('%Y/%m/%d')
                for path in self.walk(day,('.jsonl',ZSTD_SUFFIX)) or []:
                    if not self.jsonl_metadata(path,'Codex',16384):unreadable.append(path)
            # Newer Codex installations list rollouts in SQLite. Its rollout_path keeps the
            # pre-compression `.jsonl` name.
            state=read_codex_state_dbs(base,self.home,self.max_records)
            for cwd,stamp in state['records']:self.add(cwd,stamp,'Codex DB')
            for real,stamp in state['rollouts'].items():self.record_rollout(real,stamp)
            for key,stamp in state['rollout_keys'].items():
                if stamp>self.rollout_key_activity.get(key,float('-inf')):self.rollout_key_activity[key]=stamp
            self.rollout_invalid.update(state['invalid_rollouts'])
            self.rollout_key_invalid.update(state['invalid_rollout_keys'])
            listed.update(state['listed'])
            listed_keys.update(state['listed_keys'])
            self.errors.extend(state['errors'])
        # Without zstd support, a compressed rollout counts only if the DB lists
        # it; otherwise project clocks could look older than they are.
        missing=[p for p in unreadable if os.path.realpath(str(p)[:-len('.zst')]) not in listed
                 and not any(k in listed_keys for k in rollout_keys(p,include_zst_plain=True))]
        self.sources['codexCompressed']={'read':_zstd is not None,'unreadable':len(unreadable),'uncovered':len(missing)}
        if missing:self.errors.append(f'Codex: {len(missing)} compressed session(s) unreadable without zstd (Python 3.14+)')

    def t3(self):
        db=self.home/'.t3/userdata/statev2.sqlite';self.sources['t3']=db.exists()
        if not db.exists():return
        try:
            with ro_sqlite(db) as c:
                query="SELECT json_extract(payload_json, '$.worktreePath'), updated_at, archived_at FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL LIMIT ?"
                for path,updated,archived in c.execute(query,(self.max_records,)):
                    # A NULL archive column means live now; archived threads use
                    # the later of update/archive times.
                    at=self.now if archived is None else max(timestamp(updated) or 0,timestamp(archived) or 0)
                    self.add(path,at,'T3 Code',active=archived is None)
        except sqlite3.Error:self.errors.append('T3 activity database unavailable or incompatible')

    def editors(self):
        from urllib.parse import unquote,urlparse
        for app in ('Code','Cursor','Windsurf','VSCodium'):
            root=self.home/'Library/Application Support'/app/'User/workspaceStorage'
            self.sources[app]=root.exists()
            for i,p in enumerate(root.glob('*/workspace.json')):
                if i>=self.max_records:
                    self.errors.append('Editor record budget reached');break
                if p.is_symlink() or p.stat().st_size>1_000_000:continue
                data=read_json(p)
                if not isinstance(data,dict):continue
                target=data.get('folder')
                if not isinstance(target,str):continue
                parsed=urlparse(target)
                if parsed.scheme!='file' or parsed.netloc not in ('','localhost'):continue
                path=unquote(parsed.path) if parsed.scheme else target
                try:
                    at=max(x.stat().st_mtime for x in [p.parent,p.parent/'state.vscdb'] if x.exists())
                    self.add(path,at,app)
                except OSError:continue

    def build(self):
        for adapter in (self.claude,self.codex,self.t3,self.editors):
            try:adapter()
            except (OSError,ValueError,sqlite3.Error) as e:self.errors.append(adapter.__name__+': '+str(e))
        return self

    def _index(self):
        # Rebuilt when records change; same answer as a linear max over
        # records (newest time, first-added on ties).
        key=(id(self.records),len(self.records))
        if getattr(self,'_index_key',None)!=key:
            entries=[]
            for i,r in enumerate(self.records):
                p=os.path.abspath(r.path)
                if p.startswith('//'):entries=None;break
                entries.append((p,(r.at,-i),r))
            self._index_value=SubtreeIndex(entries) if entries is not None else None
            self._index_key=key
        return self._index_value

    def last(self,path,include_ancestors=False):
        path=os.path.realpath(path)
        index=self._index()
        if index is None or path.startswith('//'):
            matches=[r for r in self.records if inside(r.path,path) or (include_ancestors and inside(path,r.path))]
            return max(matches,key=lambda r:r.at) if matches else None
        hits=[h for h in (index.subtree(path),index.ancestors(path) if include_ancestors else None) if h is not None]
        return max(hits,key=lambda h:h[0])[1] if hits else None

    def report(self,path=None):
        records=self.records if path is None else [r for r in self.records if inside(r.path,path) or inside(path,r.path)]
        return {'sources':self.sources,'errors':list(dict.fromkeys(self.errors)),'records':[dataclasses.asdict(r) for r in records]}
