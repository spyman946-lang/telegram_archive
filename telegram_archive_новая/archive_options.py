"""Настройки сохранения медиа при архивации."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ArchiveMediaOptions:
    download_photos: bool = True
    download_videos: bool = True
    download_audio: bool = True
    download_files: bool = True
    media_workers: int = 3
    media_batch_size: int = 16
    fast_mode: bool = False

    @classmethod
    def from_settings(cls, data: dict) -> ArchiveMediaOptions:
        text_only = bool(data.get("text_only", False))
        photos = False if text_only else bool(data.get("download_photos", True))
        videos = False if text_only else bool(data.get("download_videos", True))
        audio = False if text_only else bool(data.get("download_audio", True))
        files = False if text_only else bool(data.get("download_files", True))
        try:
            workers = int(data.get("media_download_workers", 3))
        except (TypeError, ValueError):
            workers = 3
        try:
            batch = int(data.get("media_batch_size", 16))
        except (TypeError, ValueError):
            batch = 16
        return cls(
            download_photos=photos,
            download_videos=videos,
            download_audio=audio,
            media_workers=_clamp(workers, 1, 5),
            media_batch_size=_clamp(batch, 1, 32),
            fast_mode=bool(data.get("fast_mode", False)),
        )

    def to_settings(self, *, text_only: bool) -> dict:
        return {
            "text_only": text_only,
            "download_photos": self.download_photos,
            "download_videos": self.download_videos,
            "download_audio": self.download_audio,
            "download_files": self.download_files,
            "media_download_workers": self.media_workers,
            "media_batch_size": self.media_batch_size,
            "fast_mode": self.fast_mode,
        }


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))
