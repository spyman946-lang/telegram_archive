"""Локальный HTTP-сервер для просмотра архива в стиле Telegram."""

from __future__ import annotations

import asyncio
import json
import mimetypes
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from archive_store import ArchiveStore
from viewer_sync import ViewerSyncRunner, check_all_archives, check_archive_updates


def _client_disconnected(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionAbortedError, BrokenPipeError, ConnectionResetError)):
        return True
    if isinstance(exc, OSError):
        return getattr(exc, "winerror", None) in (10053, 10054, 995)
    return False


def _read_archive_meta(store: ArchiveStore, slug: str) -> dict:
    path = store.archive_dir(slug) / "meta.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _viewer_dir() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        return base / "viewer"
    return Path(__file__).resolve().parent / "viewer"


def _safe_under_root(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _slug_from_api_path(path: str) -> str | None:
    """Из /api/archive/{slug} или /api/archive/{slug}/messages."""
    parts = path.strip("/").split("/")
    if len(parts) < 3 or parts[0] != "api" or parts[1] != "archive":
        return None
    return unquote(parts[2])


def _find_archive(store: ArchiveStore, slug: str) -> Any | None:
    """Поиск архива по slug (в т.ч. если в URL он был в percent-encoding)."""
    raw = slug.strip()
    if not raw:
        return None
    candidates = [raw, unquote(raw)]
    seen: set[str] = set()
    for s in candidates:
        if s in seen:
            continue
        seen.add(s)
        info = store.get_archive_by_slug(s)
        if info is not None:
            return info
    return None


def _archive_info_json(store: ArchiveStore, info: Any) -> dict:
    meta = _read_archive_meta(store, info.slug)
    parent = meta.get("parent_chat_title")
    return {
        "slug": info.slug,
        "title": info.title,
        "chat_type": info.chat_type,
        "message_count": info.message_count,
        "photo_url": f"/files/{info.photo_rel}" if info.photo_rel else None,
        "parent_chat_title": parent,
        "forum_topic_id": meta.get("forum_topic_id"),
    }


class ArchiveViewerServer:
    def __init__(self, store: ArchiveStore, host: str = "127.0.0.1", port: int = 0) -> None:
        self.store = store
        self.host = host
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.sync_runner = ViewerSyncRunner(store)
        viewer_dir = _viewer_dir()

        store_ref = store
        root_ref = store.root
        sync_runner = self.sync_runner

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def _read_json_body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length <= 0:
                    return {}
                try:
                    raw = self.rfile.read(length)
                    data = json.loads(raw.decode("utf-8"))
                    return data if isinstance(data, dict) else {}
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return {}

            def _safe_write(self, data: bytes) -> None:
                try:
                    self.wfile.write(data)
                except Exception as e:
                    if not _client_disconnected(e):
                        raise

            def _send_json(self, data: object, status: int = 200) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self._safe_write(body)
                except Exception as e:
                    if not _client_disconnected(e):
                        raise

            def _send_api_error(self, status: int, message: str) -> None:
                self._send_json({"error": message}, status=status)

            def _send_file(self, path: Path) -> None:
                if not path.is_file():
                    self.send_error(404)
                    return
                mime, _ = mimetypes.guess_type(str(path))
                mime = mime or "application/octet-stream"
                try:
                    data = path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self._safe_write(data)
                except Exception as e:
                    if not _client_disconnected(e):
                        raise

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                qs = parse_qs(parsed.query)

                if path == "/" or path == "/index.html":
                    html = (viewer_dir / "index.html").read_text(encoding="utf-8")
                    body = html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if path.startswith("/static/"):
                    rel = path[len("/static/") :].lstrip("/")
                    fp = (viewer_dir / rel).resolve()
                    if fp.is_file() and _safe_under_root(fp, viewer_dir):
                        self._send_file(fp)
                    else:
                        self.send_error(404)
                    return

                if path == "/api/archives":
                    items = []
                    for a in store_ref.list_archives():
                        items.append(
                            {
                                "slug": a.slug,
                                "title": a.title,
                                "chat_type": a.chat_type,
                                "message_count": a.message_count,
                                "updated_at": a.updated_at,
                                "photo_url": f"/files/{a.photo_rel}" if a.photo_rel else None,
                            }
                        )
                    self._send_json({"archives": items})
                    return

                if path.startswith("/api/archive/") and path.endswith("/messages"):
                    slug = _slug_from_api_path(path)
                    if not slug:
                        self._send_api_error(404, "Неверный путь API")
                        return
                    info = _find_archive(store_ref, slug)
                    if info is None:
                        self._send_api_error(404, f"Архив не найден: {slug}")
                        return
                    before = qs.get("before_id", [None])[0]
                    limit = int(qs.get("limit", ["60"])[0])
                    before_id = int(before) if before else None
                    msgs = store_ref.fetch_messages(
                        info.id, before_id=before_id, limit=limit
                    )
                    payload = _archive_info_json(store_ref, info)
                    payload["messages"] = [
                        _msg_json(m, slug=info.slug, root=root_ref) for m in msgs
                    ]
                    payload["has_more"] = len(msgs) >= limit
                    self._send_json(payload)
                    return

                if path.startswith("/api/archive/"):
                    slug = _slug_from_api_path(path)
                    if slug and path.count("/") == 3:
                        info = _find_archive(store_ref, slug)
                        if info is None:
                            self._send_api_error(404, f"Архив не найден: {slug}")
                            return
                        self._send_json(_archive_info_json(store_ref, info))
                        return

                if path.startswith("/files/"):
                    rel = unquote(path[len("/files/") :])
                    fp = (root_ref / rel).resolve()
                    if not _safe_under_root(fp, root_ref):
                        self.send_error(403)
                        return
                    self._send_file(fp)
                    return

                self.send_error(404)

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                body = self._read_json_body()

                if path == "/api/sync/status":
                    self._send_json(sync_runner.snapshot())
                    return

                if path == "/api/sync/cancel":
                    sync_runner.cancel()
                    self._send_json({"ok": True})
                    return

                if path == "/api/sync/check":
                    slug = body.get("slug")
                    try:
                        if slug:
                            data = asyncio.run(
                                check_archive_updates(store_ref, str(slug))
                            )
                        else:
                            data = asyncio.run(check_all_archives(store_ref))
                        self._send_json(data)
                    except Exception as e:
                        self._send_api_error(400, str(e))
                    return

                if path == "/api/sync/run":
                    slug = body.get("slug")
                    if not slug:
                        self._send_api_error(400, "Укажите slug архива")
                        return
                    try:
                        data = sync_runner.start(str(slug))
                        self._send_json(data)
                    except Exception as e:
                        self._send_api_error(400, str(e))
                    return

                if path.startswith("/api/archive/") and path.endswith("/sync"):
                    slug = _slug_from_api_path(path.replace("/sync", ""))
                    if not slug:
                        self._send_api_error(404, "Неверный путь")
                        return
                    try:
                        data = sync_runner.start(slug)
                        self._send_json(data)
                    except Exception as e:
                        self._send_api_error(400, str(e))
                    return

                self.send_error(404)

        self._handler = Handler

    @property
    def url(self) -> str:
        if self._httpd is None:
            return ""
        host = self.host
        if host == "0.0.0.0":
            host = "127.0.0.1"
        return f"http://{host}:{self._httpd.server_port}/"

    def start(self) -> str:
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._handler)
        if self.port == 0:
            self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd = None


