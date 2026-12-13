"""Read-only query authentication must not wait for the shared writer mutex."""
import sys,threading,time,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import crawl_home_search as fixtures
from shiguang import core,library_facts,browse_index

class QueryIdentity(unittest.TestCase):
 def setUp(self):
  self.fixture=fixtures.HomeSearchTests()
  self.addCleanup(self.fixture.doCleanups)
  self.fixture.setUp()
  self.fixture.job('user:alice','query writer isolation')
  while not library_facts.state()['ready']:library_facts.build_batch(limit=100)
  while not browse_index.state()['ready']:browse_index.build_batch()
  self.assertEqual(self.fixture.alice.post('/api/library/query',json={'rule':{'version':1}}).status_code,200)
 def measure(self,method):
  ready=threading.Event()
  def hold():
   with core.db_lock:ready.set();time.sleep(1.2)
  worker=threading.Thread(target=hold);worker.start()
  self.assertTrue(ready.wait(2))
  try:
   started=time.monotonic()
   if method=='POST':response=self.fixture.alice.post('/api/library/query',json={'rule':{'version':1}})
   else:response=self.fixture.alice.get('/api/library/query')
   elapsed=time.monotonic()-started
   self.assertEqual(response.status_code,200,response.data)
   self.assertLess(elapsed,.5)
  finally:worker.join(timeout=3)
 def test_post_query(self):self.measure('POST')
 def test_get_query(self):self.measure('GET')

if __name__=='__main__':unittest.main()
