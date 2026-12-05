"""Index/diff behaviour: record keys, stat cache, delta packs."""

import json
import os
import tempfile
import unittest
import zipfile
import io

from nmem_backup import index as idx


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path) or root, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


class RecordKeyTest(unittest.TestCase):
    def test_prefers_stable_ids(self):
        self.assertEqual(idx.rec_key({"id": "a", "memory_id": "b"}), "a")
        self.assertEqual(idx.rec_key({"memory_id": "b"}), "b")
        self.assertEqual(idx.rec_key({"thread_id": "t"}), "t")

    def test_relationship_edges_use_pair(self):
        self.assertEqual(idx.rec_key({"start_id": "s", "end_id": "e"}), "s|e")

    def test_unknown_shape_returns_none(self):
        self.assertIsNone(idx.rec_key({"foo": 1}))
        self.assertIsNone(idx.rec_key({"id": ""}))

    def test_duplicate_keys_group_into_one_digest(self):
        lines = ['{"id":"x","v":1}', '{"id":"x","v":2}']
        self.assertEqual(idx.group_digest(lines), idx.group_digest(sorted(lines)))
        self.assertNotEqual(idx.group_digest(lines), idx.group_digest(lines[:1]))


class CanonicalFileTest(unittest.TestCase):
    def test_export_metadata_is_normalised(self):
        a = b'{"export_id":"aaa","exported_at":"2026-01-01T00:00:00Z","counts":{"m":5}}'
        b = b'{"export_id":"bbb","exported_at":"2026-02-02T00:00:00Z","counts":{"m":5}}'
        self.assertEqual(idx.digest_bytes(idx.canonical_file_bytes("manifest.json", a)),
                         idx.digest_bytes(idx.canonical_file_bytes("manifest.json", b)))

    def test_substantive_change_survives(self):
        a = b'{"exported_at":"x","counts":{"m":5}}'
        b = b'{"exported_at":"x","counts":{"m":6}}'
        self.assertNotEqual(idx.digest_bytes(idx.canonical_file_bytes("manifest.json", a)),
                            idx.digest_bytes(idx.canonical_file_bytes("manifest.json", b)))

    def test_readme_stamp_lines_are_ignored(self):
        a = b"# x\nExport ID: 111\nExported At: 2026-01-01\nbody\n"
        b = b"# x\nExport ID: 222\nExported At: 2026-02-02\nbody\n"
        self.assertEqual(idx.canonical_file_bytes("README.md", a),
                         idx.canonical_file_bytes("README.md", b))

    def test_data_files_are_untouched(self):
        payload = b"hello"
        self.assertEqual(idx.canonical_file_bytes("sources/a.md", payload), payload)


class DiffTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def test_first_run_indexes_everything(self):
        write(self.root, "nodes/Memory.jsonl", '{"id":"m1","content":"a"}\n')
        write(self.root, "README.md", "hello\n")
        diff = idx.diff_tree(self.root, {})
        self.assertEqual(diff.stats["records_upserted"], 1)
        self.assertEqual(diff.stats["files_changed"], 1)
        self.assertEqual(diff.skipped, 0)

    def test_unchanged_files_come_from_the_stat_cache(self):
        write(self.root, "nodes/Memory.jsonl", '{"id":"m1"}\n')
        write(self.root, "README.md", "hello\n")
        first = idx.diff_tree(self.root, {})
        second = idx.diff_tree(self.root, first.index)
        self.assertEqual(second.skipped, 2)
        self.assertEqual(second.bytes_read, 0)
        self.assertEqual(second.stats["records_upserted"], 0)
        self.assertEqual(second.stats["files_changed"], 0)

    def test_record_change_and_delete(self):
        path = write(self.root, "nodes/Memory.jsonl",
                     '{"id":"m1","v":1}\n{"id":"m2","v":1}\n')
        first = idx.diff_tree(self.root, {})
        write(self.root, "nodes/Memory.jsonl", '{"id":"m1","v":2}\n')
        second = idx.diff_tree(self.root, first.index)
        self.assertEqual(set(second.upserts["nodes/Memory.jsonl"]), {"m1"})
        self.assertEqual(second.deletes["nodes/Memory.jsonl"], {"m2"})
        self.assertNotEqual(os.stat(path).st_mtime_ns, 0)

    def test_family_removed_is_tombstoned(self):
        write(self.root, "relationships/MENTIONS.jsonl",
              '{"start_id":"a","end_id":"b"}\n')
        first = idx.diff_tree(self.root, {})
        os.unlink(os.path.join(self.root, "relationships/MENTIONS.jsonl"))
        second = idx.diff_tree(self.root, first.index)
        self.assertIn("a|b", second.deletes["relationships/MENTIONS.jsonl"])

    def test_unkeyable_jsonl_falls_back_to_whole_file(self):
        write(self.root, "feed_events/x.jsonl", '{"no_id":1}\n')
        diff = idx.diff_tree(self.root, {})
        self.assertIn("feed_events/x.jsonl", diff.index["files"])
        self.assertNotIn("feed_events/x.jsonl", diff.index["families"])


