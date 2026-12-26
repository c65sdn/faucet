#!/usr/bin/env python3

"""Unit tests for config file watching."""

# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os
import tempfile
import unittest

from faucet.config_parser_util import config_file_hash
from faucet.valve_util import stat_config_files
from faucet.valves_manager import ConfigWatcher


class ConfigWatcherTestCase(unittest.TestCase):
    """Test detection of changes to a config file and its includes."""

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.paths = [
            os.path.join(tmpdir.name, name) for name in ("faucet.yaml", "acls.yaml")
        ]
        for path in self.paths:
            self.write(path, "a: 1\n")
        self.watcher = ConfigWatcher()
        self.load()

    @staticmethod
    def write(path, content):
        """Replace the content of a config file."""
        with open(path, "w", encoding="utf-8") as config_file:
            config_file.write(content)

    def load(self):
        """Record the current files as the loaded config."""
        self.watcher.update(
            self.paths[0], {path: config_file_hash(path) for path in self.paths}
        )
        self.watcher.files_changed()

    def test_unloaded(self):
        """A watcher with no config has nothing to report."""
        self.assertFalse(ConfigWatcher().files_changed())

    def test_unchanged(self):
        """Unmodified files are never reported."""
        for _ in range(2):
            self.assertFalse(self.watcher.files_changed())

    def test_edit(self):
        """An edit to either file is reported until it has been loaded."""
        for path in self.paths:
            with self.subTest(path=os.path.basename(path)):
                self.write(path, "a: 1\nb: 2\n")
                self.assertTrue(self.watcher.files_changed())
                self.assertTrue(self.watcher.files_changed())
                self.load()
                self.assertFalse(self.watcher.files_changed())

    def test_edit_with_same_stat(self):
        """An edit that leaves the file attributes alone is found by content."""
        self.write(self.paths[1], "a: 2\n")
        self.watcher.config_file_stats = stat_config_files(self.watcher.config_hashes)
        self.assertTrue(self.watcher.files_changed())

    def test_removed_include(self):
        """Removing an included file is reported."""
        os.remove(self.paths[1])
        self.assertTrue(self.watcher.files_changed())


if __name__ == "__main__":
    unittest.main()  # pytype: disable=module-attr
