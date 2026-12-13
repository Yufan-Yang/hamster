"""Both previously published schema-40 layouts retain their data after the bridge."""
import sqlite3,sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shiguang import migrations
class Bridge(unittest.TestCase):
 def test_both_schema_40_lineages(self):
  step=dict(migrations.STEPS)[41]
  for lineage in ('speech','subscriptions'):
   with self.subTest(lineage=lineage):
    db=sqlite3.connect(':memory:')
    db.execute('CREATE TABLE jobs(id INTEGER PRIMARY KEY)')
    db.execute('CREATE TABLE subs(id INTEGER PRIMARY KEY)')
    db.execute('INSERT INTO jobs VALUES(1)')
    db.execute('INSERT INTO subs VALUES(1)')
    if lineage=='speech':
     db.execute("ALTER TABLE jobs ADD speech TEXT DEFAULT '{}'")
     db.execute('UPDATE jobs SET speech=?',('{"preserved":true}',))
    else:
     db.execute('ALTER TABLE subs ADD paused INTEGER NOT NULL DEFAULT 0')
     db.execute('ALTER TABLE subs ADD schedule_version INTEGER NOT NULL DEFAULT 0')
     db.execute('UPDATE subs SET paused=1,schedule_version=7')
    step(db);step(db)
    speech=db.execute('SELECT speech FROM jobs').fetchone()[0]
    paused,version=db.execute('SELECT paused,schedule_version FROM subs').fetchone()
    self.assertEqual(speech,'{"preserved":true}' if lineage=='speech' else '{}')
    self.assertEqual((paused,version),(0,0) if lineage=='speech' else (1,7))
    db.close()
if __name__=='__main__':unittest.main()
