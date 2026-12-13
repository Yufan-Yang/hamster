import hashlib
import subprocess
import sys
import json
import os
import unittest
import uuid
from unittest.mock import patch
import file_browser_api as fixtures
from shiguang import core,file_operations as ops


class Operations(unittest.TestCase):
    client=fixtures.FileBrowser.client
    collection=fixtures.FileBrowser.collection
    job=fixtures.FileBrowser.job

    def setUp(self):
        fixtures.FileBrowser.setUp(self)
        flag=patch.dict(os.environ,GRABBER_FILE_OPERATIONS='mkdir,rename,move')
        flag.start()
        self.addCleanup(flag.stop)
        self.endpoint=self.url+'/operations'
        self.node=self.items[0]

    def body(self,kind='rename',name='新文件.txt',**kwargs):
        return {'request_id':uuid.uuid4().hex,'kind':kind,'name':name,'parent':self.rid,
                'id':self.node['id'],'version':self.node['version'],**kwargs}

    def test_idempotency_and_collision(self):
        body=self.body(name='unknown.html')
        self.assertEqual(self.alice.post(self.endpoint,json=body).status_code,409)
        self.assertEqual(self.alice.post(self.endpoint,json=self.body(name='unknown.html',conflict='skip')).json['state'],'skipped')
        body=self.body(name='unknown.html',conflict='keep')
        r=self.alice.post(self.endpoint,json=body)
        self.assertEqual(r.status_code,200,r.data)
        self.assertEqual(self.alice.post(self.endpoint,json=body).json,r.json)
        self.assertEqual((self.folder/'unknown (2).html').read_text(),'abcdef')
        self.assertEqual((self.folder/'unknown.html').read_text(),'<script>bad()</script>')
        self.assertEqual(self.alice.post(self.endpoint,json=dict(body,name='different')).status_code,409)

    def test_mkdir_and_hundred_moves(self):
        body=self.body('mkdir','新目录')
        dest=self.alice.post(self.endpoint,json=body).json
        self.assertEqual(dest,self.alice.post(self.endpoint,json=body).json)
        version=self.node['version']
        digest=hashlib.sha256(b'abcdef').digest()
        for n in range(100):
            parent=self.rid if n%2 else dest['id']
            request=self.body('move',parent=parent,version=version)
            r=self.alice.post(self.endpoint,json=request)
            self.assertEqual(r.status_code,200,r.data)
            self.assertEqual(r.json['id'],self.node['id'])
            version=r.json['version']
            location=self.folder if n%2 else self.folder/'新目录'
            self.assertEqual(hashlib.sha256((location/'text.txt').read_bytes()).digest(),digest)
            self.assertEqual(r.json,self.alice.post(self.endpoint,json=request).json)

    def test_recover_publication(self):
        body=self.body()
        def crash(phase):
            if phase=='published':raise InterruptedError()
        with patch.object(ops,'no_replace',wraps=ops.no_replace) as rename:
            original=ops.finish
            with patch.object(ops,'finish',side_effect=lambda owner,key,hook:original(owner,key,crash)):
                self.assertEqual(self.alice.post(self.endpoint,json=body).status_code,409)
            self.assertEqual((self.folder/'新文件.txt').read_text(),'abcdef')
            self.assertEqual(ops.recover(),[])
            self.assertEqual(rename.call_count,1)
        self.assertEqual(self.alice.post(self.endpoint,json=body).json['id'],self.node['id'])
        self.assertEqual(self.alice.get(self.url).json['items'][-1]['name'],'新文件.txt')

    def test_process_exit_recovery(self):
        child="""
import os,sys,json
from shiguang import core,file_operations
from flask import g
core.DB=core.db()
with core.app.test_request_context('/'):
    g.user='alice'
    g.owner='user:alice'
    g.device='a'*32
    g.admin=False
    def crash(phase):
        if phase==sys.argv[3]:os._exit(73)
    file_operations.execute(sys.argv[1],json.loads(sys.argv[2]),crash)
"""
        version=self.node['version']
        for phase in ('prepared','published','committed'):
            name=phase+'.txt'
            body=self.body(name=name,version=version)
            result=subprocess.run([sys.executable,'-c',child,self.rid,json.dumps(body),phase],
                 env=dict(os.environ,STATE_DIR=str(self.path),MEDIA_ROOT=str(self.path),DB_PATH=str(core.DB_PATH),COMPUTE_TOKEN='qa-only'),
                 timeout=15,capture_output=True)
            self.assertEqual(result.returncode,73,result.stderr)
            self.assertEqual(ops.recover(),[])
            self.assertEqual(ops.recover(),[])
            self.assertEqual((self.folder/name).read_bytes(),b'abcdef')
            self.assertEqual(len(list(self.folder.glob('*.txt'))),1)
            replay=self.alice.post(self.endpoint,json=body).json
            self.assertEqual(replay['id'],self.node['id'])
            version=replay['version']

    def test_invalid_access(self):
        for name in ['../oops','backup','.secret','db.sqlite','']:
            self.assertEqual(self.alice.post(self.endpoint,json=self.body(name=name)).status_code,409)
        self.assertEqual(self.bob.post(self.endpoint,json=self.body()).status_code,404)
        self.assertEqual(self.alice.post(self.endpoint,json=self.body(version='stale')).status_code,409)
        with patch.dict(os.environ,GRABBER_FILE_OPERATIONS=''):
            self.assertEqual(self.alice.post(self.endpoint,json=self.body()).status_code,404)
        self.assertEqual((self.folder/'text.txt').read_text(),'abcdef')

if __name__=='__main__':unittest.main(verbosity=2)