def _msg_json(m: dict, *, slug: str, root: Path) -> dict:
    media_url = f"/files/{m['media_rel']}" if m.get("media_rel") else None
    thumb_url = f"/files/{m['thumb_rel']}" if m.get("thumb_rel") else None
    avatar_url = None
    sid = m.get("sender_id")
    if sid:
        ava = root / slug / "avatars" / f"{sid}.jpg"
        if ava.is_file():
            avatar_url = f"/files/{slug}/avatars/{sid}.jpg"
    return {
        "message_id": m["message_id"],
        "date_utc": m["date_utc"],
        "sender_id": m["sender_id"],
        "sender_name": m["sender_name"],
        "sender_username": m["sender_username"],
        "text": m["text"],
        "is_outgoing": bool(m["is_outgoing"]),
        "reply_to_msg_id": m["reply_to_msg_id"],
        "media_type": m["media_type"],
        "media_filename": (
            Path(m["media_rel"]).name if m.get("media_rel") else None
        ),
        "media_url": media_url,
        "media_mime": m["media_mime"],
        "media_width": m["media_width"],
        "media_height": m["media_height"],
        "media_duration": m["media_duration"],
        "thumb_url": thumb_url,
        "grouped_id": m["grouped_id"],
        "avatar_url": avatar_url,
    }
