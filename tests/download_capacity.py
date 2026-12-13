"""Independent SQLite writers must share the configured task capacity."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
SCRIPT='''
import sqlite3,sys
from shiguang import core,pipeline
core.DB=sqlite3.connect(sys.argv[1],timeout=10)
print(int(pipeline._claim_job(int(sys.argv[2]))))
core.DB.close()
'''
class CapacityTests(unittest.TestCase):
    def test_eight_processes_cannot_claim_more_than_two_slots(self):
        with tempfile.TemporaryDirectory(prefix='shiguang-capacity-') as directory:
            path=Path(directory)/'jobs.db'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE jobs(id INTEGER PRIMARY KEY,status TEXT,cancel INTEGER,stage TEXT,updated REAL)')
                db.executemany("INSERT INTO jobs VALUES(?,'queued',0,'',0)",[(i,) for i in range(1,9)])
            env={**os.environ,'DOWNLOAD_WORKERS':'2'}
            children=[subprocess.Popen([sys.executable,'-c',SCRIPT,str(path),str(i)],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for i in range(1,9)]
            results=[child.communicate(timeout=20) for child in children]
            for child,(out,err) in zip(children,results):self.assertEqual(child.returncode,0,err)
            self.assertEqual(sum(int(out.strip()) for out,_ in results),2)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE status='downloading'").fetchone()[0],2)
                db.execute("UPDATE jobs SET status='done' WHERE id=(SELECT MIN(id) FROM jobs WHERE status='downloading')")
                queued=db.execute("SELECT MIN(id) FROM jobs WHERE status='queued'").fetchone()[0]
            result=subprocess.run([sys.executable,'-c',SCRIPT,str(path),str(queued)],cwd=ROOT,env=env,capture_output=True,text=True,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout.strip(),'1')

if __name__=='__main__':unittest.main()
