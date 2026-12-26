"""Storage routing without real disk mounts or the production library."""
import importlib.util
import os
from pathlib import Path
import plistlib
import shutil
import tempfile
import unittest
from unittest.mock import patch, Mock

spec = importlib.util.spec_from_file_location('storage', Path(__file__).resolve().parents[1]/'shiguang/storage.py')
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


class ExpansionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.media = Path(tmp.name).resolve() / 'Primary'
        self.media.mkdir()
        self.extra = self.media.parent / 'Secondary' / 'Media'
        self.extra.parent.mkdir()
        patcher = patch.dict(os.environ, SHIGUANG_EXPANSION_ROOT=str(self.extra))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.file = self.media / 'sample'
        self.file.write_bytes(b'hello')

    @patch.dict(os.environ, SHIGUANG_EXPANSION_UUID='expected')
    def test_missing_or_symlink_is_not_used(self):
        self.assertEqual(storage.filing_root(self.media, [self.file]), self.media)
        self.assertFalse(self.extra.exists())
        self.extra.symlink_to(self.media)
        self.assertIsNone(storage.expansion(self.media))

    @patch.dict(os.environ, SHIGUANG_EXPANSION_UUID='expected')
    def test_identity(self):
        self.extra.mkdir()
        with patch.object(Path, 'is_mount', return_value=True), patch.object(Path, 'is_dir', return_value=True), \
             patch.object(Path, 'stat', autospec=True, side_effect=lambda path, **kw: Mock(st_mode=0o40700, st_dev=int(path != self.media))), \
             patch.object(os, 'access', return_value=True), patch.object(storage.subprocess, 'check_output') as probe:
            for uuid, path, expected in [('wrong', self.extra, None), ('expected', self.media, None),
                                         ('expected', self.extra.parent, self.extra)]:
                probe.return_value = plistlib.dumps(dict(VolumeUUID=uuid, MountPoint=str(path)))
                self.assertEqual(storage.expansion(self.media), expected)

    def test_scope(self):
        self.extra.mkdir()
        with patch.object(storage, 'expansion', return_value=self.extra):
            self.assertEqual(storage.root_for(self.media, self.file), self.media)
            self.assertEqual(storage.root_for(self.media, self.extra/'video'), self.extra)
            self.assertIsNone(storage.root_for(self.media, self.extra/'..'/'secret'))
            (self.extra/'escape').symlink_to(self.extra.parent)
            self.assertIsNone(storage.root_for(self.media, self.extra/'escape'/'secret'))

    def test_capacity_and_placement(self):
        unit = 1 << 30
        usage = type(shutil.disk_usage(self.media))
        sizes = {self.extra: usage(14*unit, unit, 13*unit), self.media: usage(12*unit, unit, 11*unit)}
        with patch.object(storage, 'expansion', return_value=self.extra), patch.object(shutil, 'disk_usage', side_effect=sizes.get):
            self.assertEqual(storage.usage(self.media), usage(26*unit, 2*unit, 24*unit))
            self.assertEqual(storage.filing_root(self.media, [self.file]), self.extra)
            sizes[self.extra] = usage(14*unit, 9*unit, 5*unit)
            self.assertEqual(storage.filing_root(self.media, [self.file]), self.media)


if __name__ == '__main__':
    unittest.main()
