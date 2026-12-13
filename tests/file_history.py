import os
import unittest
import uuid
from unittest.mock import patch

import file_groups_check as fixture


class History(unittest.TestCase):
    client=fixture.Group.client
    job=fixture.Group.job
    collection=fixture.Group.collection
    move=fixture.Group.move
    check=fixture.Group.check

    def setUp(self):
        fixture.Group.setUp(self)
        flags=patch.dict(os.environ,GRABBER_FILE_OPERATIONS='mkdir,rename,move,undo')
        flags.start()
        self.addCleanup(flags.stop)
        self.req=self.move('rename','new.mp4')
        self.assertEqual(self.alice.post(self.endpoint,json=self.req).status_code,200)
        self.undo=dict(kind='undo',request_id=uuid.uuid4().hex,original=self.req['request_id'])

    def test_history_and_replay(self):
        self.assertEqual(self.bob.get(self.endpoint).status_code,404)
        self.assertEqual(self.bob.post(self.endpoint,json=self.undo).status_code,404)
        self.assertFalse(self.alice.get(self.endpoint+'?state=skipped').json['items'])
        item,=self.alice.get(self.endpoint+'?state=done').json['items']
        self.assertEqual(item['undo'],self.req['request_id'])
        for _ in range(2):
            result=self.alice.post(self.endpoint,json=self.undo)
            self.assertEqual(result.status_code,200,result.data)
            self.check(self.video)
        self.assertEqual([r['kind'] for r in self.alice.get(self.endpoint).json['items']],['undo','rename'])
        self.assertEqual(self.alice.post(self.endpoint,json=dict(self.undo,request_id=uuid.uuid4().hex)).status_code,409)

    def test_history_pages(self):
        for i in range(51):
            body=dict(kind='mkdir',name='destination',conflict='skip',request_id=uuid.uuid4().hex)
            self.assertEqual(self.alice.post(self.endpoint,json=body).json['state'],'skipped')
        page=self.alice.get(self.endpoint+'?state=skipped').json
        self.assertEqual(len(page['items']),50)
        last=self.alice.get(self.endpoint+'?state=skipped&before='+str(page['next'])).json
        self.assertEqual(len(last['items']),1)
        self.assertIsNone(last['next'])
        times=[row['created'] for row in page['items']+last['items']]
        self.assertEqual(times,sorted(times,reverse=True))
        self.assertEqual(self.alice.get(self.endpoint+'?before=-1').status_code,409)

    def test_collision(self):
        self.video.write_bytes(b'occupied')
        self.assertEqual(self.alice.post(self.endpoint,json=self.undo).status_code,409)
        self.assertEqual(self.video.read_bytes(),b'occupied')
        self.check(self.folder/'new.mp4')

    def test_modified_sidecar(self):
        (self.folder/'new.en.srt').write_text('edited')
        self.assertEqual(self.alice.post(self.endpoint,json=self.undo).status_code,409)
        self.assertEqual((self.folder/'new.en.srt').read_text(),'edited')
        self.assertFalse(self.video.exists())

    def test_modified_video(self):
        (self.folder/'new.mp4').write_bytes(b'changed')
        self.assertEqual(self.alice.post(self.endpoint,json=self.undo).status_code,409)
        self.assertEqual((self.folder/'new.mp4').read_bytes(),b'changed')
        self.assertFalse(self.video.exists())


if __name__=='__main__':
    unittest.main()
