"""Exercise the actual index workload function without starting its CLI/server."""
import ast
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest

class WorkloadLifecycleTests(unittest.TestCase):
    def test_replacing_global_event_cannot_revive_stopped_index_worker(self):
        source=Path(__file__).with_name('load_environment.py')
        tree=ast.parse(source.read_text());function=next(node for node in ast.walk(tree) if isinstance(node,ast.FunctionDef) and node.name=='index_loop')
        with tempfile.TemporaryDirectory(prefix='index-stop-test-') as temp:
            path=Path(temp)/'index.db'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE seg(id INTEGER PRIMARY KEY,text TEXT)')
                db.executemany("INSERT INTO seg VALUES(?,'original')",[(i,) for i in range(1,1001)])
            entered,release,stop=threading.Event(),threading.Event(),threading.Event()
            def pressure_check(lane):
                self.assertEqual(lane, 'search')
                entered.set();release.wait(2);return False
            stats={'rows':0,'batches':0,'errors':0,'deferred':0,'cancelled_batches':0}
            scope={'sqlite3':sqlite3,'core':SimpleNamespace(DB_PATH=path),'args':SimpleNamespace(segments=1000),
                   'resource_budget':SimpleNamespace(defer_nonurgent=pressure_check),'index_stats':stats,'index_stop':stop}
            exec(compile(ast.Module(body=[function],type_ignores=[]),str(source),'exec'),scope)
            worker=threading.Thread(target=scope['index_loop'],args=(stop,),daemon=True);worker.start()
            try:
                self.assertTrue(entered.wait(2));stop.set()
                scope['index_stop']=threading.Event()  # next scenario has a fresh global event
                release.set();worker.join(2)
                self.assertFalse(worker.is_alive(),'old worker must keep its own stopped event')
                self.assertEqual(stats['errors'],0)
                self.assertGreaterEqual(stats['cancelled_batches'],1)
                with sqlite3.connect(path) as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM seg WHERE text!='original'").fetchone()[0],0)
            finally:
                stop.set();scope['index_stop'].set();release.set();worker.join(3)

if __name__=='__main__':unittest.main()
