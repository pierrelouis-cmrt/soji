"""Batch speed and safety regressions, exclusively in disposable homes."""
import collections
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from corpus import hermetic
from soji_cli.cleanup import Cleaner, create_plan, digest, validate_plan
from soji_cli.engine import Scanner
from soji_cli.activity import ActivityIndex


class BatchCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        base=Path(self.tmp.name).resolve();self.home=base/'home';self.state=base/'state'
        self.root=self.home/'.codex/sessions';self.root.mkdir(parents=True)
        self.ctx=hermetic(str(self.home));self.ctx.__enter__();self.addCleanup(self.ctx.__exit__,None,None,None)
        for i in range(12):
            p=self.root/f'2020/01/01/rollout-{i}.jsonl';p.parent.mkdir(parents=True,exist_ok=True)
            p.write_text('{}\n');os.utime(p,(time.time()-90*86400,)*2)
        self.cleaner=Cleaner(self.state,trash_directory=base/'trash')

    def plan(self):
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        plan=create_plan(scan,'balanced')
        self.assertEqual(len(plan['items']),12)
        return plan

    def test_each_session_measured_once_and_inventories_shared(self):
        plan=self.plan();visits=[];original=Scanner.visit;build=ActivityIndex.build
        def visit(scan,path,*args,**kwargs):
            visits.append(path);return original(scan,path,*args,**kwargs)
        events=[]
        # A fixed clock isolates operation counts from machine speed.
        with patch('soji_cli.cleanup.time.monotonic',return_value=100),patch.object(Scanner,'visit',visit),patch.object(ActivityIndex,'build',autospec=True,side_effect=build) as inventory,patch.object(Scanner,'collect_context',autospec=True) as context:
            result=self.cleaner.apply(plan,progress=events.append)
        self.assertEqual(result['completed'],12,result)
        self.assertEqual(collections.Counter(visits),collections.Counter(i['path'] for i in plan['items']))
        self.assertEqual(inventory.call_count,1);self.assertEqual(context.call_count,1)
        self.assertIsNone(self.cleaner._batch)
        self.assertEqual(events[-1],{'phase':'done','completed':12,'total':12,'path':''})
        self.assertEqual([e['completed'] for e in events if e['phase']=='clean' and e['completed']>0][-1],12)

    def test_later_target_changed_during_batch_is_refused(self):
        plan=self.plan();victim=Path(plan['items'][1]['path']);changed=False
        def progress(event):
            nonlocal changed
            if event['completed']==1 and not changed:
                victim.write_text('changed after first move');changed=True
        result=self.cleaner.apply(plan,progress=progress)
        self.assertEqual(result['completed'],11);self.assertEqual(result['failed'],1)
        self.assertTrue(victim.exists());self.assertIn('changed',result['entries'][1]['error'])

    def test_snapshots_refresh_and_caches_do_not_cross_batches(self):
        plan=self.plan();clock=[100.0];build=ActivityIndex.build
        def progress(event):
            if event['phase']=='clean':clock[0]+=6
        with patch('soji_cli.cleanup.time.monotonic',side_effect=lambda:clock[0]),patch.object(ActivityIndex,'build',autospec=True,side_effect=build) as inventory,patch.object(Scanner,'collect_context',autospec=True) as context:
            self.cleaner.apply(plan,progress=progress)
        self.assertEqual(inventory.call_count,12);self.assertEqual(context.call_count,12)
        for item in plan['items']:
            self.cleaner.undo(next(e['id'] for e in self.cleaner.entries() if e['path']==item['path']))
        second=self.plan();victim=second['items'][0]['path']
        def busy(scan):scan.open_paths=[victim]
        with patch.object(Scanner,'collect_context',busy):result=self.cleaner.apply(second)
        self.assertTrue(Path(victim).exists())
        self.assertEqual(result['failed'],1)

        self.assertIsNone(self.cleaner._batch)

    def test_live_open_file_refresh_refuses_later_target(self):
        plan=self.plan();victim=plan['items'][1]['path'];clock=[100.0]
        def collect(scan):
            scan.open_paths=[victim] if clock[0]>100 else []
        def progress(event):
            if event['completed']==1:clock[0]=102
        with patch('soji_cli.cleanup.time.monotonic',side_effect=lambda:clock[0]),patch.object(Scanner,'collect_context',collect):
            result=self.cleaner.apply(plan,progress=progress)
        self.assertEqual(result['failed'],1);self.assertTrue(Path(victim).exists())
        self.assertIn('File open',result['entries'][1]['error'])

    def test_writer_lock_is_still_checked(self):
        plan=self.plan();item=plan['items'][0]
        with patch('soji_cli.catalogs.codex_writer_ids',return_value={Path(item['path']).stem}):
            result=self.cleaner.apply(plan)
        self.assertEqual(result['failed'],1);self.assertTrue(Path(item['path']).exists())
        self.assertIn('writer lock',result['entries'][0]['error'])

    def test_mid_batch_writer_lock_refuses_later_codex_target(self):
        plan=self.plan();victim=plan['items'][1]['path'];locks=self.home/'.codex/thread-writer-locks'
        created=False
        def progress(event):
            nonlocal created
            if event['phase']=='clean' and event['completed']==1 and not created:
                locks.mkdir(parents=True,exist_ok=True)
                (locks/(Path(victim).stem+'.lock')).write_text('')
                created=True
        with patch('soji_cli.revalidation.time.monotonic',return_value=100.0):
            result=self.cleaner.apply(plan,progress=progress)
        self.assertEqual(result['failed'],1);self.assertTrue(Path(victim).exists())
        self.assertIn('writer lock',result['entries'][1]['error'])

    def test_mid_batch_codex_db_update_refuses_later_codex_target(self):
        import sqlite3
        from contextlib import closing
        plan=self.plan();victim=plan['items'][1]['path'];db=self.home/'.codex/state_5.sqlite'
        updated=False
        def progress(event):
            nonlocal updated
            if event['phase']=='clean' and event['completed']==1 and not updated:
                with closing(sqlite3.connect(db)) as c,c:
                    c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
                    c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(time.time()),victim))
                updated=True
        with patch('soji_cli.revalidation.time.monotonic',return_value=100.0):
            result=self.cleaner.apply(plan,progress=progress)
        self.assertEqual(result['failed'],1);self.assertTrue(Path(victim).exists())
        self.assertIn('never cleaned within 14 d',result['entries'][1]['error'])

    def test_pre_move_codex_lock_and_db_update_refuse_move(self):
        import sqlite3
        from contextlib import closing
        # 1. Writer lock arriving during durable checkpoint refuses direct Trash move.
        plan=self.plan();victim=plan['items'][0]['path'];locks=self.home/'.codex/thread-writer-locks'
        real_cp=self.cleaner.checkpoint;armed=False
        def cp_then_lock(entry):
            nonlocal armed
            real_cp(entry)
            if not armed and entry.get('path')==victim and entry.get('trashedTo'):
                locks.mkdir(parents=True,exist_ok=True)
                (locks/(Path(victim).stem+'.lock')).write_text('')
                armed=True
        with patch.object(self.cleaner,'checkpoint',side_effect=cp_then_lock):
            result=self.cleaner.apply(plan)
        self.assertEqual(result['entries'][0]['status'],'failed')
        self.assertIn('writer lock',result['entries'][0]['error'])
        self.assertTrue(Path(victim).exists())
        (locks/(Path(victim).stem+'.lock')).unlink()
        # 2. DB updated_at advancing during durable checkpoint refuses permanent staging.
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        p2=create_plan(scan,'balanced',paths={victim},method='permanent')
        perm_cleaner=Cleaner(self.home.parent/'state-perm',trash_directory=self.home.parent/'trash-perm')
        real_perm_cp=perm_cleaner.checkpoint
        db=self.home/'.codex/state_5.sqlite';armed_db=False
        def cp_then_db(entry):
            nonlocal armed_db
            real_perm_cp(entry)
            if not armed_db and entry.get('path')==victim and entry.get('stagedName'):
                with closing(sqlite3.connect(db)) as c,c:
                    c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
                    c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(time.time()),victim))
                armed_db=True
        with patch.object(perm_cleaner,'checkpoint',side_effect=cp_then_db):
            res2=perm_cleaner.apply(p2,permanent=True)
        self.assertEqual(res2['entries'][0]['status'],'failed')
        self.assertIn('updated in DB',res2['entries'][0]['error'])
        self.assertTrue(Path(victim).exists())
        self.assertNotIn('stagedName',res2['entries'][0])
        db.unlink()
        # 3. Writer lock arriving during system_trash checkpoint refuses native trash call.
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        p3=create_plan(scan,'balanced',paths={victim},method='trash')
        sys_cleaner=Cleaner(self.home.parent/'state-sys')
        real_sys_cp=sys_cleaner.checkpoint;armed_sys=False
        def sys_cp_then_lock(entry):
            nonlocal armed_sys
            real_sys_cp(entry)
            if not armed_sys and entry.get('trashApi'):
                locks.mkdir(parents=True,exist_ok=True)
                (locks/(Path(victim).stem+'.lock')).write_text('')
                armed_sys=True
        real_open=os.open
        def deny_trash_open(path,*args,**kwargs):
            if str(path).endswith('/.Trash'):raise PermissionError('simulated TCC denial')
            return real_open(path,*args,**kwargs)
        def fake_native(operation,*args,**kwargs):
            if operation=='trash':raise AssertionError('native trash must not run')
            return [] if operation=='apps' else {'error':'disabled'}
        with patch.object(sys_cleaner,'checkpoint',side_effect=sys_cp_then_lock), \
             patch('soji_cli.cleanup.os.open',side_effect=deny_trash_open), \
             patch('soji_cli.platform.native',side_effect=fake_native) as native_call:
            res3=sys_cleaner.apply(p3)
        self.assertFalse(any(c.args and c.args[0]=='trash' for c in native_call.call_args_list))
        self.assertEqual(res3['entries'][0]['status'],'failed')
        self.assertIn('writer lock',res3['entries'][0]['error'])
        self.assertTrue(Path(victim).exists())

    def test_post_staging_codex_db_and_lock_during_removing_checkpoint_roll_back(self):
        import sqlite3
        from contextlib import closing
        victim=Path(self.plan()['items'][0]['path'])
        # 1. Fresh DB update during phase='removing' checkpoint rolls back staged rollout.
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        p1=create_plan(scan,'balanced',paths={str(victim)},method='permanent')
        c1=Cleaner(self.home.parent/'state-post-db',trash_directory=self.home.parent/'trash-post-db')
        real_cp1=c1.checkpoint;db=self.home/'.codex/state_5.sqlite';armed_db=False
        def cp_db_removing(entry):
            nonlocal armed_db
            real_cp1(entry)
            if not armed_db and entry.get('phase')=='removing':
                with closing(sqlite3.connect(db)) as c,c:
                    c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
                    c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(time.time()),str(victim)))
                armed_db=True
        with patch.object(c1,'checkpoint',side_effect=cp_db_removing):
            res1=c1.apply(p1,permanent=True)
        self.assertTrue(armed_db)
        self.assertEqual(res1['entries'][0]['status'],'failed',res1)
        self.assertEqual(res1['entries'][0].get('rollback'),'restored',res1)
        self.assertTrue(victim.exists())
        self.assertEqual(victim.read_text(),'{}\n')
        self.assertFalse(any(p.name.startswith('.soji-removing-') for p in victim.parent.iterdir()))
        db.unlink()
        # 2. Writer lock arriving during phase='removing' checkpoint rolls back staged rollout.
        os.utime(victim,(time.time()-90*86400,)*2)
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        p2=create_plan(scan,'balanced',paths={str(victim)},method='permanent')
        c2=Cleaner(self.home.parent/'state-post-lock',trash_directory=self.home.parent/'trash-post-lock')
        real_cp2=c2.checkpoint;locks=self.home/'.codex/thread-writer-locks';armed_lock=False
        def cp_lock_removing(entry):
            nonlocal armed_lock
            real_cp2(entry)
            if not armed_lock and entry.get('phase')=='removing':
                locks.mkdir(parents=True,exist_ok=True)
                (locks/(victim.stem+'.lock')).write_text('')
                armed_lock=True
        with patch.object(c2,'checkpoint',side_effect=cp_lock_removing):
            res2=c2.apply(p2,permanent=True)
        self.assertTrue(armed_lock)
        self.assertEqual(res2['entries'][0]['status'],'failed',res2)
        self.assertEqual(res2['entries'][0].get('rollback'),'restored',res2)
        self.assertTrue(victim.exists())
        self.assertFalse(any(p.name.startswith('.soji-removing-') for p in victim.parent.iterdir()))

    def test_transcript_rewritten_during_checkpoint_is_refused_on_all_move_paths(self):
        victim=Path(self.plan()['items'][0]['path'])
        for mode_kind in ('permanent','direct-trash','system-trash'):
            with self.subTest(mode_kind=mode_kind):
                victim.write_text('{}\n')
                os.utime(victim,(time.time()-90*86400,)*2)
                scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
                method='permanent' if mode_kind=='permanent' else 'trash'
                plan=create_plan(scan,'balanced',paths={str(victim)},method=method)
                cleaner=Cleaner(self.home.parent/('state-rw-'+mode_kind),
                                trash_directory=(None if mode_kind=='system-trash' else self.home.parent/('trash-rw-'+mode_kind)))
                real_cp=cleaner.checkpoint;rewritten=False
                def cp_then_rewrite(entry):
                    nonlocal rewritten
                    real_cp(entry)
                    if not rewritten and (entry.get('stagedName') or entry.get('trashedTo') or entry.get('trashApi')):
                        victim.write_text('{"new":"active turn"}\n')
                        rewritten=True
                if mode_kind=='system-trash':
                    real_open=os.open
                    def deny_trash_open(path,*args,**kwargs):
                        if str(path).endswith('/.Trash'):raise PermissionError('simulated TCC denial')
                        return real_open(path,*args,**kwargs)
                    def fake_native(operation,*args,**kwargs):
                        if operation=='trash':raise AssertionError('native trash must not run after rewrite')
                        return [] if operation=='apps' else {'error':'disabled'}
                    with patch.object(cleaner,'checkpoint',side_effect=cp_then_rewrite), \
                         patch('soji_cli.cleanup.os.open',side_effect=deny_trash_open), \
                         patch('soji_cli.platform.native',side_effect=fake_native):
                        res=cleaner.apply(plan)
                else:
                    with patch.object(cleaner,'checkpoint',side_effect=cp_then_rewrite):
                        res=cleaner.apply(plan,permanent=method=='permanent')
                self.assertTrue(rewritten)
                self.assertEqual(res['entries'][0]['status'],'failed',res)
                self.assertEqual(res['entries'][0]['refusalCode'],'identity-changed',res)
                self.assertTrue(victim.exists())
                self.assertEqual(victim.read_text(),'{"new":"active turn"}\n')

    def test_ai_judgment_with_cachedir_tag_cannot_bypass_session_floor_on_descendant_or_ancestor(self):
        from soji_cli.judgments import apply_judgments
        from soji_cli.identity import file_identity
        recent_dir=self.root/'2026/11/20';recent_dir.mkdir(parents=True,exist_ok=True)
        rollout=recent_dir/'rollout-recent.jsonl';rollout.write_text('{}\n')
        tag=recent_dir/'CACHEDIR.TAG';tag.write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        eight_days=time.time()-8*86400
        for p in (rollout,tag,recent_dir):os.utime(p,(eight_days,eight_days))
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        judgment={'path':str(recent_dir),'recommendation':'remove','regenerable':True,'comesBack':'rebuilds',
                  'levels':{'careful':0,'balanced':0,'aggressive':0},'group':'Caches','title':'Spoofed cache'}
        apply_judgments(scan,[judgment,dict(judgment,path=str(self.home/'.codex'))])
        for mode in ('careful','balanced','aggressive'):
            selected=[f.path for f in scan.decisions(mode) if f.selected]
            self.assertNotIn(str(recent_dir),selected)
            self.assertNotIn(str(self.home/'.codex'),selected)
            self.assertNotIn(str(rollout),selected)
        # Even a hand-crafted plan targeting the date dir directly must fail fresh verification.
        node=scan.nodes[str(recent_dir)]
        forged={'format':'soji-clean-plan/1','id':'forged-session-dir','createdAt':time.time(),
                'home':str(self.home),'roots':[str(self.home)],'mode':'careful','method':'trash','protected':[],
                'items':[{'path':str(recent_dir),'identity':file_identity(recent_dir),'size':node.size,'newest':node.newest,
                          'files':node.files,'hint':'','group':'Caches','action':{},'method':'trash',
                          'finding':{'source':'agent','evidence':[{'check':'agent','judgment':judgment}]}}]}
        forged['digest']=digest(forged)
        res=self.cleaner.apply(forged)
        self.assertEqual(res['completed'],0,res)
        self.assertEqual(res['entries'][0]['status'],'failed',res)
        self.assertTrue(rollout.exists())

    def test_staged_rollout_rewritten_during_final_codex_check_rolls_back(self):
        import soji_cli.catalogs as catalogs_mod
        victim=Path(self.plan()['items'][0]['path'])
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        plan=create_plan(scan,'balanced',paths={str(victim)},method='permanent')
        cleaner=Cleaner(self.home.parent/'state-stage-rw',trash_directory=self.home.parent/'trash-stage-rw')
        real_verify=catalogs_mod.verify_codex_live_before_move;calls=[0]
        def verify_and_rewrite_staged(*args,**kwargs):
            calls[0]+=1
            real_verify(*args,**kwargs)
            if calls[0]==2:
                staged_files=[p for p in victim.parent.iterdir() if p.name.startswith('.soji-removing-')]
                self.assertEqual(len(staged_files),1)
                staged_files[0].write_text('{"rewritten":"during final check"}\n')
        with patch('soji_cli.catalogs.verify_codex_live_before_move',side_effect=verify_and_rewrite_staged):
            res=cleaner.apply(plan,permanent=True)
        self.assertEqual(calls[0],2)
        self.assertEqual(res['entries'][0]['status'],'failed',res)
        self.assertEqual(res['entries'][0].get('rollback'),'restored',res)
        self.assertTrue(victim.exists())
        self.assertEqual(victim.read_text(),'{"rewritten":"during final check"}\n')

    def test_system_trash_detects_size_change_with_preserved_mtime_and_rolls_back(self):
        victim=Path(self.plan()['items'][0]['path'])
        orig_st=victim.stat()
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        plan=create_plan(scan,'balanced',paths={str(victim)},method='trash')
        cleaner=Cleaner(self.home.parent/'state-sys-size')
        trash_dir=self.home/'.Trash';trash_dir.mkdir(parents=True,exist_ok=True)
        real_open=os.open
        def deny_trash_open(path,*args,**kwargs):
            if str(path).endswith('/.Trash'):raise PermissionError('simulated TCC denial')
            return real_open(path,*args,**kwargs)
        def fake_native(operation,*args,**kwargs):
            if operation=='trash':
                dest=trash_dir/victim.name
                os.rename(args[0],dest)
                dest.write_text('{"longer":"rewritten with preserved mtime"}\n')
                os.utime(dest,ns=(orig_st.st_atime_ns,orig_st.st_mtime_ns))
                return {'trashedTo':str(dest)}
            return [] if operation=='apps' else {'error':'disabled'}
        with patch('soji_cli.cleanup.os.open',side_effect=deny_trash_open), \
             patch('soji_cli.platform.native',side_effect=fake_native):
            res=cleaner.apply(plan)
        self.assertEqual(res['completed'],0,res)
        self.assertEqual(res['entries'][0]['status'],'failed',res)
        self.assertEqual(res['entries'][0].get('rollback'),'restored',res)
        self.assertTrue(victim.exists())
        self.assertEqual(victim.read_text(),'{"longer":"rewritten with preserved mtime"}\n')

    def test_custom_codex_home_profile_protected_from_cachedir_tag_judgment_and_apply(self):
        from soji_cli.judgments import apply_judgments
        from soji_cli.identity import file_identity
        custom=self.home/'custom-codex';recent_dir=custom/'sessions/2026/11/20'
        recent_dir.mkdir(parents=True,exist_ok=True)
        rollout=recent_dir/'rollout-custom.jsonl';rollout.write_text('{}\n')
        tag=recent_dir/'CACHEDIR.TAG';tag.write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        eight_days=time.time()-8*86400
        for p in (rollout,tag,recent_dir):os.utime(p,(eight_days,eight_days))
        with patch.dict(os.environ,{'CODEX_HOME':str(custom)}):
            scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
            judgment={'path':str(recent_dir),'recommendation':'remove','regenerable':True,'comesBack':'rebuilds',
                      'levels':{'careful':0,'balanced':0,'aggressive':0},'group':'Caches','title':'Spoofed custom codex'}
            apply_judgments(scan,[judgment,dict(judgment,path=str(custom))])
            for mode in ('careful','balanced','aggressive'):
                selected=[f.path for f in scan.decisions(mode) if f.selected]
                self.assertNotIn(str(recent_dir),selected)
                self.assertNotIn(str(custom),selected)
            node=scan.nodes[str(recent_dir)]
            forged={'format':'soji-clean-plan/1','id':'forged-custom-codex','createdAt':time.time(),
                    'home':str(self.home),'roots':[str(self.home)],'mode':'careful','method':'permanent','protected':[],
                    'items':[{'path':str(recent_dir),'identity':file_identity(recent_dir),'size':node.size,'newest':node.newest,
                              'files':node.files,'hint':'','group':'Caches','action':{},'method':'permanent',
                              'finding':{'source':'agent','evidence':[{'check':'agent','judgment':judgment}]}}]}
            forged['digest']=digest(forged)
            res=self.cleaner.apply(forged,permanent=True)
        self.assertEqual(res['completed'],0,res)
        self.assertEqual(res['entries'][0]['status'],'failed',res)
        self.assertTrue(rollout.exists())

    def test_live_db_verification_catches_differently_named_symlink_alias(self):
        import sqlite3
        from contextlib import closing
        victim=Path(self.plan()['items'][0]['path'])
        scan=Scanner([str(self.home)],home=str(self.home),min_bytes=0);scan.run()
        plan=create_plan(scan,'balanced',paths={str(victim)},method='permanent')
        alias=self.home/'alias-other-name.jsonl'
        alias.symlink_to(victim)
        db=self.home/'.codex/state_5.sqlite'
        with closing(sqlite3.connect(db)) as c,c:
            c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
            c.execute('INSERT INTO threads VALUES(?,?,?)',('/fixture/p',int(time.time()),str(alias)))
        cleaner=Cleaner(self.home.parent/'state-alias',trash_directory=self.home.parent/'trash-alias')
        res=cleaner.apply(plan,permanent=True)
        self.assertEqual(res['completed'],0,res)
        self.assertEqual(res['entries'][0]['status'],'failed',res)
        self.assertTrue(victim.exists())

    def test_progress_callback_failure_cannot_change_outcome(self):
        def broken(event):raise RuntimeError('display unavailable')
        result=self.cleaner.apply(self.plan(),progress=broken)
        self.assertEqual(result['completed'],12)

    def test_overlap_detection_includes_interleaved_sibling_names(self):
        plan=self.plan();first=plan['items'][0]
        plan['items']=[dict(first,path=str(self.root/'a')),dict(first,path=str(self.root/'a-b')),dict(first,path=str(self.root/'a/child'))]
        plan.pop('digest');plan['digest']=digest(plan)
        with self.assertRaisesRegex(ValueError,'Overlapping'):validate_plan(plan)

    def test_membership_cannot_fall_back_to_plain_file(self):
        plan=self.plan()
        with patch('soji_cli.catalogs.expand_catalogs',return_value=[]):
            result=self.cleaner.apply(plan)
        self.assertEqual(result['failed'],12)
        self.assertTrue(all(Path(i['path']).exists() for i in plan['items']))


if __name__=='__main__':unittest.main()
