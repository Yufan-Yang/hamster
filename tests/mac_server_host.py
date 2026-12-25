"""Media mount guards for the macOS LaunchAgent, without mounting any disk."""
import importlib.util
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('server_host', Path(__file__).resolve().parents[1]/'mac/server_host.py')
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)


class HostTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.media = Path(folder.name)/'Media'
        self.media.mkdir()
        (self.media/'existing').touch()

    def test_directory_on_system_disk_is_refused_before_probing(self):
        with patch.object(host.subprocess, 'check_output') as disk:
            with self.assertRaises(RuntimeError):
                host.check_media(self.media, 'paired')
            disk.assert_not_called()

    def test_only_readable_paired_volume_is_accepted(self):
        with patch.object(Path, 'is_mount', return_value=True), patch.object(
                host.subprocess, 'check_output', return_value=plistlib.dumps({'VolumeUUID':'paired'})):
            self.assertEqual(host.check_media(self.media, 'paired'), self.media.stat().st_dev)
            with self.assertRaises(RuntimeError):
                host.check_media(self.media, 'different')
            with patch.object(host.os, 'access', return_value=False), self.assertRaises(RuntimeError):
                host.check_media(self.media, 'paired')
            alias = self.media.parent/'alias'
            alias.symlink_to(self.media)
            with self.assertRaises(RuntimeError):
                host.check_media(alias, 'paired')


if __name__ == '__main__':
    unittest.main()
