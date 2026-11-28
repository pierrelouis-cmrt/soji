"""Disposable metadata and Git fixtures for executable-derived adapter contracts."""
from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parent))
from soji_cli.engine import Finding

from soji_cli.activity import ActivityIndex
from soji_cli import activity as activity_mod
from soji_cli.apps import InstalledTools
from soji_cli.catalogs import codex_writer_ids, codex_process_freshness, expand_catalogs, runtime_catalog, document_versions
from soji_cli.gitstate import GitInspector


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.home=Path(self.temp.name)
        self.now=dt.datetime(2026,11,7,12).timestamp()
        self.env=patch.dict(os.environ,{'CODEX_HOME':''});self.env.start()
    def tearDown(self):self.env.stop();self.temp.cleanup()
    def file(self,path,text,mtime=1000):
        p=self.home/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(text)
        os.utime(p,(mtime,mtime));return p
    def test_metadata_head_uses_first_cwd_and_mtime(self):
        p=self.file('head.jsonl',json.dumps({'cwd':'/fixture/project','timestamp':'2099-01-01'})+'\n'+json.dumps({'cwd':'/wrong'})+'\n',1234)
        a=ActivityIndex(self.home);a.jsonl_metadata(p,'Claude Code')
        self.assertEqual([(r.path,r.at) for r in a.records],[('/fixture/project',1234)])
    def test_metadata_extracts_cwd_without_decoding_large_transcript(self):
        p=self.file('large.jsonl','{"cwd":"/fixture/quoted\\"path","message":"'+'x'*100000+'"}',4321)
        a=ActivityIndex(self.home);a.jsonl_metadata(p,'Claude Code')
        self.assertEqual(a.records[0].path,'/fixture/quoted"path')
        self.assertNotIn('message',str(a.report()))
    def test_no_tail_fallback_and_symlinks_not_read(self):
        p=self.file('tail.jsonl','x'*65536+'\n{"cwd":"/fixture/tail"}')
        link=self.home/'link.jsonl';link.symlink_to(p)
        a=ActivityIndex(self.home);a.jsonl_metadata(p,'Claude Code');a.jsonl_metadata(link,'Claude Code')
        self.assertEqual(a.records,[])
    def test_claude_profile_roots(self):
        for name in ('.claude','.claude-work','.claudex'):
            self.file(name+'/projects/p/session.jsonl','{"cwd":"/fixture/'+name+'"}')
        a=ActivityIndex(self.home);a.claude()
        self.assertEqual({Path(r.path).name for r in a.records},{'.claude','.claude-work'})
    def test_codex_override_30_dates_and_16k_head(self):
        base=self.home/'custom-codex'
        for days in (0,29,30):
            day=dt.datetime.fromtimestamp(self.now).date()-dt.timedelta(days=days)
            self.file('custom-codex/sessions/'+day.strftime('%Y/%m/%d')+'/rollout.jsonl','{"payload":{"cwd":"/fixture/day'+str(days)+'"}}')
        self.file('custom-codex/sessions/2026/11/07/late.jsonl',' '*16384+'{"cwd":"/fixture/late"}')
        with patch.dict(os.environ,{'CODEX_HOME':str(base)}):
            a=ActivityIndex(self.home,self.now);a.codex()
        self.assertEqual({Path(r.path).name for r in a.records},{'day0','day29'})
    def test_t3_unarchived_now_archived_max_and_deleted_excluded(self):
        db=self.home/'.t3/userdata/statev2.sqlite';db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE orchestration_v2_projection_threads(payload_json,updated_at,archived_at,deleted_at)')
            c.executemany('INSERT INTO orchestration_v2_projection_threads VALUES(?,?,?,?)',[
                (json.dumps({'worktreePath':'/fixture/live'}),'2026-01-01T00:00:00Z',None,None),
                (json.dumps({'worktreePath':'/fixture/archived'}),'2026-01-01T00:00:00Z','2026-02-01T00:00:00Z',None),
                (json.dumps({'worktreePath':'/fixture/deleted'}),'2026-01-01T00:00:00Z',None,'yes')])
        a=ActivityIndex(self.home,self.now);a.t3();records={Path(r.path).name:r for r in a.records}
        self.assertEqual(set(records),{'live','archived'});self.assertEqual(records['live'].at,self.now)
        self.assertTrue(records['live'].active);self.assertEqual(records['archived'].at,dt.datetime(2026,2,1,tzinfo=dt.timezone.utc).timestamp())
    def test_last_is_directory_boundary_descendant_query(self):
        a=ActivityIndex(self.home);a.add('/fixture/project/sub',200,'test');a.add('/fixture/project-other',300,'test')
        self.assertEqual(a.last('/fixture/project').at,200)
        self.assertIsNone(a.last('/fixture/project/sub/deep'))
        self.assertEqual(a.last('/fixture/project/sub/deep',include_ancestors=True).at,200)
    def test_editor_uses_storage_directory_or_state_db(self):
        p=self.file('Library/Application Support/Code/User/workspaceStorage/id/workspace.json',json.dumps({'folder':'file:///fixture/space%20name'}),900)
        os.utime(p.parent,(100,100))
        a=ActivityIndex(self.home);a.editors();self.assertEqual(a.records[0].at,100)
        self.assertEqual(a.records[0].path,'/fixture/space name')
        self.file(str(p.parent.relative_to(self.home))+'/state.vscdb','',200)
        os.utime(p.parent,(100,100));a=ActivityIndex(self.home);a.editors();self.assertEqual(a.records[0].at,200)
    def zst(self,path,text,mtime=1000):
        from compression import zstd
        p=self.home/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(zstd.compress(text.encode()))
        os.utime(p,(mtime,mtime));return p
    def codex_day(self,offset=10):
        return (dt.datetime.fromtimestamp(self.now).date()-dt.timedelta(days=offset)).strftime('%Y/%m/%d')
    @unittest.skipUnless(activity_mod._zstd,'needs compression.zstd (Python 3.14+)')
    def test_codex_compressed_rollout_head_and_mtime(self):
        meta=json.dumps({'type':'session_meta','payload':{'cwd':'/fixture/zst'}})
        self.zst(f'.codex/sessions/{self.codex_day()}/rollout-a.jsonl.zst',meta+'\n'+'x'*100000,4321)
        # cwd beyond the 16 KiB decompressed head is not read, as for .jsonl.
        self.zst(f'.codex/sessions/{self.codex_day()}/rollout-b.jsonl.zst','y'*20000+'"cwd":"/late"',4321)
        a=ActivityIndex(self.home,self.now);a.codex()
        self.assertEqual([(r.path,r.at,r.source) for r in a.records],[('/fixture/zst',4321,'Codex')])
        self.assertEqual(a.errors,[])
        # Corrupt data is an error (fail closed), not a crash.
        self.file(f'.codex/sessions/{self.codex_day()}/rollout-c.jsonl.zst','not zstd')
        a=ActivityIndex(self.home,self.now);a.codex();self.assertTrue(a.errors)
    def test_codex_compressed_without_zstd_needs_db_coverage(self):
        day=self.codex_day()
        for name in ('listed','unlisted'):
            self.file(f'.codex/sessions/{day}/rollout-{name}.jsonl.zst','opaque')
        db=self.home/'.codex/state_5.sqlite'
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/db',5000,str(self.home/f'.codex/sessions/{day}/rollout-listed.jsonl')))
        with patch.object(activity_mod,'_zstd',None):
            a=ActivityIndex(self.home,self.now);a.codex()
        self.assertEqual(a.sources['codexCompressed'],{'read':False,'unreadable':2,'uncovered':1})
        self.assertEqual(len(a.errors),1);self.assertIn('compressed',a.errors[0])
        self.assertEqual([r.path for r in a.records],['/fixture/db'])
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/db',5000,str(self.home/f'.codex/sessions/{day}/rollout-unlisted.jsonl')))
        with patch.object(activity_mod,'_zstd',None):
            a=ActivityIndex(self.home,self.now);a.codex()
        self.assertEqual(a.errors,[])
    def test_codex_catalog_idle_boundaries_and_process_freshness(self):
        self.assertEqual(codex_process_freshness(0),300)
        self.assertEqual(codex_process_freshness(0.01),300)
        self.assertEqual(codex_process_freshness(2),7200)

    def test_catalog_compressed_session_and_live_lock_retention(self):
        p=self.file('.codex/archived_sessions/rollout-12345678.jsonl.zst','compressed fixture',1000)
        self.file('.codex/thread-writer-locks/12345678.lock','')
        root=str(p.parent)
        def finding(path):return Finding(str(path),100,100,1,1000,'Agent and editor history','session')
        initial=finding(root);initial.hint_id='codex-sessions'
        scanner=SimpleNamespace(home=self.home,now=self.now,activity=None,writer_ids=None,processes=[],recent_activity_hours=0,findings=[initial],
            nodes={str(p):SimpleNamespace(path=str(p),directory=False)},classify=lambda node:finding(node.path))
        rows=expand_catalogs(scanner)
        self.assertEqual(len(rows),1);self.assertEqual(rows[0].path,str(p))
        self.assertNotIn('careful',rows[0].levels);self.assertIn('careful',rows[0].mode_holds)
        self.assertEqual(rows[0].levels['balanced'],1440);self.assertEqual(rows[0].levels['aggressive'],720)
        self.assertEqual(rows[0].catalog_min_hours,{'careful':None,'balanced':1440,'aggressive':720})
        self.assertEqual(rows[0].last_activity,self.now)
        self.assertFalse(rows[0].decide('aggressive',self.now)[0])

    def test_codex_db_updated_at_protects_old_rollout_and_zst(self):
        old=self.now-90*86400;recent=self.now-5*86400
        plain=self.file('.codex/sessions/2026/08/01/rollout-plain.jsonl','{}',old)
        zst=self.file('.codex/archived_sessions/rollout-zst.jsonl.zst','compressed',old)
        db=self.home/'.codex/state_5.sqlite'
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(recent),str(plain)))
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(recent),str(zst)[:-len('.zst')]))
        activity=ActivityIndex(self.home,self.now);activity.codex()
        def finding(path):return Finding(str(path),100,100,1,old,'Agent and editor history','session')
        initials=[]
        nodes={}
        for target in (plain,zst):
            init=finding(target.parent);init.hint_id='codex-sessions';initials.append(init)
            nodes[str(target)]=SimpleNamespace(path=str(target),directory=False)
        scanner=SimpleNamespace(home=self.home,now=self.now,activity=activity,writer_ids=set(),processes=[],recent_activity_hours=0,
            findings=initials,nodes=nodes,classify=lambda node:finding(node.path))
        rows=expand_catalogs(scanner)
        self.assertEqual(len(rows),2)
        for row in rows:
            self.assertEqual(row.last_activity,int(recent))
            for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,self.now)[0],(row.path,mode))

    def test_codex_unreadable_and_symlink_writer_locks_fail_closed(self):
        old=self.now-90*86400
        p=self.file('.codex/sessions/2026/08/01/rollout-old.jsonl','{}',old)
        locks=self.home/'.codex/thread-writer-locks';locks.mkdir(parents=True)
        locks.chmod(0)
        try:
            with self.assertRaises(OSError):codex_writer_ids(self.home)
            def finding(path):return Finding(str(path),100,100,1,old,'Agent and editor history','session')
            initial=finding(p.parent);initial.hint_id='codex-sessions'
            scanner=SimpleNamespace(home=self.home,now=self.now,activity=None,writer_ids=None,processes=[],recent_activity_hours=0,
                findings=[initial],nodes={str(p):SimpleNamespace(path=str(p),directory=False)},classify=lambda node:finding(node.path))
            row=expand_catalogs(scanner)[0]
            self.assertTrue(any('writer locks unreadable' in h for h in row.holds),row.holds)
            for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,self.now)[0])
        finally:locks.chmod(0o700)
        locks.rmdir();locks.symlink_to(self.home)
        with self.assertRaises(OSError):codex_writer_ids(self.home)

    def test_activity_errors_hold_expanded_sessions_and_preserve_smart_rule(self):
        old=self.now-90*86400
        p=self.file('.claude/projects/p/old.jsonl','{}',old)
        activity=ActivityIndex(self.home,self.now);activity.errors.append('Codex DB schema unavailable')
        def finding(path):return Finding(str(path),100,100,1,old,'Other files','session',smart_rule='No hint matched; review only')
        initial=finding(p.parent);initial.hint_id='claude-sessions';initial.smart_rule='session policy summary'
        node=SimpleNamespace(path=str(p),directory=False,size=100,apparent=100,files=1,newest=old)
        scanner=SimpleNamespace(home=self.home,now=self.now,activity=activity,writer_ids=set(),processes=[],recent_activity_hours=0,
            findings=[initial],nodes={str(p):node},classify=lambda n:finding(n.path))
        row=expand_catalogs(scanner)[0]
        self.assertIn('Activity source verification incomplete',row.holds)
        self.assertEqual(row.smart_rule,'session policy summary')
        for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,self.now)[0])

    def test_claude_running_holds_recent_session(self):
        stamp=self.now-10800
        p=self.file('.claude/projects/p/live.jsonl','{}',stamp)
        def finding(path):return Finding(str(path),100,100,1,stamp,'Agent and editor history','session')
        initial=finding(p.parent);initial.hint_id='claude-sessions'
        node=SimpleNamespace(path=str(p),directory=False,size=100,apparent=100,files=1,newest=stamp)
        scanner=SimpleNamespace(home=self.home,now=self.now,activity=None,writer_ids=set(),processes=['/fixture/bin/claude'],recent_activity_hours=4,
            findings=[initial],nodes={str(p):node},classify=lambda n:finding(n.path))
        row=expand_catalogs(scanner)[0]
        self.assertTrue(any('Claude Code is running' in h for h in row.holds),row.holds)

    def test_codex_home_override_does_not_hide_default_profile_locks_or_db(self):
        from soji_cli.engine import Scanner
        from corpus import hermetic
        old=time.time()-90*86400
        p=self.file('.codex/sessions/2026/08/01/rollout-12345678.jsonl','{}\n',old)
        other=self.home/'other-codex';other.mkdir()
        # Case 1: lock lives in ~/.codex while CODEX_HOME points elsewhere.
        lock=self.file('.codex/thread-writer-locks/12345678.lock','')
        with hermetic(str(self.home)),patch.dict(os.environ,{'CODEX_HOME':str(other)}):
            s=Scanner([str(self.home)],home=str(self.home),min_bytes=0);s.run()
            row=next(f for f in s.findings if f.path==str(p.resolve()))
            self.assertTrue(any('writer lock' in h for h in row.holds),row.holds)
            for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,s.now)[0])
        lock.unlink()
        # Case 2: recent updated_at lives in ~/.codex/state_5.sqlite while CODEX_HOME points elsewhere.
        db=self.home/'.codex/state_5.sqlite'
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(time.time()-3600),str(p.resolve())))
        with hermetic(str(self.home)),patch.dict(os.environ,{'CODEX_HOME':str(other)}):
            s=Scanner([str(self.home)],home=str(self.home),min_bytes=0);s.run()
            row=next(f for f in s.findings if f.path==str(p.resolve()))
            for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,s.now)[0])

    def test_codex_db_unreadable_dir_missing_rollout_col_and_invalid_timestamp_hold(self):
        old=self.now-90*86400
        p=self.file('.codex/sessions/2026/08/01/rollout-check.jsonl','{}\n',old)
        db=self.home/'.codex/state_5.sqlite'
        # 1. Missing rollout_path column -> ActivityIndex.errors non-empty -> holds rollout.
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER)')
            c.execute('INSERT INTO threads VALUES(?,?)',('/fixture/p',int(self.now)))
        a=ActivityIndex(self.home,self.now);a.codex()
        self.assertTrue(any('schema' in e for e in a.errors),a.errors)
        db.unlink()
        # 2. Matching row with invalid updated_at -> rollout held explicitly.
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at TEXT,rollout_path TEXT)')
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p','not-a-timestamp',str(p)))
        a=ActivityIndex(self.home,self.now);a.codex()
        self.assertTrue(a.rollout_has_invalid_clock(str(p)))
        def finding(path):return Finding(str(path),100,100,1,old,'Agent and editor history','session')
        initial=finding(p.parent);initial.hint_id='codex-sessions'
        scanner=SimpleNamespace(home=self.home,now=self.now,activity=a,writer_ids=set(),processes=[],recent_activity_hours=0,
            findings=[initial],nodes={str(p):SimpleNamespace(path=str(p),directory=False)},classify=lambda n:finding(n.path))
        row=expand_catalogs(scanner)[0]
        self.assertTrue(any('DB timestamp unreadable' in h for h in row.holds),row.holds)
        for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,self.now)[0])
        db.unlink()
        # 3. Unreadable .codex directory -> ActivityIndex.errors non-empty.
        codex_dir=self.home/'.codex';codex_dir.chmod(0)
        try:
            a=ActivityIndex(self.home,self.now);a.codex()
            self.assertTrue(any('unreadable' in e for e in a.errors),a.errors)
        finally:codex_dir.chmod(0o700)

    def test_nan_and_inf_timestamps_never_pass_session_policy(self):
        old=self.now-90*86400
        for kw in ({'last_activity':float('nan')},{'date_added':float('nan')},{'newest':float('nan')},{'last_activity':float('inf')},{'last_activity':True}):
            f=Finding('/fixture/rollout.jsonl',100,100,1,kw.get('newest',old),'Agent and editor history','session',
                      hint_id='codex-sessions',tier='userData',list_only=False,managed=True,comes_back='gone',
                      levels={'balanced':1440,'aggressive':720},
                      catalog_min_hours={'careful':None,'balanced':1440,'aggressive':720},
                      date_added=kw.get('date_added'),last_activity=kw.get('last_activity'))
            for mode in ('careful','balanced','aggressive'):
                self.assertFalse(f.decide(mode,self.now)[0],(kw,mode))

    def test_codex_sqlite_home_env_and_config_toml_protect_rollout_and_fail_closed(self):
        from soji_cli.catalogs import verify_codex_live_before_move
        from soji_cli.engine import Scanner
        from soji_cli.safety import SafetyRefusal
        from corpus import hermetic
        old=time.time()-90*86400
        p=self.file('.codex/sessions/2026/08/01/rollout-sqhome.jsonl','{}\n',old)
        sq_dir=self.home/'codex-sqlite';sq_dir.mkdir()
        db=sq_dir/'state_5.sqlite'
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(time.time()-3600),str(p.resolve())))
        # 1. CODEX_SQLITE_HOME env var protects rollout in scan and final guard.
        with hermetic(str(self.home)),patch.dict(os.environ,{'CODEX_SQLITE_HOME':str(sq_dir)}):
            s=Scanner([str(self.home)],home=str(self.home),min_bytes=0);s.run()
            row=next(f for f in s.findings if f.path==str(p.resolve()))
            for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,s.now)[0],mode)
            with self.assertRaises(SafetyRefusal):verify_codex_live_before_move(str(p.resolve()),str(self.home.resolve()),'balanced')
        # 2. config.toml sqlite_home protects rollout in scan and final guard.
        cfg=self.home/'.codex/config.toml';cfg.write_text(f'sqlite_home = "{sq_dir}"\n')
        with hermetic(str(self.home)):
            s=Scanner([str(self.home)],home=str(self.home),min_bytes=0);s.run()
            row=next(f for f in s.findings if f.path==str(p.resolve()))
            for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,s.now)[0],mode)
            with self.assertRaises(SafetyRefusal):verify_codex_live_before_move(str(p.resolve()),str(self.home.resolve()),'balanced')
        # 3. Malformed config.toml fails closed.
        cfg.write_text('sqlite_home = [\n')
        with hermetic(str(self.home)):
            s=Scanner([str(self.home)],home=str(self.home),min_bytes=0);s.run()
            row=next(f for f in s.findings if f.path==str(p.resolve()))
            self.assertIn('Activity source verification incomplete',row.holds)
            with self.assertRaises(SafetyRefusal):verify_codex_live_before_move(str(p.resolve()),str(self.home.resolve()),'balanced')

    def test_codex_profile_root_handles_mixed_case_and_nested_sessions_dir(self):
        from soji_cli.catalogs import codex_profile_root
        home=str(self.home.resolve())
        other=str((self.home/'unrelated-codex').resolve())
        with patch.dict(os.environ,{'CODEX_HOME':other}):
            mixed=os.path.join(home,'.codex','Sessions','2026','08','01','rollout-a.jsonl')
            nested=os.path.join(home,'.codex','sessions','2025','sessions','rollout-b.jsonl')
            self.assertEqual(codex_profile_root(mixed,home),os.path.join(home,'.codex'))
            self.assertEqual(codex_profile_root(nested,home),os.path.join(home,'.codex'))

    def test_codex_db_rejects_relative_and_nul_rollout_paths(self):
        from soji_cli.activity import read_codex_state_dbs
        for bad in ('sessions/relative.jsonl','/tmp/bad\x00path.jsonl','',None):
            with self.subTest(bad=bad):
                base=self.home/('malformed-'+str(abs(hash(repr(bad)))));base.mkdir()
                db=base/'state_5.sqlite'
                with closing(sqlite3.connect(db)) as c,c:
                    c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
                    c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(self.now),bad))
                state=read_codex_state_dbs(base,self.home)
                self.assertTrue(any('rollout path invalid' in e for e in state['errors']),state)
                self.assertEqual(state['rollouts'],{})
                self.assertEqual(state['listed'],set())

    def test_codex_sqlite_missing_and_symlink_sources_fail_closed_and_ro_sqlite_nofollow(self):
        from soji_cli.activity import read_codex_state_dbs
        from soji_cli.util import ro_sqlite
        profile=self.home/'.codex';profile.mkdir(parents=True,exist_ok=True)
        # 1. Missing configured CODEX_SQLITE_HOME must fail closed.
        missing=self.home/'does-not-exist-sqlite'
        with patch.dict(os.environ,{'CODEX_SQLITE_HOME':str(missing)}):
            state=read_codex_state_dbs(profile,self.home)
        self.assertTrue(any('missing' in e for e in state['errors']),state)
        # 2. Symlinked CODEX_SQLITE_HOME pointing to profile (dedup collision) must fail closed.
        link_dir=self.home/'codex-link';link_dir.symlink_to(profile)
        with patch.dict(os.environ,{'CODEX_SQLITE_HOME':str(link_dir)}):
            state=read_codex_state_dbs(profile,self.home)
        self.assertTrue(any('not a regular directory' in e for e in state['errors']),state)
        # 3. ro_sqlite(..., nofollow=True) rejects symlinked DB rather than resolving it.
        real_db=self.home/'real.sqlite'
        with closing(sqlite3.connect(real_db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
        link_db=self.home/'link.sqlite';link_db.symlink_to(real_db)
        with self.assertRaises(OSError):
            with ro_sqlite(link_db,nofollow=True):pass
        # 4. Temporary symlink swap during sqlite3.connect restored before post-lstat is caught via open fd check.
        other_db=self.home/'older.sqlite'
        with closing(sqlite3.connect(other_db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
        real_connect=sqlite3.connect
        def swap_during_connect(db_uri,*args,**kwargs):
            backup=self.home/'real.sqlite.bak'
            os.rename(real_db,backup)
            os.symlink(other_db,real_db)
            try:return real_connect(db_uri,*args,**kwargs)
            finally:
                real_db.unlink()
                os.rename(backup,real_db)
        with patch('soji_cli.util.sqlite3.connect',side_effect=swap_during_connect):
            with self.assertRaises(OSError):
                with ro_sqlite(real_db,nofollow=True):pass

    def test_python310_toml_fallback_parses_quoted_keys_and_fails_closed(self):
        from soji_cli.activity import _parse_toml_sqlite_home_fallback, codex_sqlite_dirs
        sq_dir=self.home/'quoted-sq';sq_dir.mkdir()
        for raw,expected in [
            (f'"sqlite_home" = "{sq_dir}"\n',str(sq_dir)),
            (f"'sqlite_home' = '{sq_dir}' # comment\n",str(sq_dir)),
            (f'"\\u0073qlite_home" = "{sq_dir}"\n',str(sq_dir)),
            (f'# comment\u2028[section]\nsqlite_home = "{sq_dir}"\n',str(sq_dir)),
            (f'# crlf\r\nsqlite_home = "{sq_dir}"\r\n',str(sq_dir)),
        ]:
            has_key,val=_parse_toml_sqlite_home_fallback(raw)
            self.assertTrue(has_key,raw);self.assertEqual(val,expected)
        for bad in (
            'sqlite_home = """/abs/path"""\n',
            'notes = """\nline\n"""\nsqlite_home = "/abs/path"\n',
            'sqlite_home = 123\n',
            '# bare cr\r[section]\nsqlite_home = "/abs/path"\n',
            'other = [ # ]\n["a"],\n]\nsqlite_home = "/abs/path"\n',
            'a.b = [ # ]\n["a"],\n]\nsqlite_home = "/abs/path"\n',
            'inline = { # }\n}\nsqlite_home = "/abs/path"\n',
        ):
            with self.assertRaises(ValueError,msg=bad):_parse_toml_sqlite_home_fallback(bad)
        # Simulate Python 3.10 without tomllib through codex_sqlite_dirs.
        profile=self.home/'.codex';profile.mkdir(parents=True,exist_ok=True)
        (profile/'config.toml').write_text(f'# comment\u2028[section]\n"sqlite_home" = "{sq_dir}"\n')
        real_import=__import__
        def no_tomllib(name,*args,**kwargs):
            if name=='tomllib':raise ImportError('no tomllib')
            return real_import(name,*args,**kwargs)
        with patch('builtins.__import__',side_effect=no_tomllib):
            dirs,errors=codex_sqlite_dirs(profile,self.home)
        self.assertEqual(errors,[])
        self.assertIn(sq_dir,dirs)

    def test_targeted_codex_db_read_skips_unrelated_rollout_keys(self):
        from soji_cli.activity import read_codex_state_dbs
        old=int(self.now-90*86400);recent=int(self.now-3600)
        target=self.file('.codex/sessions/2026/08/01/rollout-target.jsonl','{}\n',old)
        db=self.home/'.codex/state_5.sqlite'
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
            rows=[('/fixture/p',old,str(self.home/f'.codex/sessions/2026/08/01/rollout-other-{i}.jsonl')) for i in range(2000)]
            rows.append(('/fixture/p',recent,str(target.resolve())))
            c.executemany('INSERT INTO threads VALUES(?,?,?)',rows)
        state=read_codex_state_dbs(self.home/'.codex',self.home,target_path=str(target.resolve()))
        self.assertEqual(state['errors'],[])
        self.assertEqual(len(state['rollouts']),1)
        self.assertEqual(state['rollouts'][os.path.realpath(str(target))],recent)

    def test_mixed_case_codex_paths_match_db_activity_on_case_insensitive_volume(self):
        from soji_cli.activity import _is_case_insensitive_dir
        from soji_cli.catalogs import verify_codex_live_before_move
        from soji_cli.engine import Scanner
        from soji_cli.safety import SafetyRefusal
        from corpus import hermetic
        if not _is_case_insensitive_dir(self.home):
            self.skipTest('volume is case-sensitive')
        old=time.time()-90*86400;recent=int(time.time()-3600)
        plain=self.file('.codex/Sessions/2026/08/01/rollout-mixed.jsonl','{}\n',old)
        zst=self.file('.codex/Sessions/2026/08/01/rollout-mixed-zst.jsonl.zst','compressed',old)
        # DB rows use lowercase 'sessions' while on-disk directory is 'Sessions'.
        lower_plain=str(plain.resolve()).replace('/Sessions/','/sessions/')
        lower_zst_plain=str(zst.resolve()).replace('/Sessions/','/sessions/')[:-len('.zst')]
        db=self.home/'.codex/state_5.sqlite'
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',recent,lower_plain))
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',recent,lower_zst_plain))
        with hermetic(str(self.home)):
            s=Scanner([str(self.home)],home=str(self.home),min_bytes=0);s.run()
            for target in (plain,zst):
                row=next(f for f in s.findings if f.path==str(target.resolve()))
                for mode in ('careful','balanced','aggressive'):
                    self.assertFalse(row.decide(mode,s.now)[0],(target,mode))
                with self.assertRaises(SafetyRefusal):
                    verify_codex_live_before_move(str(target.resolve()),str(self.home.resolve()),'balanced')

    def test_catalog_process_freshness_all_modes_and_exact_boundary(self):
        p=self.file('.codex/sessions/rollout-old.jsonl','{}',self.now-10800)
        root=str(p.parent)
        def finding(path):return Finding(str(path),100,100,1,self.now-10800,'Agent and editor history','session')
        initial=finding(root);initial.hint_id='codex-sessions'
        scanner=SimpleNamespace(home=self.home,now=self.now,activity=None,writer_ids=None,processes=['/fixture/bin/codex'],recent_activity_hours=4,
            findings=[initial],nodes={str(p):SimpleNamespace(path=str(p),directory=False)},classify=lambda node:finding(node.path))
        row=expand_catalogs(scanner)[0]
        self.assertIn('Codex is running',row.holds[0])
        for mode in ('careful','balanced','aggressive'):self.assertFalse(row.decide(mode,self.now)[0])
        scanner.recent_activity_hours=3
        self.assertEqual(expand_catalogs(scanner)[0].holds,[])
        scanner.recent_activity_hours=4;scanner.processes=['/fixture/bin/codex-helper']
        self.assertEqual(expand_catalogs(scanner)[0].holds,[])

    def test_runtime_process_snapshot_available_busy_and_unavailable(self):
        with patch('soji_cli.catalogs.json_command',side_effect=[{},{}]),patch('soji_cli.catalogs.command',return_value=(0,'123 /usr/bin/other\n','')):
            data=runtime_catalog()
        self.assertTrue(data['available']);self.assertTrue(data['processesAvailable']);self.assertEqual(data['busyProcesses'],[])
        with patch('soji_cli.catalogs.json_command',side_effect=[{},{}]),patch('soji_cli.catalogs.command',return_value=(0,'123 /Applications/Xcode.app/usr/bin/xcodebuild\n456 /usr/bin/simctl\n','')):
            data=runtime_catalog()
        self.assertFalse(data['available']);self.assertTrue(data['busy'])
        self.assertEqual([p['name'] for p in data['busyProcesses']],['xcodebuild','simctl'])
        for output in ((-1,'','unavailable'),(0,'',''),(0,'malformed','')):
            with patch('soji_cli.catalogs.json_command',side_effect=[{},{}]),patch('soji_cli.catalogs.command',return_value=output):
                data=runtime_catalog()
            self.assertFalse(data['available']);self.assertFalse(data['processesAvailable']);self.assertIsNone(data['busy'])

    def test_document_versions_explicit_unavailable(self):
        for result in (None,{'error':'native failure'},'bad output'):
            with patch('soji_cli.catalogs.native',return_value=result):data=document_versions('/fixture/document')
            self.assertFalse(data['available']);self.assertIn('error',data);self.assertNotIn('versions',data)

    def test_codex_lock_names_strip_extension_and_reject_short_ids(self):
        self.file('.codex/thread-writer-locks/12345678.lock','private ignored')
        self.file('.codex/thread-writer-locks/short.lock','')
        self.assertEqual(codex_writer_ids(self.home),{'12345678'})
    def test_jsonc_comments_do_not_break_url_or_quoted_command(self):
        p=self.file('mcp.jsonc','// header\n{"url":"https://example.invalid",/*block*/"command":"/fixture/tool"}')
        t=InstalledTools(self.home);data=t.config_json(p);t.extract(data,'fixture')
        self.assertEqual(data['url'],'https://example.invalid');self.assertEqual(t.targets,[('/fixture/tool','fixture')])
        self.file('oversize.json',' '*4000001);self.assertIsNone(t.config_json(self.home/'oversize.json'))
    def git(self,repo,*args):
        return subprocess.run(['/usr/bin/git','-C',str(repo),*args],check=True,capture_output=True,text=True).stdout.strip()
    def repo(self,branch='main'):
        repo=self.home/'repo';repo.mkdir();self.git(repo,'init','-b',branch)
        self.git(repo,'config','user.email','fixture@example.invalid');self.git(repo,'config','user.name','Fixture')
        (repo/'file').write_text('one');self.git(repo,'add','file');self.git(repo,'commit','-m','fixture');return repo
    def test_git_recognizes_trunk_and_locked_worktree(self):
        repo=self.repo('trunk');work=self.home/'work';self.git(repo,'worktree','add','--detach',str(work))
        self.git(repo,'worktree','lock',str(work))
        state=GitInspector().inspect(str(work),True)
        self.assertEqual(state['defaultBranch'],'trunk');self.assertFalse(state['unmerged']);self.assertTrue(state['locked'])
    def test_git_origin_head_precedes_unrelated_local_main(self):
        repo=self.repo();first=self.git(repo,'rev-parse','HEAD')
        self.git(repo,'update-ref','refs/remotes/origin/trunk',first)
        self.git(repo,'symbolic-ref','refs/remotes/origin/HEAD','refs/remotes/origin/trunk')
        (repo/'file').write_text('two');self.git(repo,'commit','-am','new commit only local main')
        work=self.home/'work';self.git(repo,'worktree','add','--detach',str(work))
        state=GitInspector().inspect(str(work),True)
        self.assertEqual(state['defaultBranch'],'origin/trunk');self.assertTrue(state['unmerged']);self.assertTrue(state['unpushed'])

if __name__=='__main__':unittest.main()
