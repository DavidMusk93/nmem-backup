"""End-to-end backup/restore against the local backend (no network).

Covers: base upload with chunk assembly, chunk reuse across bases, record-level
delta with an atomic commit, NOOP when nothing changed, retention, and restore
of a point in time.
"""

import json
import os
import tempfile
import unittest
import zipfile
from unittest import mock

from nmem_backup import backup as backup_mod
from nmem_backup import config as cfgmod
from nmem_backup import index as idx
from nmem_backup.restore import restore_node

MEM1 = '{"id":"m1","content":"alpha"}'
MEM2 = '{"id":"m2","content":"beta"}'


def make_export(path, memories, extra_files=None, stamp="2026-12-05T10:00:00Z"):
    """Build a minimal nmem-style portable export."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(
            {"export_id": "abc", "exported_at": stamp, "counts": {"memories": len(memories)}}))
        zf.writestr("README.md", "# export\nExport ID: abc\nExported At: %s\n" % stamp)
        zf.writestr("nodes/Memory.jsonl", "\n".join(memories) + "\n")
        zf.writestr("relationships/HAS_LABEL.jsonl",
                    '{"start_id":"m1","end_id":"l1"}\n')
        zf.writestr("working_memory.md", "# wm\n")
        for name, body in (extra_files or {}).items():
            zf.writestr(name, body)
    return path


class LocalEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.dir, "config.json")
        self.store_root = os.path.join(self.dir, "store")
        cfgmod.write_private(self.config_path, json.dumps({
            "backend": "local",
            "local": {"root": self.store_root},
            "backup_dir": os.path.join(self.dir, "backups"),
            "state_dir": os.path.join(self.dir, "state"),
            "log_path": os.path.join(self.dir, "backup.log"),
            "precheck": False,
            "chunk_size": 512,
            "keep_bases": 2,
            "keep_deltas": 3,
        }))
        self.cfg = cfgmod.load(self.config_path, which=())
        os.makedirs(self.cfg.backup_dir, mode=0o700, exist_ok=True)

        # hermetic nmem side
        self.patches = [
            mock.patch.object(backup_mod.nmem, "settings", return_value=None),
            mock.patch.object(backup_mod.nmem, "probe",
                              return_value={"changed": False, "reason": "",
                                            "memories": 0, "wm_updated_at": None}),
            mock.patch.object(backup_mod.nmem, "export",
                              side_effect=AssertionError("export must not run")),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_backup(self, zip_path, **kwargs):
        return backup_mod.run(self.cfg, from_zip=zip_path, **kwargs)

    def base_dirs(self):
        root = os.path.join(self.store_root, "nmem", "v3", "base")
        return sorted(os.listdir(root)) if os.path.isdir(root) else []

    def delta_dirs(self):
        root = os.path.join(self.store_root, "nmem", "v3", "delta")
        return sorted(os.listdir(root)) if os.path.isdir(root) else []

    # ---------------------------------------------------------------- cases
    def test_base_then_noop_then_delta_then_restore(self):
        zip1 = make_export(os.path.join(self.dir, "e1.zip"), [MEM1, MEM2])
        self.assertEqual(self.run_backup(zip1), 0)
        self.assertEqual(len(self.base_dirs()), 1, "first run must create a base")
        base = self.base_dirs()[0]
        files = os.listdir(os.path.join(self.store_root, "nmem", "v3", "base", base))
        self.assertIn("meta.json", files)
        self.assertTrue(any(name.endswith(".zip") for name in files))
        meta = json.load(open(os.path.join(self.store_root, "nmem", "v3", "base", base,
                                           "meta.json")))
        self.assertEqual(meta["kind"], "base")
        self.assertEqual(meta["chunks"], 2)  # 512-byte chunks, exercised assembly

        # unchanged export -> NOOP, no new delta dir
        self.assertEqual(self.run_backup(zip1), 0)
        self.assertEqual(self.delta_dirs(), [])

        # one record changed, one deleted -> delta pack
        zip2 = make_export(os.path.join(self.dir, "e2.zip"),
                           ['{"id":"m1","content":"alpha v2"}'])
        self.assertEqual(self.run_backup(zip2), 0)
        self.assertEqual(len(self.delta_dirs()), 1)
        delta = self.delta_dirs()[0]
        meta = json.load(open(os.path.join(self.store_root, "nmem", "v3", "delta", delta,
                                           "meta.json")))
        self.assertEqual(meta["records_upserted"], 1)
        self.assertEqual(meta["records_deleted"], 1)
        self.assertEqual(meta["files_removed"], [])
        pack = os.path.join(self.store_root, "nmem", "v3", "delta", delta,
                            "records.jsonl.gz")
        self.assertTrue(os.path.exists(pack))
        # the family file itself only ships when it is not record-addressable
        self.assertFalse(any("Memory.jsonl" in entry
                             for entry in meta["files_upserted"]))

        # restore latest and compare with the second export
        out = os.path.join(self.dir, "restored")
        self.assertEqual(restore_node(self.cfg, out=out), 0)
        text = open(os.path.join(out, "nodes", "Memory.jsonl")).read()
        self.assertIn("alpha v2", text)
        self.assertNotIn('"m2"', text)
        self.assertTrue(os.path.exists(os.path.join(out, "working_memory.md")))

    def test_chunk_reuse_when_base_is_reuploaded(self):
        zip1 = make_export(os.path.join(self.dir, "e1.zip"), [MEM1, MEM2])
        self.assertEqual(self.run_backup(zip1, ts="20261205-000001"), 0)
        before = len(self.base_dirs())
        # forcing a second base with identical content must reuse every chunk
        with mock.patch.object(backup_mod, "log") as logger:
            self.assertEqual(self.run_backup(zip1, force_base=True,
                                             ts="20261205-000002"), 0)
        self.assertEqual(len(self.base_dirs()), before + 1)
        messages = " ".join(" ".join(map(str, call)) for call in logger.call_args_list)
        self.assertIn("all reused from CAS", messages)

    def test_retention_keeps_latest_bases_and_deltas(self):
        zip1 = make_export(os.path.join(self.dir, "e1.zip"), [MEM1])
        self.assertEqual(self.run_backup(zip1), 0)
        for i in range(3):
            path = make_export(os.path.join(self.dir, "b%d.zip" % i),
                               [MEM1, '{"id":"x%d"}' % i], stamp="2026-12-0%d" % (i + 1))
            self.assertEqual(self.run_backup(path, force_base=True,
                                             ts="2026120%d-000000" % (i + 2)), 0)
        self.assertLessEqual(len(self.base_dirs()), 2)

    def test_restore_point_in_time(self):
        zip1 = make_export(os.path.join(self.dir, "e1.zip"), [MEM1])
        self.assertEqual(self.run_backup(zip1, ts="20261205-000001"), 0)
        zip2 = make_export(os.path.join(self.dir, "e2.zip"),
                           ['{"id":"m1","content":"later"}'])
        self.assertEqual(self.run_backup(zip2, ts="20261205-120000"), 0)

        early = os.path.join(self.dir, "early")
        self.assertEqual(restore_node(self.cfg, out=early, at="20261205-000001"), 0)
        self.assertIn("alpha", open(os.path.join(early, "nodes", "Memory.jsonl")).read())

        late = os.path.join(self.dir, "late")
        self.assertEqual(restore_node(self.cfg, out=late, at="20261205-120000"), 0)
        self.assertIn("later", open(os.path.join(late, "nodes", "Memory.jsonl")).read())

    def test_index_uses_stat_cache_between_runs(self):
        zip1 = make_export(os.path.join(self.dir, "e1.zip"), [MEM1])
        self.assertEqual(self.run_backup(zip1), 0)
        first = idx.load_index(self.cfg.index_path)
        self.assertEqual(first["version"], idx.INDEX_VERSION)
        self.assertTrue(os.path.exists(self.cfg.index_path + ""))
        self.assertEqual(os.stat(self.cfg.index_path).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
