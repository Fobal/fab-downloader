# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from fabdl.records import RECORD_FILE, BuildRecord, read_records, records_in_subfolders, with_record, write_records

RECORD = BuildRecord("asset1", "ns1", "art53", "Flow Graph", "UE_5.3", "1.0+build", "Windows", "2026-10-29T12:00:00+00:00")
OTHER = BuildRecord("asset2", "ns2", "art2", "Rocks", "UE_5.4", "2", "Windows", "")


class RecordTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_written_records_read_back(self):
        write_records(self.root, [RECORD, OTHER])

        self.assertEqual(read_records(self.root), [RECORD, OTHER])
        self.assertEqual([path.name for path in self.root.iterdir()], [RECORD_FILE], "no temporary file is left")

    def test_reads_the_single_record_of_older_files(self):
        (self.root / RECORD_FILE).write_text(json.dumps(asdict(RECORD)))

        self.assertEqual(read_records(self.root), [RECORD])

    def test_leaves_out_missing_files_and_damaged_entries(self):
        self.assertEqual(read_records(self.root), [])
        (self.root / RECORD_FILE).write_text("not json")
        self.assertEqual(read_records(self.root), [])
        (self.root / RECORD_FILE).write_text(json.dumps([{}, "text", asdict(OTHER)]))
        self.assertEqual(read_records(self.root), [OTHER])

    def test_a_new_record_replaces_the_items_earlier_one(self):
        newer = BuildRecord("asset1", "ns1", "art54", "Flow Graph", "UE_5.4", "2.0", "Windows", "")

        self.assertEqual(with_record([RECORD, OTHER], newer), [OTHER, newer])

    def test_finds_the_records_in_subfolders(self):
        for name, records in (("B", [OTHER]), ("A", [RECORD]), ("Untracked", [])):
            (self.root / name).mkdir()
            if records:
                write_records(self.root / name, records)
        write_records(self.root, [OTHER])  # The parent's own record is not one of its subfolders'.

        found = records_in_subfolders(self.root)

        self.assertEqual([(b.folder.name, b.record) for b in found], [("A", RECORD), ("B", OTHER)])
        self.assertEqual(records_in_subfolders(self.root / "Missing"), [])


if __name__ == "__main__":
    unittest.main()
