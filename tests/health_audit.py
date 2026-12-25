"""Bounded diagnostics and browser error privacy; all network/model calls mocked."""
import importlib.util
import io
import sys
import tempfile
import json
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import patch, mock_open

spec=importlib.util.spec_from_file_location('health_fixtures',Path(__file__).with_name('steward.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core, health_audit as health  # noqa: E402


class HealthTests(unittest.TestCase):
    setUp=fixtures.StewardTests.setUp
    client=fixtures.StewardTests.client
    collection=fixtures.StewardTests.collection

    def test_browser_report_contains_only_position_and_error_type(self):
        with patch.object(health.heal,'report') as report:
            body={'file':'/static/steward.js','line':72,'name':'TypeError'}
            self.assertTrue(self.alice.post('/api/health/client',json=body).json['accepted'])
            self.assertFalse(self.alice.post('/api/health/client',json=body).json['accepted'])
            report.assert_called_once()
            self.assertEqual(report.call_args.kwargs['context'],body)
            for n in range(73,77):self.alice.post('/api/health/client',json={**body,'line':n})
            self.assertEqual(report.call_count,3)

    def test_arbitrary_message_external_scripts_and_unknown_code_are_rejected(self):
        body={'file':'/static/steward.js','line':72,'name':'TypeError'}
        with patch.object(health.heal,'report') as report:
            for bad in [{**body,'message':'private title'},{**body,'file':'https://example.com/a.js'},
                        {**body,'file':'/static/../secret.js'},{**body,'file':'/static/unknown.js'},
                        {**body,'line':True},{**body,'name':'secret'}]:
                self.assertEqual(self.alice.post('/api/health/client',json=bad).status_code,400)
            report.assert_not_called()

    def test_anonymous_reports_cannot_consume_healer_budget(self):
        client=core.app.test_client()
        self.assertEqual(client.post('/api/health/client',json={'file':'/','line':72,'name':'Error'}).status_code,401)

    def test_scheduled_backend_failures_need_recurrence(self):
        with patch.object(health.shutil,'which',return_value=None),patch.object(health.urllib.request,'urlopen',side_effect=OSError('private URL')),patch.object(health.heal,'report') as report:
            first=health.audit();self.assertEqual(first['confirmed'],0);report.assert_not_called()
            second=health.audit();self.assertEqual(second['confirmed'],2)
            self.assertEqual(report.call_count,2)
            self.assertNotIn('private URL',str(report.call_args_list))

    def test_successful_probes_clear_previous_failures(self):
        def response(url,**kwargs):
            return io.BytesIO(b'<html></html>' if url.endswith('/') else json.dumps({'workers':[]}).encode())
        core.kv_set('health-audit:last',{'failures':[['backend','stale failure']]})
        with patch.object(health.shutil,'which',return_value=None),patch.object(health.urllib.request,'urlopen',side_effect=response),patch.object(health.heal,'report') as report:
            self.assertFalse(health.audit()['failures']);report.assert_not_called()

    def test_missing_frontend_asset_is_detected_without_page_contents(self):
        entry=self.path/'grabber.py';entry.write_text('')
        (self.path/'index.html').write_text('<script src="/static/missing.js"></script>')
        def response(url,**kwargs):return io.BytesIO(b'<html></html>' if url.endswith('/') else b'{"workers":[]}')
        with patch.object(core,'ENTRY',str(entry)),patch.object(health.shutil,'which',return_value=None),patch.object(health.urllib.request,'urlopen',side_effect=response),patch.object(health.heal,'report') as report:
            self.assertEqual(len(health.audit()['failures']),1)
            health.audit();report.assert_called_once()


class ServerHostTests(unittest.TestCase):
    def test_pi_memory_and_missing_proc(self):
        body = 'MemTotal: 4096000 kB\nMemAvailable: 1024000 kB\n'
        with patch.object(sys,'platform','linux'), patch('builtins.open',mock_open(read_data=body)):
            self.assertEqual(core.host_memory_mb(), (1000,4000))
        with patch.object(sys,'platform','linux'), patch('builtins.open',side_effect=FileNotFoundError):
            self.assertEqual(core.host_memory_mb(), (0,None))

    def test_mac_health_and_space(self):
        from shiguang import usage
        memory=SimpleNamespace(total=16<<30,available=6<<30)
        psutil=SimpleNamespace(virtual_memory=lambda:memory)
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys,'platform','darwin'), patch.dict(sys.modules,psutil=psutil), patch.object(usage,'MEDIA',Path(tmp)):
            (Path(tmp)/'media').mkdir()
            self.assertEqual(core.mem_available_mb(),6144)
            h=usage.read_health()
            self.assertEqual(h['mem_total'],16384)
            self.assertEqual(h['disks'][0]['mount'],tmp)
            with patch.object(usage,'q') as q:
                usage.record_health()
                self.assertEqual(q.call_args_list[0].args[1][2],'{}')
            with patch.object(usage,'kv_get',return_value={}), patch.object(usage,'kv_set') as save, patch.object(usage.subprocess,'run') as run:
                run.return_value=SimpleNamespace(returncode=0,stdout='1234  media')
                usage.record_space()
                self.assertEqual(save.call_args.args[1]['dirs'],{'media':1234*1024})
                save.reset_mock()
                run.return_value=SimpleNamespace(returncode=1,stdout='0 media')
                usage.record_space()
                save.assert_not_called()


if __name__=='__main__':unittest.main()
