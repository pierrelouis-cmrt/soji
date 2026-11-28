"""Compound Claude session cleanup on disposable temp homes only (never ~/.claude)."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from soji_cli.cleanup import Cleaner,create_plan,digest,validate_plan
from soji_cli.engine import Scanner

OLD=90*86400


class CompoundSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='soji-sessions-');self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name).resolve()/'home';self.home.mkdir()
        self.trash=self.home/'.Trash';self.state=Path(self.tmp.name).resolve()/'state'
        self.proj=self.home/'.claude/projects/-code-x';(self.home/'code/x').mkdir(parents=True)
        self.transcript=self.write('sess.jsonl',json.dumps({'cwd':str(self.home/'code/x'),'timestamp':'2020-01-01T00:00:00Z'})+'\n')
        self.subagents=self.write('sess/subagents/agent.jsonl','{}\n').parent
        self.tool_results=self.write('sess/tool-results/out.txt','tool output').parent
        self.memory=self.write('memory/MEMORY.md','keep me').parent
        self.age(self.home,OLD)
        context=patch.object(Scanner,'collect_context',lambda self:None);context.start();self.addCleanup(context.stop)
        self.cleaner=Cleaner(self.state,context=False,trash_directory=self.trash)
    def write(self,rel,text):
        p=self.proj/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(text);return p
    def age(self,root,seconds):
        stamp=time.time()-seconds
        for d,dirs,files in os.walk(root,topdown=False):
            for n in files+dirs:os.utime(os.path.join(d,n),(stamp,stamp),follow_symlinks=False)
        os.utime(root,(stamp,stamp))
    def scan(self):
        s=Scanner([str(self.home)],home=str(self.home),context=False,min_bytes=0);s.run();self.assertFalse(s.error);return s
    def session(self,s):
        return next(f for f in s.findings if f.hint_id=='claude-sessions' and f.path==str(self.transcript))
    def plan(self,mode='balanced',method='trash'):
        p=create_plan(self.scan(),mode,method=method);self.assertEqual(len(p['items']),1,p['items']);return p

    def test_row_measures_members_once_and_excludes_memory(self):
        s=self.scan();f=self.session(s)
        self.assertEqual([m['path'] for m in f.members],[str(self.transcript),str(self.subagents),str(self.tool_results)])
        self.assertEqual(f.size,sum(s.nodes[m['path']].size for m in f.members))
        self.assertEqual(f.files,3)
        rows=[g for g in s.findings if g.hint_id=='claude-sessions']
        self.assertEqual(len(rows),1,'sidecar JSONL must not also be its own row')
        self.assertFalse(any('memory' in m['path'] for g in s.findings for m in g.members))
        self.assertFalse(f.decide('careful',time.time())[0])
        self.assertTrue(f.decide('balanced',time.time())[0])
    def test_members_cleaned_together_and_undone(self):
        p=self.plan();item=p['items'][0];validate_plan(p)
        self.assertEqual(len(item['members']),3);self.assertTrue(all(m['identity'] for m in item['members']))
        result=self.cleaner.apply(p);e=result['entries'][0]
        self.assertEqual((result['completed'],result['failed'],result['partial']),(1,0,0),e)
        self.assertEqual(e['status'],'done');self.assertEqual(len(e['members']),3)
        for path in (self.transcript,self.subagents,self.tool_results):self.assertFalse(path.exists())
        self.assertEqual((self.memory/'MEMORY.md').read_text(),'keep me');self.assertTrue((self.proj/'sess').is_dir())
        self.assertEqual(len(self.cleaner.entries()),1,'one journal entry per session')
        self.cleaner.undo(e['id'])
        self.assertTrue(self.transcript.exists());self.assertEqual((self.tool_results/'out.txt').read_text(),'tool output')
        self.assertTrue((self.subagents/'agent.jsonl').exists())
        self.assertEqual(self.cleaner.entries()[0]['status'],'restored')
    def test_permanent_removes_every_member(self):
        result=self.cleaner.apply(self.plan(method='permanent'),permanent=True)
        self.assertEqual(result['completed'],1,result)
        for path in (self.transcript,self.subagents,self.tool_results):self.assertFalse(path.exists())
        self.assertTrue(self.memory.exists())
    def test_recent_member_retains_whole_session(self):
        self.age(self.subagents,3600)  # newest member is 1 h old
        f=self.session(self.scan())
        for mode in ('careful','balanced','aggressive'):self.assertFalse(f.decide(mode,time.time())[0],mode)
        (self.tool_results/'out.txt').write_text('active now')
        f=self.session(self.scan())
        self.assertIn('Changed or created within the last 5 minutes',f.holds)
    def test_activity_on_a_sidecar_counts(self):
        from soji_cli.activity import ActivityIndex
        hit=type('Activity',(),{'at':time.time()-1800,'source':'fixture'})()
        with patch.object(ActivityIndex,'last',lambda index,path,**kw:hit if path==str(self.tool_results) else None):
            f=self.session(self.scan())
        self.assertEqual(f.last_activity,hit.at)
        self.assertFalse(f.decide('aggressive',time.time())[0])
    def test_member_changed_after_planning_refused(self):
        p=self.plan()
        (self.tool_results/'out.txt').write_text('changed after planning, longer');self.age(self.tool_results,OLD)
        result=self.cleaner.apply(p);e=result['entries'][0]
        self.assertEqual(result['failed'],1);self.assertEqual(e['status'],'failed')
        self.assertRegex(e['error'],'changed')
        for path in (self.transcript,self.subagents,self.tool_results):self.assertTrue(path.exists())
    def test_member_added_after_planning_refused(self):
        import shutil
        shutil.rmtree(self.tool_results);p=self.plan();self.assertEqual(len(p['items'][0]['members']),2)
        self.write('sess/tool-results/new.txt','new');self.age(self.proj/'sess',OLD);self.age(self.proj,OLD)
        result=self.cleaner.apply(p);e=result['entries'][0]
        self.assertEqual(e['status'],'failed');self.assertTrue(self.transcript.exists())
    def test_standalone_subagent_becoming_compound_is_refused(self):
        self.transcript.unlink()
        p=self.plan();self.assertEqual(p['items'][0]['path'],str(self.subagents/'agent.jsonl'))
        self.transcript.write_text('{}\n')
        result=self.cleaner.apply(p)
        self.assertEqual(result['failed'],1)
        self.assertIn('membership changed',result['entries'][0]['error'])
        self.assertTrue((self.subagents/'agent.jsonl').exists())
    def test_scoped_verification_preserves_catalog_policy(self):
        p=self.plan();original=Scanner._build_findings;captured=[]
        def build(scan,inventories=None):
            original(scan)
            captured.append([(f.path,f.levels,f.holds,f.members,f.action) for f in scan.findings if f.path==str(self.transcript)])
        def whole(scan,path,root,hint):scan.visit(root)
        with patch.object(Scanner,'_build_findings',build):
            self.cleaner.fresh(p['items'][0],p)
            with patch('soji_cli.catalogs.measure_catalog_target',whole):self.cleaner.fresh(p['items'][0],p)
        self.assertEqual(captured[0],captured[1])
    def test_tampered_members_rejected(self):
        p=self.plan();p['items'][0]['members'].append(dict(p['items'][0]['members'][1],path=str(self.memory)))
        p.pop('digest');p['digest']=digest(p)
        with self.assertRaisesRegex(ValueError,'members'):validate_plan(p)
        self.assertTrue(self.memory.exists())
    def test_partial_failure_reported_as_partial(self):
        p=self.plan();real=Cleaner.move
        def failing(cleaner,rec,*a):
            if rec['path']==str(self.transcript):rec.update(status='failed',error='injected failure');return False
            return real(cleaner,rec,*a)
        with patch.object(Cleaner,'move',failing):result=self.cleaner.apply(p)
        e=result['entries'][0]
        self.assertEqual((result['completed'],result['partial'],result['failed']),(0,1,1))
        self.assertEqual(e['status'],'partial');self.assertTrue(e['partial']);self.assertIn('2 of 3',e['error'])
        self.assertIn('injected failure',e['error'])
        self.assertTrue(self.transcript.exists());self.assertFalse(self.subagents.exists())
        self.assertEqual(self.cleaner.entries()[0]['status'],'partial')
        self.cleaner.undo(e['id']);self.assertTrue(self.subagents.exists());self.assertTrue(self.tool_results.exists())
    def test_first_member_failure_stops_and_moves_nothing(self):
        p=self.plan()
        def failing(cleaner,rec,*a):rec.update(status='failed',error='injected failure');return False
        with patch.object(Cleaner,'move',failing):result=self.cleaner.apply(p)
        e=result['entries'][0];self.assertEqual(e['status'],'failed')
        self.assertEqual([m['status'] for m in e['members']],['skipped','failed','skipped'])
        for path in (self.transcript,self.subagents,self.tool_results):self.assertTrue(path.exists())

    def test_claude_profile_nested_memory_inside_sidecar_is_held(self):
        prof=self.home/'.claude-work/projects/-code-x'
        t=prof/'work.jsonl';t.parent.mkdir(parents=True,exist_ok=True)
        t.write_text(json.dumps({'cwd':str(self.home/'code/x')})+'\n')
        mem=prof/'work/tool-results/MeMoRiEs/notes.md';mem.parent.mkdir(parents=True,exist_ok=True);mem.write_text('keep')
        self.age(self.home/'.claude-work',OLD)
        s=self.scan()
        f=next(g for g in s.findings if g.path==str(t))
        self.assertTrue(any('memory' in h.lower() for h in f.holds),f.holds)
        for mode in ('careful','balanced','aggressive'):self.assertFalse(f.decide(mode,time.time())[0],mode)

    def test_sidecar_with_nested_subdirectory_is_conservatively_held(self):
        one=self.tool_results/'one';one.mkdir(parents=True,exist_ok=True)
        (one/'a.txt').write_text('nested')
        self.age(self.home,OLD)
        s=self.scan();f=self.session(s)
        self.assertTrue(any('nested directory' in h for h in f.holds),f.holds)
        for mode in ('careful','balanced','aggressive'):self.assertFalse(f.decide(mode,time.time())[0],mode)

    def test_compound_session_classification_does_not_rescan_unrelated_nodes(self):
        from soji_cli.catalogs import compound_session
        from soji_cli.engine import Finding,Node
        now=time.time()-OLD
        nodes={f'/unrelated/dir/{i}/file.txt':Node(path=f'/unrelated/dir/{i}/file.txt',size=1,apparent=1,files=1,newest=now,directory=False) for i in range(40000)}
        transcript=Node(path=str(self.transcript),size=10,apparent=10,files=1,newest=now,directory=False)
        nodes[transcript.path]=transcript
        scanner=type('S',(),{'nodes':nodes})()
        started=time.perf_counter()
        for _ in range(500):
            f=Finding(transcript.path,10,10,1,now,'Agent and editor history','sess.jsonl',identity={'inode':1})
            compound_session(scanner,f,[transcript])
        elapsed=time.perf_counter()-started
        self.assertLess(elapsed,1.0,f'compound_session rescanned unrelated nodes: {elapsed:.2f}s')

    def test_nested_memory_appearing_after_fresh_is_refused_in_trash_and_permanent(self):
        import shutil
        for method in ('trash','permanent'):
            with self.subTest(method=method):
                mem=self.tool_results/'MeMoRiEs'/'keep.md'
                if mem.parent.exists():shutil.rmtree(mem.parent)
                self.age(self.home,OLD)
                p=self.plan('balanced',method=method)
                cleaner=Cleaner(self.state.parent/('state-'+method),context=False,trash_directory=self.trash)
                real_fresh=cleaner.fresh
                def fresh_then_create_memory(item,plan):
                    ident=real_fresh(item,plan)
                    mem.parent.mkdir(parents=True,exist_ok=True)
                    mem.write_text('precious memory')
                    return ident
                with patch.object(cleaner,'fresh',side_effect=fresh_then_create_memory):
                    res=cleaner.apply(p,permanent=method=='permanent')
                self.assertEqual(res['completed'],0,res)
                self.assertTrue(mem.exists())
                self.assertEqual(mem.read_text(),'precious memory')
                self.assertTrue(self.transcript.exists())

    def test_nested_memory_created_during_or_after_guard_walk_rolls_back_from_trash(self):
        import shutil
        # Case 1: memory/notes appears inside flat sidecar during scandir walk.
        self.age(self.home,OLD)
        p1=self.plan('balanced',method='trash')
        c1=Cleaner(self.state.parent/'state-mid-scandir',context=False,trash_directory=self.trash)
        real_scandir=os.scandir;injected=False;mem=self.tool_results/'memory'/'notes'
        tst=os.stat(self.tool_results)
        def scandir_then_inject(fd):
            nonlocal injected
            ctx=real_scandir(fd)
            if not injected and isinstance(fd,int):
                st=os.fstat(fd)
                if (st.st_dev,st.st_ino)==(tst.st_dev,tst.st_ino):
                    mem.parent.mkdir(parents=True,exist_ok=True);mem.write_text('keep during walk')
                    injected=True
            return ctx
        with patch('soji_cli.cleanup.os.scandir',side_effect=scandir_then_inject):
            res1=c1.apply(p1)
        self.assertTrue(injected)
        self.assertEqual(res1['completed'],0,res1)
        self.assertTrue(mem.exists());self.assertEqual(mem.read_text(),'keep during walk')
        self.assertTrue(self.transcript.exists())
        shutil.rmtree(mem.parent)
        # Case 2: memory/notes appears AFTER pre-move guard returns, right before os.rename to Trash.
        self.age(self.home,OLD)
        p2=self.plan('balanced',method='trash')
        c2=Cleaner(self.state.parent/'state-post-guard',context=False,trash_directory=self.trash)
        real_guard=c2._pre_move_session_guard;injected2=False
        def guard_then_inject(rec,*args,**kwargs):
            nonlocal injected2
            real_guard(rec,*args,**kwargs)
            if not injected2 and rec['path']==str(self.tool_results):
                mem.parent.mkdir(parents=True,exist_ok=True);mem.write_text('keep post guard')
                injected2=True
        with patch.object(c2,'_pre_move_session_guard',side_effect=guard_then_inject):
            res2=c2.apply(p2)
        self.assertTrue(injected2)
        self.assertEqual(res2['completed'],0,res2)
        self.assertTrue(mem.exists());self.assertEqual(mem.read_text(),'keep post guard')
        self.assertTrue(self.transcript.exists())

    def test_system_trash_swapped_sidecar_rolls_back_and_reports_trash_path_on_conflict(self):
        import shutil
        real_open=os.open
        def deny_trash_open(path,*args,**kwargs):
            if str(path).endswith('/.Trash'):raise PermissionError('simulated TCC denial')
            return real_open(path,*args,**kwargs)
        # 1. Sidecar swapped after final pre-move check: native moves replacement -> rolled back to original path.
        self.age(self.home,OLD)
        p1=self.plan('balanced',method='trash')
        c1=Cleaner(self.state.parent/'state-sys-swap-ok',context=False)
        self.trash.mkdir(parents=True,exist_ok=True)
        def fake_native_swap_ok(operation,*args,**kwargs):
            if operation=='trash':
                src=Path(args[0]);dest=self.trash/src.name
                if src==self.tool_results:
                    # Simulate concurrent replacement swapped in right before FileManager.trashItem.
                    old_backup=self.home/'old-tool-results'
                    os.rename(src,old_backup)
                    src.mkdir();(src/'fresh.txt').write_text('NEW USER DATA')
                os.rename(src,dest)
                return {'trashedTo':str(dest)}
            return [] if operation=='apps' else {'error':'disabled'}
        with patch('soji_cli.cleanup.os.open',side_effect=deny_trash_open), \
             patch('soji_cli.platform.native',side_effect=fake_native_swap_ok):
            res1=c1.apply(p1)
        self.assertEqual(res1['completed'],0,res1)
        tool_rec=next(m for m in res1['entries'][0]['members'] if m['path']==str(self.tool_results))
        self.assertEqual(tool_rec.get('rollback'),'restored-other-identity',tool_rec)
        self.assertEqual((self.tool_results/'fresh.txt').read_text(),'NEW USER DATA')
        self.assertTrue(self.transcript.exists())
        shutil.rmtree(self.tool_results);os.rename(self.home/'old-tool-results',self.tool_results)
        # 2. Replacement moved to Trash AND original path recreated before rollback -> recover()/report() report trashedTo.
        self.age(self.home,OLD)
        p2=self.plan('balanced',method='trash')
        c2=Cleaner(self.state.parent/'state-sys-swap-conflict',context=False)
        for item in list(self.trash.iterdir()):
            if item.is_dir():shutil.rmtree(item)
            else:item.unlink()
        def fake_native_swap_conflict(operation,*args,**kwargs):
            if operation=='trash':
                src=Path(args[0]);dest=self.trash/(src.name+'-swap-conflict')
                if src==self.tool_results:
                    old_backup=self.home/'old-tool-results-2'
                    os.rename(src,old_backup)
                    src.mkdir();(src/'fresh.txt').write_text('NEW USER DATA 2')
                os.rename(src,dest)
                if src==self.tool_results:
                    src.mkdir();(src/'newer.txt').write_text('RECREATED')
                return {'trashedTo':str(dest)}
            return [] if operation=='apps' else {'error':'disabled'}
        with patch('soji_cli.cleanup.os.open',side_effect=deny_trash_open), \
             patch('soji_cli.platform.native',side_effect=fake_native_swap_conflict):
            res2=c2.apply(p2)
        self.assertEqual(res2['completed'],0,res2)
        rec_items=c2.recover()
        self.assertEqual(len(rec_items),1,rec_items)
        kept=rec_items[0]['rollbackKept'][0]
        self.assertIn('trashedTo',kept);self.assertNotIn('stagedPath',kept)
        self.assertEqual(kept['rollback'],'conflict')
        self.assertIn('Trash',rec_items[0]['status'])
        rep=c2.report()[0]
        self.assertIn(kept['trashedTo'],rep['recovery'])

    def test_system_trash_post_move_memory_rollback_succeeds_without_trash_open_and_reports_trash_path_on_conflict(self):
        import shutil
        real_open=os.open
        def deny_trash_open(path,*args,**kwargs):
            if str(path).endswith('/.Trash'):raise PermissionError('simulated TCC denial')
            return real_open(path,*args,**kwargs)
        # 1. With ~/.Trash open denied, rollback via AT_FDCWD (-2) + absolute source restores sidecar.
        self.age(self.home,OLD)
        p1=self.plan('balanced',method='trash')
        c1=Cleaner(self.state.parent/'state-sys-mem-ok',context=False)
        self.trash.mkdir(parents=True,exist_ok=True)
        def fake_native_ok(operation,*args,**kwargs):
            if operation=='trash':
                dest=self.trash/Path(args[0]).name
                os.rename(args[0],dest)
                if Path(args[0])==self.tool_results:
                    m=dest/'memory'/'keep.md';m.parent.mkdir(parents=True,exist_ok=True);m.write_text('keep sys')
                return {'trashedTo':str(dest)}
            return [] if operation=='apps' else {'error':'disabled'}
        with patch('soji_cli.cleanup.os.open',side_effect=deny_trash_open), \
             patch('soji_cli.platform.native',side_effect=fake_native_ok):
            res1=c1.apply(p1)
        self.assertEqual(res1['completed'],0,res1)
        mem=self.tool_results/'memory'/'keep.md'
        self.assertTrue(mem.exists());self.assertEqual(mem.read_text(),'keep sys')
        self.assertTrue(self.transcript.exists())
        shutil.rmtree(mem.parent)
        # 2. If original path was recreated before rollback, recover()/report() report actual trashedTo path.
        self.age(self.home,OLD)
        p2=self.plan('balanced',method='trash')
        c2=Cleaner(self.state.parent/'state-sys-mem-conflict',context=False)
        for item in list(self.trash.iterdir()):
            if item.is_dir():shutil.rmtree(item)
            else:item.unlink()
        def fake_native_conflict(operation,*args,**kwargs):
            if operation=='trash':
                dest=self.trash/(Path(args[0]).name+'-conflict')
                os.rename(args[0],dest)
                if Path(args[0])==self.tool_results:
                    m=dest/'memory'/'keep.md';m.parent.mkdir(parents=True,exist_ok=True);m.write_text('keep conflict')
                    self.tool_results.mkdir(parents=True,exist_ok=True)
                return {'trashedTo':str(dest)}
            return [] if operation=='apps' else {'error':'disabled'}
        with patch('soji_cli.cleanup.os.open',side_effect=deny_trash_open), \
             patch('soji_cli.platform.native',side_effect=fake_native_conflict):
            res2=c2.apply(p2)
        self.assertEqual(res2['completed'],0,res2)
        rec_items=c2.recover()
        self.assertEqual(len(rec_items),1,rec_items)
        kept=rec_items[0]['rollbackKept'][0]
        self.assertIn('trashedTo',kept);self.assertNotIn('stagedPath',kept)
        self.assertIn('Trash',rec_items[0]['status'])
        rep=c2.report()[0]
        self.assertIn(kept['trashedTo'],rep['recovery'])


if __name__=='__main__':unittest.main()
