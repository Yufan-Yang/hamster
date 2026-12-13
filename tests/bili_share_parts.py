"""Bilibili share links must expand multipart uploads without duplicating a completed P1."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import crawl_home_search as fixtures
from shiguang import core,pipeline

VID='BV1aaaaaaaaa'
SHORT='https://bili2233.cn/test-share?share_source=more&bbid=example&ts=123'
VIEW={'pages':[{'page':n,'part':f'Part {n}'} for n in range(1,16)]}

class BiliShareParts(unittest.TestCase):
    setUp=fixtures.HomeSearchTests.setUp
    client=fixtures.HomeSearchTests.client
    collection=fixtures.HomeSearchTests.collection

    def test_known_share_domains_keep_resolved_part(self):
        for host in ('b23.tv','bili2233.cn'):
            with self.subTest(host=host),patch.object(core.requests,'head',return_value=SimpleNamespace(url=pipeline.part_link(VID,2)+'&share_source=more')) as head:
                self.assertEqual(core.link_key('https://'+host+'/share'),f'bilibili:{VID}:p2')
                self.assertTrue(head.call_args.kwargs['allow_redirects'])

    def test_fifteen_parts_and_repeated_add_are_idempotent(self):
        with patch.object(core.requests,'head',return_value=SimpleNamespace(url=pipeline.part_link(VID,1))),patch.object(pipeline,'bili_view',return_value=VIEW),patch.object(pipeline,'PARTS_MAX',50):
            links,total=pipeline.bili_parts(SHORT)
            self.assertEqual((len(links),total),(15,15))
            self.assertEqual(links,[pipeline.part_link(VID,n) for n in range(1,16)])
            ids=[pipeline.add_job_ex(url,owner='user:alice')[0] for url in links]
            again=[pipeline.add_job_ex(url,owner='user:alice') for url in links]
            self.assertEqual([row[0] for row in again],ids)
            self.assertTrue(all(how=='duplicate' for _,how in again))
            self.assertEqual(core.q('SELECT COUNT(*) FROM jobs',one=True)[0],15)

    def test_existing_first_part_keeps_its_file_and_progress(self):
        jid=pipeline.add_job(pipeline.part_link(VID,1),owner='user:alice')
        core.q("UPDATE jobs SET status='done',files='[\"/synthetic/first.mp4\"]' WHERE id=?",(jid,))
        core.q("INSERT INTO watch(owner,job_id,pos,dur,done,updated) VALUES('user:alice',?,123,456,0,1)",(jid,))
        job=dict(core.q('SELECT * FROM jobs WHERE id=?',(jid,),one=True))
        result=pipeline.queue_parts(job,VIEW['pages'])
        self.assertEqual(result[0],(jid,'duplicate'))
        self.assertEqual(sum(how=='new' for _,how in result),14)
        row=core.q('SELECT status,files FROM jobs WHERE id=?',(jid,),one=True)
        self.assertEqual(tuple(row),('done','["/synthetic/first.mp4"]'))
        self.assertEqual(core.q('SELECT pos FROM watch WHERE job_id=?',(jid,),one=True)[0],123)

    def test_limit_still_requires_an_offer(self):
        with patch.object(core.requests,'head',return_value=SimpleNamespace(url=pipeline.part_link(VID,1))),patch.object(pipeline,'bili_view',return_value=VIEW),patch.object(pipeline,'PARTS_MAX',5):
            self.assertEqual(pipeline.bili_parts(SHORT),([SHORT],15))

    def test_similarly_named_untrusted_hosts_are_not_shorteners(self):
        with patch.object(core.requests,'head') as head:
            for host in ('bili2233.cn.example.test','not-bili2233.cn'):
                self.assertFalse(core.link_key('https://'+host+'/share').startswith('bilibili:'))
            head.assert_not_called()

if __name__=='__main__':unittest.main()
