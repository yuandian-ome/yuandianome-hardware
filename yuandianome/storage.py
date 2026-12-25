"""Record storage, metadata sidecars and quota-based retention."""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path

log = logging.getLogger(__name__)


class FileStore:
    def __init__(self, records_dir: str | Path, work_dir: str | Path,
                 quota_bytes: int = 4 * 1024 * 1024 * 1024):
        self.records_dir = Path(records_dir)
        self.work_dir = Path(work_dir)
        self.quota_bytes = int(quota_bytes)
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def new_work_dir(self, session_id: str) -> Path:
        path = self.work_dir / session_id
        path.mkdir(parents=True, exist_ok=False)
        return path

    def _files(self) -> list[Path]:
        return sorted([p for p in self.records_dir.rglob("*.mp4") if p.is_file()],
                      key=lambda p: (p.stat().st_mtime, str(p)))

    def total_bytes(self) -> int:
        return sum(p.stat().st_size for p in self._files())

    def prune(self, protected: Path | None = None) -> list[Path]:
        removed: list[Path] = []
        protected = protected.resolve() if protected else None
        while True:
            files = self._files()
            total = sum(p.stat().st_size for p in files)
            if total <= self.quota_bytes:
                break
            victim = next((p for p in files if p.resolve() != protected), None)
            if victim is None:
                break
            try:
                meta = victim.with_suffix(".json")
                victim.unlink()
                if meta.exists():
                    meta.unlink()
                removed.append(victim)
                log.info("quota: removed oldest %s", victim)
            except OSError as exc:
                log.warning("quota: could not remove %s: %s", victim, exc)
                break
        if removed:
            log.info("quota: removed %d old clip(s), remaining %.1f MiB",
                     len(removed), self.total_bytes() / (1024 * 1024))
        return removed

    def publish(self, work_dir: Path, session_id: str, final_tmp: Path,
                metadata: dict) -> Path:
        """Atomically move a finalized MP4 into records/YYYY-MM-DD and add metadata."""
        work_dir = Path(work_dir)
        final_tmp = Path(final_tmp)
        date_label = time.strftime("%Y-%m-%d", time.localtime(metadata.get("started_epoch", time.time())))
        out_dir = self.records_dir / date_label
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / ("yuandianome_%s.mp4" % session_id)
        if target.exists():
            raise FileExistsError(target)
        staged = out_dir / (".%s.part" % target.name)
        shutil.copyfile(final_tmp, staged)
        # r+b (rather than rb) is needed for fsync on Windows too.
        with open(staged, "r+b") as fh:
            os.fsync(fh.fileno())
        os.replace(staged, target)
        try:
            dirfd = os.open(out_dir, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except OSError:
            pass
        meta = dict(metadata)
        meta["saved_path"] = str(target)
        meta_path = target.with_suffix(".json")
        tmp_meta = meta_path.with_suffix(".json.tmp")
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_meta, meta_path)
        self.prune(protected=target)
        return target
