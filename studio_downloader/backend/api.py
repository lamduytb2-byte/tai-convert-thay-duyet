from __future__ import annotations

import traceback
import json
from pathlib import Path
from typing import Any

from .config import AppSettings, SUPPORTED_COOKIE_PLATFORMS, ensure_dirs
from .downloader import VideoDownloader
from .transcribe import MediaPipeline
from .utils import detect_platform


class StudioApi:
    def __init__(self):
        ensure_dirs()
        self.settings = AppSettings()
        self.downloader = VideoDownloader(self.settings)
        self.media = MediaPipeline(self.settings)
        self.window = None

    def bind_window(self, window: Any) -> None:
        self.window = window

    def status(self) -> dict[str, Any]:
        return self._ok(
            {
                "output_dir": str(self.settings.output_dir),
                "data_dir": str(self.settings.data_dir),
                "cookie_dir": str(self.settings.data_dir / "cookies"),
                "cookies": self._cookie_status(),
            }
        )

    def inspect_url(self, url: str, use_cookie: bool = False) -> dict[str, Any]:
        return self._call(lambda: self.downloader.inspect(url.strip(), use_cookie))

    def download_url(self, url: str, use_cookie: bool = False) -> dict[str, Any]:
        return self._call(lambda: self.downloader.download(url.strip(), use_cookie, self._emit))

    def crawl_url(self, url: str, use_cookie: bool = False, limit: int = 24, mode: str | None = None) -> dict[str, Any]:
        return self._call(lambda: self.downloader.crawl(url.strip(), use_cookie, int(limit), self._emit, mode))

    def download_selected(self, items: Any = None, urls: Any = None, use_cookie: bool = False) -> dict[str, Any]:
        return self._call(lambda: self._download_selected(items, urls, use_cookie))

    def cookie_status(self, platform: str | None = None) -> dict[str, Any]:
        return self._call(lambda: {"cookies": self._cookie_status(platform)})

    def get_cookie(self, platform: str) -> dict[str, Any]:
        return self._call(lambda: self._get_cookie(platform))

    def save_cookie(self, platform: str, content: str) -> dict[str, Any]:
        return self._call(lambda: self._save_cookie(platform, content))

    def import_cookie(self, platform: str, source_path: str) -> dict[str, Any]:
        return self._call(lambda: self._import_cookie(platform, source_path))

    def import_existing_cookies(self) -> dict[str, Any]:
        return self._call(self._import_existing_cookies)

    def transcribe_video(self, video_path: str, source_language: str | None = None, model_size: str = "small") -> dict[str, Any]:
        return self._call(lambda: self.media.transcribe(video_path, source_language or None, model_size, self._emit))

    def dub_video(
        self,
        video_path: str,
        target_language: str,
        source_language: str | None = None,
        model_size: str = "small",
    ) -> dict[str, Any]:
        return self._call(lambda: self.media.dub(video_path, target_language, source_language or None, model_size, self._emit))

    def detect_platform(self, url: str) -> dict[str, Any]:
        return self._ok({"platform": detect_platform(url)})

    def open_output_dir(self) -> dict[str, Any]:
        return self._call(lambda: self._open_path(self.settings.output_dir))

    def open_url(self, url: str) -> dict[str, Any]:
        return self._call(lambda: self._open_url(url))

    def open_file_folder(self, path: str) -> dict[str, Any]:
        return self._call(lambda: self._open_file_folder(path))

    def choose_video_file(self) -> dict[str, Any]:
        return self._call(self._choose_video_file)

    def choose_cookie_file(self) -> dict[str, Any]:
        return self._call(self._choose_cookie_file)

    def _open_path(self, path: Path) -> dict[str, str]:
        import os

        os.startfile(path)
        return {"opened": str(path)}

    def _open_url(self, url: str) -> dict[str, str]:
        import os

        value = str(url or "").strip()
        if not value:
            raise ValueError("Missing URL")
        os.startfile(value)
        return {"opened": value}

    def _open_file_folder(self, path: str) -> dict[str, str]:
        import os

        raw_path = str(path or "").strip()
        if not raw_path:
            raise ValueError("Missing path")
        value = Path(raw_path).expanduser()
        target = value.parent if value.is_file() else value
        if not target.exists():
            raise FileNotFoundError(f"Folder not found: {target}")
        os.startfile(target)
        return {"opened": str(target)}

    def _choose_video_file(self) -> dict[str, Any]:
        if not self.window:
            raise RuntimeError("Window is not ready")
        try:
            import webview
        except ImportError as exc:
            raise RuntimeError("pywebview is not installed") from exc

        result = self.window.create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=("Video files (*.mp4;*.mov;*.mkv;*.webm;*.avi)", "All files (*.*)"),
        )
        path = result[0] if result else ""
        return {"path": path}

    def _choose_cookie_file(self) -> dict[str, Any]:
        if not self.window:
            raise RuntimeError("Window is not ready")
        try:
            import webview
        except ImportError as exc:
            raise RuntimeError("pywebview is not installed") from exc

        result = self.window.create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=("Cookie files (*.txt;*.cookies)", "All files (*.*)"),
        )
        path = result[0] if result else ""
        return {"path": path}

    def _cookie_status(self, platform: str | None = None) -> dict[str, Any]:
        platforms = [self._cookie_platform(platform)] if platform else list(SUPPORTED_COOKIE_PLATFORMS)
        return {name: self._cookie_record(name) for name in platforms}

    def _cookie_record(self, platform: str) -> dict[str, Any]:
        workspace_path = self.settings.cookie_path(platform)
        legacy_path = self.settings.legacy_cookie_path(platform)
        active_path = self.settings.cookies_for(platform)
        source = None
        if active_path and workspace_path and active_path == workspace_path:
            source = "workspace"
        elif active_path and legacy_path and active_path == legacy_path:
            source = "legacy"
        stat_path = active_path or workspace_path
        return {
            "platform": platform,
            "path": str(workspace_path) if workspace_path else None,
            "workspace_path": str(workspace_path) if workspace_path else None,
            "exists": bool(workspace_path and workspace_path.exists()),
            "active_path": str(active_path) if active_path else None,
            "active_exists": bool(active_path),
            "source": source,
            "legacy_path": str(legacy_path) if legacy_path else None,
            "legacy_exists": bool(legacy_path and legacy_path.exists()),
            "size": stat_path.stat().st_size if stat_path and stat_path.exists() else 0,
        }

    def _get_cookie(self, platform: str) -> dict[str, Any]:
        platform = self._cookie_platform(platform)
        record = self._cookie_record(platform)
        active_path = self.settings.cookies_for(platform)
        content = active_path.read_text(encoding="utf-8", errors="ignore") if active_path else ""
        return record | {"content": content}

    def _save_cookie(self, platform: str, content: str) -> dict[str, Any]:
        platform = self._cookie_platform(platform)
        path = self.settings.cookie_path(platform)
        if not path:
            raise ValueError(f"Unsupported cookie platform: {platform}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(content or ""), encoding="utf-8")
        return self._cookie_record(platform)

    def _import_cookie(self, platform: str, source_path: str) -> dict[str, Any]:
        platform = self._cookie_platform(platform)
        source = Path(source_path).expanduser()
        if not source.exists() or not source.is_file():
            raise FileNotFoundError(f"Cookie file not found: {source}")
        content = source.read_text(encoding="utf-8", errors="ignore")
        record = self._save_cookie(platform, content)
        return record | {"imported_from": str(source)}

    def _import_existing_cookies(self) -> dict[str, Any]:
        imported: dict[str, Any] = {}
        skipped: dict[str, Any] = {}
        for platform in SUPPORTED_COOKIE_PLATFORMS:
            workspace_path = self.settings.cookie_path(platform)
            legacy_path = self.settings.legacy_cookie_path(platform)
            if workspace_path and workspace_path.exists():
                skipped[platform] = {"reason": "workspace cookie already exists", "path": str(workspace_path)}
                continue
            if not legacy_path or not legacy_path.exists():
                skipped[platform] = {"reason": "no legacy cookie", "legacy_path": str(legacy_path) if legacy_path else None}
                continue
            imported[platform] = self._import_cookie(platform, str(legacy_path))
        return {"imported": imported, "skipped": skipped, "cookies": self._cookie_status()}

    def _download_selected(self, items: Any, urls: Any, use_cookie: bool) -> dict[str, Any]:
        selected, selected_use_cookie = self._selected_payload(items, urls, use_cookie)
        return self.downloader.download_selected(selected, selected_use_cookie, self._emit)

    def _selected_payload(self, items: Any, urls: Any, use_cookie: bool) -> tuple[list[Any], bool]:
        if isinstance(urls, bool):
            use_cookie = urls
            urls = None
        if isinstance(items, dict):
            use_cookie = bool(items.get("use_cookie", use_cookie))
            urls = items.get("urls", urls)
            items = items.get("items") or items.get("selected") or []
        selected: list[Any] = []
        if isinstance(items, list):
            selected.extend(items)
        elif items:
            selected.append(items)
        if isinstance(urls, list):
            selected.extend(urls)
        elif urls:
            selected.append(urls)
        return selected, use_cookie

    @staticmethod
    def _cookie_platform(platform: str | None) -> str:
        value = (platform or "").strip().lower()
        if value not in SUPPORTED_COOKIE_PLATFORMS:
            raise ValueError(f"Unsupported cookie platform: {platform}")
        return value

    def _emit(self, payload: dict[str, Any]) -> None:
        if not self.window:
            return
        script = f"window.StudioEvents && window.StudioEvents.progress({json.dumps(payload, ensure_ascii=False)})"
        try:
            self.window.evaluate_js(script)
        except Exception:
            pass

    def _call(self, fn):
        try:
            return self._ok(fn())
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc),
                "traceback": traceback.format_exc(limit=8),
            }

    @staticmethod
    def _ok(data: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": data}
