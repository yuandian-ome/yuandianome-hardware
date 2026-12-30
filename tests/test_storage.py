import shutil
import os
import unittest
import uuid
from pathlib import Path

from yuandianome.storage import FileStore
from yuandianome.plugins.upload_http import UploadHttpPlugin


class FileStoreQuotaTests(unittest.TestCase):
    def test_recover_before_event_and_preserve_existing_attempts(self):
        root = Path(__file__).resolve().parent.parent / ".test_tmp" / uuid.uuid4().hex
        root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, root)
        store = FileStore(root / 'records', root / 'work', quota_bytes=1)
        store.track_uploads = True
        source = store.work_dir / 'final.mp4'
        source.write_bytes(b'video')
        clip = store.publish(store.work_dir, 'sid-one', source, {})
        marker = clip.with_suffix('.mp4.pending')
        self.assertEqual(store.prune(), [])
        self.assertTrue(marker.exists())
        historical = clip.with_name('yuandianome_historical.mp4')
        historical.write_bytes(b'historical')
        plugin = UploadHttpPlugin({'queue_path': str(root / 'queue.json')})
        plugin.records_dir = store.records_dir
        plugin._recover_pending()
        self.assertEqual(plugin.protected_upload_paths(), [clip])
        self.assertEqual(plugin._jobs[0]['session_id'], 'sid-one')
        self.assertFalse(marker.exists())
        plugin._jobs[0]['attempts'] = 2
        plugin._save_queue_locked()
        marker.touch()
        plugin._load_queue()
        plugin._recover_pending()
        self.assertEqual(plugin.protected_upload_paths(), [clip])
        self.assertEqual(plugin._jobs[0]['attempts'], 2)
        self.assertFalse(marker.exists())

    def test_cleanup_only_stale_staging_without_losing_pending_clip(self):
        root = Path(__file__).resolve().parent.parent / ".test_tmp" / uuid.uuid4().hex
        root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, root)
        store = FileStore(root / 'records', root / 'work')
        day = store.records_dir / '2026-12-29'
        day.mkdir()
        old = day / '.yuandianome_old.mp4.part'
        recent = day / '.yuandianome_recent.mp4.part'
        marker = day / 'yuandianome_test.mp4.pending'
        for path in (old, recent, marker, marker.with_suffix('')):
            path.touch()
        for path in (old, marker):
            os.utime(path, (1000000000, 1000000000))
        store.cleanup_staging()
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(marker.exists())

    def test_prune_skips_queued_upload_paths(self):
        test_root = Path(__file__).resolve().parent.parent / ".test_tmp"
        test_root.mkdir(parents=True, exist_ok=True)
        root = test_root / ("storage_" + uuid.uuid4().hex)
        root.mkdir()
        try:
            root_path = Path(root)
            records = root_path / "records"
            store = FileStore(records, root_path / "work", quota_bytes=1)
            queued = records / "2026-12-01" / "queued.mp4"
            other = records / "2026-12-02" / "other.mp4"
            queued.parent.mkdir(parents=True)
            other.parent.mkdir(parents=True)
            queued.write_bytes(b"queued-video")
            other.write_bytes(b"other-video")
            store.set_protected_paths_provider(lambda: [queued])

            removed = store.prune()

            self.assertEqual(removed, [other])
            self.assertTrue(queued.exists())
            self.assertFalse(other.exists())
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