class DeltaPackTest(unittest.TestCase):
    def test_apply_roundtrip(self):
        tree = tempfile.mkdtemp()
        write(tree, "nodes/Memory.jsonl", '{"id":"m1","v":1}\n{"id":"m2","v":1}\n')
        upserts = {"nodes/Memory.jsonl": {"m1": ['{"id":"m1","v":2}'],
                                          "m3": ['{"id":"m3","v":1}']}}
        deletes = {"nodes/Memory.jsonl": {"m2"}}
        pack, count = idx.build_delta_pack(upserts, deletes)
        self.assertEqual(count, 3)  # 2 upserts + 1 tombstone
        added, removed = idx.apply_record_pack(tree, pack)
        self.assertEqual((added, removed), (2, 1))
        text = open(os.path.join(tree, "nodes/Memory.jsonl")).read()
        self.assertIn('"m3"', text)
        self.assertNotIn('"m2"', text)
        self.assertIn('"v": 2' if '"v": 2' in text else '"v":2', text)

    def test_tombstone_dropped_when_upserted(self):
        upserts = {"a.jsonl": {"k": ["{}"]}}
        pack, count = idx.build_delta_pack(upserts, {"a.jsonl": {"k"}})
        self.assertEqual(count, 1)


class PathTest(unittest.TestCase):
    def test_safe_rel_rejects_traversal(self):
        with self.assertRaises(ValueError):
            idx.safe_rel("../../etc/passwd")
        self.assertEqual(idx.safe_rel("/a/b"), "a/b")

    def test_extract_zip_repairs_cp437_names(self):
        name = "资料/报告.md"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo(name)
            info.flag_bits &= ~0x800          # simulate a non-UTF-8 archiver
            zf.writestr(info, "body")
        dest = tempfile.mkdtemp()
        with zipfile.ZipFile(buf) as zf:
            idx.extract_zip(zf, dest)
        found = idx.walk_files(dest)
        self.assertEqual(found, [os.path.join("资料", "报告.md")])


class IndexFileTest(unittest.TestCase):
    def test_save_load_roundtrip_is_private(self):
        path = os.path.join(tempfile.mkdtemp(), "index.json.gz")
        idx.save_index(path, {"version": 4, "families": {"a": {"s": [1, 2], "k": {}}},
                              "files": {}})
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        loaded = idx.load_index(path)
        self.assertEqual(loaded["version"], 4)

    def test_legacy_index_is_migrated(self):
        path = os.path.join(tempfile.mkdtemp(), "index.json")
        long_digest = "a" * 64
        with open(path, "w") as fh:
            json.dump({"version": 3, "families": {"f": {"k": {"x": long_digest}}},
                       "files": {"p": long_digest}}, fh)
        loaded = idx.load_index(path)
        self.assertEqual(loaded["version"], 4)
        self.assertEqual(loaded["migrated_from"], 3)
        self.assertEqual(loaded["families"]["f"]["k"]["x"], "a" * idx.DIGEST_CHARS)


if __name__ == "__main__":
    unittest.main()
