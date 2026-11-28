#!/usr/bin/env python3
"""Compare catalog-wide per-item verification with scoped batch cleanup.

Only creates/moves synthetic JSONL files in TemporaryDirectory. Native helpers,
process inspection and system app roots are disabled. Durable journal fsyncs stay
on. This isolates verification scaling, not real-machine subprocess latency.
Run: python3 -B scripts/benchmark_cleanup.py --sessions 400 --targets 40
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tests'))
from corpus import hermetic
from soji_cli.cleanup import Cleaner,create_plan
from soji_cli.engine import Scanner


def run(sessions,targets,batched,db_rows=0,method='trash'):
    with tempfile.TemporaryDirectory(prefix='soji-clean-bench-') as temporary:
        base=Path(temporary).resolve();home=base/'home';root=home/'.codex/sessions/2020/01/01'
        root.mkdir(parents=True)
        old=time.time()-90*86400
        for i in range(sessions):
            path=root/f'rollout-{i:05}.jsonl';path.write_text('{}\n')
            os.utime(path,(old,old))
        if db_rows>0:
            db=home/'.codex/state_5.sqlite'
            with closing(sqlite3.connect(db)) as c,c:
                c.execute('CREATE TABLE threads(cwd TEXT,updated_at INTEGER,rollout_path TEXT)')
                c.executemany('INSERT INTO threads VALUES(?,?,?)',
                              [('/fixture/p',int(old),str(root/f'rollout-{i:05}.jsonl')) for i in range(db_rows)])
        with hermetic(str(home)):
            scan=Scanner([str(home)],home=str(home),min_bytes=0);scan.run()
            paths={f.path for f in scan.decisions('balanced') if f.selected}
            paths=set(sorted(paths)[:targets]);plan=create_plan(scan,'balanced',paths=paths,method=method)
            if len(plan['items'])!=targets:raise RuntimeError('Fixture eligibility differs from requested target count')
            cleaner=Cleaner(base/'state',trash_directory=base/'trash')
            visited=[0];original=Scanner.visit
            def visit(scanner,path,*args,**kwargs):
                visited[0]+=1;return original(scanner,path,*args,**kwargs)
            def whole_catalog(scanner,path,root,hint):scanner.visit(root)
            with patch.object(Scanner,'visit',visit):
                started=time.perf_counter()
                if batched:result=cleaner.apply(plan,permanent=method=='permanent')
                else:
                    with patch('soji_cli.catalogs.measure_catalog_target',whole_catalog):result=cleaner._apply(plan,permanent=method=='permanent')
                elapsed=time.perf_counter()-started
            if result['completed']!=targets:raise RuntimeError(result)
            return {'seconds':round(elapsed,3),'visitedEntries':visited[0],'completed':result['completed'],'dbRows':db_rows}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sessions',type=int,default=400)
    parser.add_argument('--targets',type=int,default=40)
    parser.add_argument('--db-rows',type=int,default=2000)
    args=parser.parse_args()
    if not 0<args.targets<=args.sessions:parser.error('Require 0 < targets <= sessions')
    out={'sessions':args.sessions,'targets':args.targets,
         'unbatchedCatalog':run(args.sessions,args.targets,False),
         'scopedBatch':run(args.sessions,args.targets,True)}
    if args.db_rows>0:
        out['dbBackedBatch']=run(args.sessions,args.targets,True,db_rows=args.db_rows,method='permanent')
    print(json.dumps(out,indent=2))
