"""Run: python3 -m unittest discover -s scripts"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from files import write_atomic


class WriteAtomic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "a.svg"
        self.path.write_text("old")

    def test_syncs_the_new_text_before_replacing_the_old(self):
        calls = mock.Mock()
        calls.fsync.side_effect = os.fsync
        calls.replace.side_effect = os.replace
        with mock.patch("os.fsync", calls.fsync), mock.patch("os.replace", calls.replace):
            write_atomic(self.path, "new")
        self.assertEqual([c[0] for c in calls.mock_calls], ["fsync", "replace"])
        self.assertEqual(self.path.read_text(), "new")

    def test_a_failure_keeps_the_old_file_and_leaves_no_temp_file(self):
        with mock.patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            write_atomic(self.path, "new")
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(list(self.dir.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
