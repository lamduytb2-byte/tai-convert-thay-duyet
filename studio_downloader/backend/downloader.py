from __future__ import annotations

import re
import asyncio
import json
import time
import uuid
import shutil
import html as html_lib
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from .config import AppSettings
from .douyin_client import DouyinWebClient
from .utils import detect_platform, is_profile_url, normalize_crawl_mode, now_id, safe_name, write_json

Progress = Callable[[dict[str, Any]], None]


class DownloadError(RuntimeError):
    pass


class VideoDownloader:
    DEFAULT_CONNECT_TIMEOUT = 10
    DEFAULT_READ_TIMEOUT = 30
    AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".opus", ".wav", ".ogg"}

    def __init__(self, settings: AppSettings):
        self.settings = settings
        self._session = requests.Session()
        adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12, max_retries=0)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)

    def _platform_request_url(self, url: str, platform: str, use_cookie: bool) -> str:
        if platform == "rednote":
            return self._rednote_request_url(url, use_cookie)
        return url

    def _rednote_request_url(self, url: str, use_cookie: bool) -> str:
        preferred_host = self._rednote_cookie_host(use_cookie)
        if not preferred_host:
            return url
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host not in {"www.xiaohongshu.com", "xiaohongshu.com", "www.rednote.com", "rednote.com"}:
            return url
        if host == preferred_host:
            return url
        return urlunparse(parsed._replace(netloc=preferred_host))

    def _rednote_cookie_host(self, use_cookie: bool) -> str | None:
        if not use_cookie:
            return None
        cookie_file = self.settings.cookies_for("rednote")
        if not cookie_file or not cookie_file.exists():
            return None
        domains = self._read_cookie_domains(cookie_file)
        if any("rednote.com" in domain.lstrip(".") for domain in domains):
            return "www.rednote.com"
        if any("xiaohongshu.com" in domain.lstrip(".") for domain in domains):
            return "www.xiaohongshu.com"
        return None

    def inspect(self, url: str, use_cookie: bool = False) -> dict[str, Any]:
        platform = detect_platform(url)
        request_url = self._platform_request_url(url, platform, use_cookie)
        if platform == "douyin":
            try:
                return self._inspect_yt_dlp(request_url, platform, use_cookie)
            except Exception as exc:
                fallback = self._inspect_douyin_api(request_url, use_cookie)
                fallback["warning"] = f"Douyin signed API fallback used after yt-dlp: {exc}"
                return fallback
        if platform == "rednote":
            try:
                return self._inspect_yt_dlp(request_url, platform, use_cookie)
            except Exception as exc:
                fallback = self._inspect_rednote_page(request_url, use_cookie)
                warnings = [f"yt-dlp fallback used after: {exc}"]
                cookie_scope_warning = self._cookie_scope_warning(platform, request_url, use_cookie)
                if cookie_scope_warning:
                    warnings.append(cookie_scope_warning)
                fallback["warning"] = " ".join(warnings)
                return fallback
        return self._inspect_yt_dlp(request_url, platform, use_cookie)

    def download(self, url: str, use_cookie: bool = False, progress: Progress | None = None) -> dict[str, Any]:
        platform = detect_platform(url)
        request_url = self._platform_request_url(url, platform, use_cookie)
        profile = is_profile_url(platform, request_url)
        if profile:
            return self.crawl(request_url, use_cookie=use_cookie, limit=24, progress=progress, mode="profile")
        try:
            return self._download_yt_dlp(request_url, platform, use_cookie, progress)
        except Exception as exc:
            if platform == "douyin":
                return self._download_douyin_api(request_url, use_cookie, progress, str(exc))
            if platform == "rednote":
                return self._download_rednote_page(request_url, use_cookie, progress, str(exc))
            raise

    def download_selected(
        self,
        items_or_urls: list[Any],
        use_cookie: bool = False,
        progress: Progress | None = None,
    ) -> dict[str, Any]:
        selected = self._selected_urls(items_or_urls)
        if not selected:
            raise DownloadError("No downloadable URLs were provided.")

        total = len(selected)
        if total == 1:
            return self._download_selected_sequential(selected, use_cookie, progress)

        results_by_index: dict[int, dict[str, Any]] = {}
        errors_by_index: dict[int, dict[str, Any]] = {}
        max_workers = min(3, total)

        def run_one(idx: int, selected_item: dict[str, Any]) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None]:
            url = selected_item["url"]
            if progress:
                progress({"stage": "item", "message": f"Downloading {idx}/{total}", "index": idx, "total": total, "url": url})
            try:
                result = self.download(url, use_cookie=use_cookie, progress=progress)
                return idx, result | {"source_url": url, "selection_index": idx, "selection": selected_item.get("item")}, None
            except Exception as exc:
                if progress:
                    progress({"stage": "error", "message": str(exc), "index": idx, "total": total, "url": url})
                return idx, None, {"url": url, "index": idx, "error": str(exc), "selection": selected_item.get("item")}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(run_one, idx, selected_item): idx
                for idx, selected_item in enumerate(selected, start=1)
            }
            for future in as_completed(futures):
                idx, result, error = future.result()
                if result:
                    results_by_index[idx] = result
                if error:
                    errors_by_index[idx] = error

        results = [results_by_index[index] for index in sorted(results_by_index)]
        errors = [errors_by_index[index] for index in sorted(errors_by_index)]

        if not results:
            first_error = errors[0]["error"] if errors else "unknown error"
            raise DownloadError(f"Selected downloads failed: {first_error}")
        if progress:
            progress({"stage": "done", "message": f"Downloaded {len(results)}/{total} selected items"})
        return {
            "kind": "selected_download",
            "count": total,
            "success_count": len(results),
            "error_count": len(errors),
            "results": results,
            "errors": errors,
        }

    def _download_selected_sequential(
        self,
        selected: list[dict[str, Any]],
        use_cookie: bool,
        progress: Progress | None = None,
    ) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        total = len(selected)
        for idx, selected_item in enumerate(selected, start=1):
            url = selected_item["url"]
            if progress:
                progress({"stage": "item", "message": f"Downloading {idx}/{total}", "index": idx, "total": total, "url": url})
            try:
                result = self.download(url, use_cookie=use_cookie, progress=progress)
                results.append(result | {"source_url": url, "selection_index": idx, "selection": selected_item.get("item")})
            except Exception as exc:
                errors.append({"url": url, "index": idx, "error": str(exc), "selection": selected_item.get("item")})
                if progress:
                    progress({"stage": "error", "message": str(exc), "index": idx, "total": total, "url": url})

        if not results:
            first_error = errors[0]["error"] if errors else "unknown error"
            raise DownloadError(f"Selected downloads failed: {first_error}")
        if progress:
            progress({"stage": "done", "message": f"Downloaded {len(results)}/{total} selected items"})
        return {
            "kind": "selected_download",
            "count": total,
            "success_count": len(results),
            "error_count": len(errors),
            "results": results,
            "errors": errors,
        }

    def crawl(
        self,
        url: str,
        use_cookie: bool = False,
        limit: int = 24,
        progress: Progress | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        platform = detect_platform(url)
        request_url = self._platform_request_url(url, platform, use_cookie)
        limit = max(1, min(int(limit), 200))
        crawl_mode = normalize_crawl_mode(platform, request_url, mode)
        if progress:
            progress({"stage": "metadata", "message": f"Extracting {crawl_mode} metadata", "limit": limit})
        info: dict[str, Any] = {}
        entries: list[dict[str, Any]] = []
        extractor_error: str | None = None
        try:
            extract_flat: bool | str = False if platform == "youtube" else True
            info = self._extract_yt_dlp(
                request_url,
                platform,
                use_cookie,
                extract_flat=extract_flat,
                ignore_errors=True,
                playlistend=limit,
            )
            entries = self._flatten_entries(info.get("entries") or [])
        except Exception as exc:
            extractor_error = str(exc)
        normalized = []
        for item in entries:
            normalized_item = self._normalize_info(item, platform, base_url=request_url)
            if self._has_usable_item_metadata(normalized_item):
                normalized = self._merge_crawl_items(normalized, [normalized_item], limit)
            if len(normalized) >= limit:
                break
        fallback_kind: str | None = None
        if len(normalized) < limit:
            api_items = self._crawl_platform_api(request_url, platform, use_cookie, limit)
            if api_items:
                normalized = self._merge_crawl_items(normalized, api_items, limit)
                fallback_kind = "browser" if platform == "facebook" else "platform-api"
                if progress:
                    progress({"stage": "metadata", "message": f"Found {len(normalized)}/{limit} items"})
        if len(normalized) < limit:
            html_items = self._crawl_embedded_links(url, platform, use_cookie, limit)
            if html_items:
                normalized = self._merge_crawl_items(normalized, html_items, limit)
                fallback_kind = f"{fallback_kind}+html" if fallback_kind else "html"
                if progress:
                    progress({"stage": "metadata", "message": f"Found {len(normalized)}/{limit} items"})
        if not normalized:
            raise DownloadError(
                f"No videos were found for this {crawl_mode}. The platform may be blocking access, "
                "the account may be private, the network/DNS may have failed, or fresh cookies may be required."
                + (f" Extractor error: {extractor_error}" if extractor_error else "")
            )
        shortfall = len(normalized) < limit
        missing_download_urls = bool(normalized) and not any(item.get("download_url") or item.get("webpage_url") for item in normalized)
        warnings: list[str] = []
        if shortfall:
            warnings.append(
                f"Only found {len(normalized)}/{limit} items. The profile may have fewer public videos, "
                "or the platform stopped returning more items after scrolling/pagination."
            )
        if missing_download_urls:
            warnings.append(
                "Found metadata items, but none expose a downloadable URL. Import a fresh logged-in cookie and retry."
            )
        cookie_scope_warning = self._cookie_scope_warning(platform, url, use_cookie)
        if cookie_scope_warning:
            warnings.append(cookie_scope_warning)
        payload = {
            "kind": "trend" if crawl_mode == "trend" else "profile",
            "mode": crawl_mode,
            "platform": platform,
            "url": url,
            "limit": limit,
            "count": len(normalized),
            "partial": shortfall,
            "warning": " ".join(warnings) if warnings else None,
            "items": normalized,
            "source": {
                "id": info.get("id"),
                "title": info.get("title"),
                "uploader": info.get("uploader"),
                "extractor": info.get("extractor"),
                "playlist_count": info.get("playlist_count"),
                "cookie_fallback": bool(info.get("_studio_cookie_fallback")),
                "fallback": fallback_kind,
                "extractor_error": extractor_error,
                "partial": shortfall,
            },
        }
        out = self.settings.output_dir / "metadata" / f"{platform}-crawl-{now_id()}.json"
        write_json(out, payload | {"debug": self._raw_summary(info)})
        if progress:
            progress({"stage": "done", "message": f"Crawled {len(normalized)} items", "metadata": str(out)})
        return payload | {"metadata_path": str(out)}

    @staticmethod
    def _item_identity(item: dict[str, Any]) -> str | None:
        platform = str(item.get("platform") or "")
        item_id = str(item.get("id") or item.get("selection_id") or "").strip()
        if item_id:
            return f"{platform}:id:{item_id}"
        for key in ("webpage_url", "download_url", "url"):
            value = str(item.get(key) or "").strip()
            if value:
                return f"{platform}:url:{value.rstrip('/')}"
        title = str(item.get("title") or "").strip()
        return f"{platform}:title:{title}" if title else None

    @classmethod
    def _merge_crawl_items(
        cls,
        existing: list[dict[str, Any]],
        incoming: list[dict[str, Any]],
        limit: int,
    ) -> list[dict[str, Any]]:
        merged = list(existing)
        index: dict[str, int] = {}
        for position, item in enumerate(merged):
            identity = cls._item_identity(item)
            if identity:
                index[identity] = position

        for item in incoming:
            if not cls._has_usable_item_metadata(item):
                continue
            identity = cls._item_identity(item)
            if identity and identity in index:
                merged[index[identity]] = cls._merge_richer_item(merged[index[identity]], item)
                continue
            if identity:
                index[identity] = len(merged)
            merged.append(item)
            if len(merged) >= limit:
                break
        return merged[:limit]

    def _yt_opts(
        self,
        platform: str,
        use_cookie: bool,
        progress: Progress | None = None,
        extract_flat: bool | str = False,
        ignore_errors: bool = False,
        playlistend: int | None = None,
    ) -> dict[str, Any]:
        def hook(data: dict[str, Any]) -> None:
            if progress:
                progress(
                    {
                        "stage": data.get("status", "download"),
                        "downloaded": data.get("downloaded_bytes"),
                        "total": data.get("total_bytes") or data.get("total_bytes_estimate"),
                        "speed": data.get("speed"),
                        "filename": data.get("filename"),
                    }
                )

        opts: dict[str, Any] = {
            "quiet": True,
            "noprogress": True,
            "no_warnings": False,
            "noplaylist": False,
            "ignoreerrors": ignore_errors,
            "extract_flat": extract_flat,
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 20,
            "concurrent_fragment_downloads": 4,
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            },
            "progress_hooks": [hook],
        }
        if playlistend:
            opts["playlistend"] = max(1, int(playlistend))
        if platform == "youtube":
            node_path = shutil.which("node")
            if node_path:
                opts["js_runtimes"] = {"node": {"path": node_path}}
                opts["remote_components"] = ["ejs:github"]
        cookie_file = self.settings.cookies_for(platform)
        if use_cookie and cookie_file:
            opts["cookiefile"] = str(self._yt_dlp_cookie_copy(platform, cookie_file))
        try:
            import imageio_ffmpeg

            opts["ffmpeg_location"] = str(imageio_ffmpeg.get_ffmpeg_exe())
        except Exception:
            pass
        return opts

    def _yt_dlp_cookie_copy(self, platform: str, cookie_file: Path) -> Path:
        temp_dir = self.settings.data_dir / "tmp" / "cookies"
        temp_dir.mkdir(parents=True, exist_ok=True)
        target = temp_dir / f"{platform}-{uuid.uuid4().hex}.txt"
        text = cookie_file.read_text(encoding="utf-8-sig", errors="ignore")
        target.write_text(text, encoding="utf-8")
        return target

    def _inspect_yt_dlp(
        self,
        url: str,
        platform: str,
        use_cookie: bool,
        extract_flat: bool | str = False,
    ) -> dict[str, Any]:
        try:
            import yt_dlp
        except ImportError as exc:
            raise DownloadError("Missing dependency: pip install yt-dlp") from exc

        info = self._extract_yt_dlp(url, platform, use_cookie, extract_flat=extract_flat)
        if not info:
            raise DownloadError("yt-dlp returned no metadata for this URL.")
        return self._normalize_info(info or {}, platform) | {"debug": self._raw_summary(info)}

    def _extract_yt_dlp(
        self,
        url: str,
        platform: str,
        use_cookie: bool,
        extract_flat: bool | str = False,
        ignore_errors: bool = False,
        playlistend: int | None = None,
    ) -> dict[str, Any]:
        try:
            import yt_dlp
        except ImportError as exc:
            raise DownloadError("Missing dependency: pip install yt-dlp") from exc

        attempts = [use_cookie]
        if not use_cookie and self.settings.cookies_for(platform):
            attempts.append(True)

        last_error: Exception | None = None
        for cookie_enabled in attempts:
            opts = self._yt_opts(
                platform,
                cookie_enabled,
                extract_flat=extract_flat,
                ignore_errors=ignore_errors,
                playlistend=playlistend,
            )
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                if info:
                    if cookie_enabled and not use_cookie:
                        info["_studio_cookie_fallback"] = True
                    return info
            except Exception as exc:
                last_error = exc

        if last_error:
            suffix = " Cookie fallback was tried." if len(attempts) > 1 else ""
            raise DownloadError(f"yt-dlp extraction failed for {platform}.{suffix} {last_error}") from last_error
        return {}

    def _download_yt_dlp(
        self,
        url: str,
        platform: str,
        use_cookie: bool,
        progress: Progress | None,
    ) -> dict[str, Any]:
        try:
            import yt_dlp
        except ImportError as exc:
            raise DownloadError("Missing dependency: pip install yt-dlp") from exc

        base = self.settings.output_dir / "downloads" / platform
        base.mkdir(parents=True, exist_ok=True)
        attempts = [use_cookie]
        if not use_cookie and self.settings.cookies_for(platform):
            attempts.append(True)

        last_error: Exception | None = None
        audio_only_error: Exception | None = None
        info: dict[str, Any] | None = None
        filename: Path | None = None
        for cookie_enabled in attempts:
            opts = self._yt_opts(platform, cookie_enabled, progress=progress)
            opts.update(
                {
                    "format": "bv*+ba/best",
                    "merge_output_format": "mp4",
                    "writethumbnail": True,
                    "writeinfojson": True,
                    "outtmpl": str(base / "%(uploader|unknown)s_%(id)s_%(title).80B.%(ext)s"),
                }
            )
            if progress:
                progress({"stage": "metadata", "message": "Extracting video metadata"})
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    filename = self._resolve_download_path(info or {}, ydl)
                if filename:
                    if platform == "tiktok" and self._is_audio_only_download(info or {}, filename):
                        filename = self._download_tiktok_web_fallback(
                            request_url=url,
                            yt_info=info or {},
                            audio_path=filename,
                            use_cookie=cookie_enabled,
                            progress=progress,
                            previous_error="yt-dlp returned audio-only media for this TikTok URL",
                        )
                    if info is not None and cookie_enabled and not use_cookie:
                        info["_studio_cookie_fallback"] = True
                    break
                last_error = DownloadError(
                    "Download finished but no output file was found. The platform may have blocked media access."
                )
            except Exception as exc:
                filename = None
                if "only exposed audio" in str(exc):
                    audio_only_error = exc
                last_error = exc
        if not filename:
            suffix = " Cookie fallback was tried." if len(attempts) > 1 else ""
            final_error = audio_only_error or last_error
            raise DownloadError(f"yt-dlp download failed for {platform}.{suffix} {final_error}") from final_error
        normalized = self._normalize_info(info or {}, platform)
        normalized["download_path"] = str(filename)
        if progress:
            progress({"stage": "done", "message": "Download finished", "path": normalized["download_path"]})
        return normalized | {"debug": self._raw_summary(info)}

    @staticmethod
    def _is_audio_only_download(info: dict[str, Any], filename: Path) -> bool:
        if filename.suffix.lower() in VideoDownloader.AUDIO_EXTENSIONS:
            return True
        requested = info.get("requested_downloads") or []
        if requested:
            return all(str(item.get("vcodec") or "none").lower() in {"", "none"} for item in requested)
        vcodec = str(info.get("vcodec") or "").lower()
        return bool(vcodec) and vcodec in {"none", "audio only"}

    def _download_tiktok_web_fallback(
        self,
        request_url: str,
        yt_info: dict[str, Any],
        audio_path: Path,
        use_cookie: bool,
        progress: Progress | None,
        previous_error: str,
    ) -> Path:
        last_fallback_error: Exception | None = None
        try:
            out = self._download_tiktok_tikwm_fallback(
                request_url=request_url,
                yt_info=yt_info,
                use_cookie=use_cookie,
                progress=progress,
            )
            self._cleanup_audio_only_download(audio_path, keep=out)
            return out
        except Exception as exc:
            last_fallback_error = exc

        try:
            info = self._inspect_tiktok_page(request_url, use_cookie)
        except Exception as exc:
            info = {}
            last_fallback_error = exc

        out: Path | None = None
        if info:
            name = safe_name(f"{info.get('uploader') or yt_info.get('uploader') or 'tiktok'}_{info.get('id') or yt_info.get('id')}_{info.get('title') or yt_info.get('title') or 'video'}")
            out = self.settings.output_dir / "downloads" / "tiktok" / f"{name}.mp4"
            out.parent.mkdir(parents=True, exist_ok=True)

            for media_url in info.get("direct_video_urls") or []:
                try:
                    if progress:
                        progress({"stage": "download", "message": "Downloading TikTok page media fallback"})
                    with self._request_get(
                        media_url,
                        "tiktok",
                        use_cookie,
                        stream=True,
                        timeout=(10, 60),
                        headers=self._headers("tiktok", use_cookie, request_url)
                        | {"Referer": request_url, "Accept": "*/*"},
                    ) as response:
                        response.raise_for_status()
                        with out.open("wb") as fh:
                            for chunk in response.iter_content(chunk_size=1024 * 512):
                                if chunk:
                                    fh.write(chunk)
                    if out.exists() and out.stat().st_size > 0:
                        self._cleanup_audio_only_download(audio_path, keep=out)
                        return out
                except Exception as exc:
                    last_fallback_error = exc
                    if out and out.exists() and out.stat().st_size == 0:
                        out.unlink(missing_ok=True)

        self._cleanup_audio_only_download(audio_path)
        detail = f" Last fallback error: {last_fallback_error}" if last_fallback_error else ""
        raise DownloadError(
            "TikTok only exposed audio for this URL; no real video stream was available. "
            "The app will not create a fake MP4 from thumbnail + audio. "
            f"{previous_error}{detail}"
        )

    @staticmethod
    def _cleanup_audio_only_download(audio_path: Path, keep: Path | None = None) -> None:
        keep_path = keep.resolve() if keep else None
        for candidate in audio_path.parent.glob(f"{audio_path.stem}.*"):
            if keep_path and candidate.resolve() == keep_path:
                continue
            if candidate.suffix.lower() in VideoDownloader.AUDIO_EXTENSIONS | {".mp4", ".image", ".jpg", ".jpeg", ".png", ".webp", ".json"}:
                candidate.unlink(missing_ok=True)

    def _download_tiktok_tikwm_fallback(
        self,
        request_url: str,
        yt_info: dict[str, Any],
        use_cookie: bool,
        progress: Progress | None,
    ) -> Path:
        data = self._fetch_tikwm_payload(request_url)
        video_url = self._pick_tikwm_video_url(data)
        if not video_url:
            raise DownloadError("Tikwm fallback did not return an MP4 video URL.")

        video_id = str(data.get("id") or yt_info.get("id") or self._tiktok_video_id(request_url) or "tiktok")
        title = str(data.get("title") or yt_info.get("title") or "video")
        author = data.get("author")
        if isinstance(author, dict):
            author_name = author.get("unique_id") or author.get("nickname") or author.get("id")
        else:
            author_name = author
        uploader = str(author_name or data.get("author_name") or yt_info.get("uploader") or self._tiktok_username(request_url) or "tiktok")
        yt_info.setdefault("id", video_id)
        if title and title != "video":
            yt_info["title"] = title
        if data.get("cover") and not yt_info.get("thumbnail"):
            yt_info["thumbnail"] = data.get("cover")
        yt_info["_studio_tikwm_fallback"] = True

        name = safe_name(f"{uploader}_{video_id}_{title}")
        out = self.settings.output_dir / "downloads" / "tiktok" / f"{name}.mp4"
        part = out.with_name(out.name + ".part")
        out.parent.mkdir(parents=True, exist_ok=True)
        part.unlink(missing_ok=True)

        if progress:
            progress({"stage": "download", "message": "Downloading TikTok Shop MP4 via Tikwm"})
        try:
            with self._request_get(
                video_url,
                "tiktok",
                False,
                stream=True,
                timeout=(10, 90),
                headers=self._headers("tiktok", False, video_url)
                | {"Referer": "https://www.tiktok.com/", "Accept": "*/*"},
            ) as response:
                response.raise_for_status()
                content_type = str(response.headers.get("content-type") or "").lower()
                if "text/html" in content_type or "application/json" in content_type or content_type.startswith("image/"):
                    raise DownloadError(f"Tikwm media URL returned non-video content-type: {content_type or 'unknown'}")
                with part.open("wb") as fh:
                    for chunk in response.iter_content(chunk_size=1024 * 512):
                        if chunk:
                            fh.write(chunk)
            if not part.exists() or part.stat().st_size == 0:
                raise DownloadError("Tikwm fallback download produced no media bytes.")
            part.replace(out)
            return out
        finally:
            if part.exists():
                part.unlink(missing_ok=True)

    def _fetch_tikwm_payload(self, url: str) -> dict[str, Any]:
        endpoints = ("https://www.tikwm.com/api/", "https://tikwm.com/api/")
        last_error = ""
        for endpoint in endpoints:
            try:
                response = self._session.post(
                    endpoint,
                    data={"url": url, "hd": "1"},
                    headers={"User-Agent": self._headers("tiktok", False).get("User-Agent", "Mozilla/5.0")},
                    timeout=(self.DEFAULT_CONNECT_TIMEOUT, self.DEFAULT_READ_TIMEOUT),
                    allow_redirects=True,
                )
                response.raise_for_status()
                payload = response.json()
                data = payload.get("data") if isinstance(payload, dict) else None
                code = payload.get("code") if isinstance(payload, dict) else None
                try:
                    ok_code = int(code) == 0
                except Exception:
                    ok_code = str(code).lower() in {"0", "ok", "success"}
                if isinstance(data, dict) and ok_code:
                    return data
                last_error = str(payload.get("msg") if isinstance(payload, dict) else payload)
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
        raise DownloadError(f"Tikwm fallback could not fetch TikTok metadata: {last_error}")

    @staticmethod
    def _pick_tikwm_video_url(data: dict[str, Any]) -> str:
        for key in ("hdplay", "play", "wmplay"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return VideoDownloader._absolute_tikwm_url(value)
        video = data.get("video") if isinstance(data.get("video"), dict) else {}
        for key in ("play_addr", "download_addr", "play", "url"):
            value = video.get(key)
            if isinstance(value, str) and value.strip():
                return VideoDownloader._absolute_tikwm_url(value)
        return ""

    @staticmethod
    def _absolute_tikwm_url(value: str) -> str:
        value = value.strip()
        if value.startswith("//"):
            return "https:" + value
        if value.startswith("/"):
            return "https://www.tikwm.com" + value
        return value

    def _inspect_tiktok_page(self, url: str, use_cookie: bool) -> dict[str, Any]:
        html = self._fetch_page(url, "tiktok", use_cookie)
        soup = BeautifulSoup(html, "html.parser")
        item = self._tiktok_item_from_html(soup)
        if not item:
            raise DownloadError("TikTok page fallback could not find embedded item metadata.")
        video = item.get("video") or {}
        author = item.get("author") or {}
        urls = self._tiktok_video_urls(video)
        thumbnail = (
            video.get("originCover")
            or video.get("cover")
            or video.get("dynamicCover")
            or self._meta_content(soup, "og:image")
        )
        return {
            "kind": "video",
            "platform": "tiktok",
            "id": item.get("id"),
            "title": item.get("desc") or self._meta_content(soup, "og:title"),
            "description": item.get("desc"),
            "uploader": author.get("uniqueId") or author.get("nickname"),
            "duration": video.get("duration"),
            "thumbnail": thumbnail,
            "webpage_url": url,
            "download_url": url,
            "direct_video_urls": urls,
        }

    @staticmethod
    def _tiktok_item_from_html(soup: BeautifulSoup) -> dict[str, Any] | None:
        script = soup.find("script", id="__UNIVERSAL_DATA_FOR_REHYDRATION__")
        if not script:
            script = soup.find("script", id="SIGI_STATE")
        if not script:
            return None
        try:
            data = json.loads(script.string or script.get_text() or "{}")
        except Exception:
            return None

        def walk(value: Any) -> dict[str, Any] | None:
            if isinstance(value, dict):
                item = value.get("itemStruct")
                if isinstance(item, dict) and item.get("video"):
                    return item
                if value.get("id") and value.get("video"):
                    return value
                for child in value.values():
                    found = walk(child)
                    if found:
                        return found
            elif isinstance(value, list):
                for child in value:
                    found = walk(child)
                    if found:
                        return found
            return None

        return walk(data)

    @staticmethod
    def _tiktok_video_urls(video: dict[str, Any]) -> list[str]:
        urls: list[str] = []

        def add(value: Any) -> None:
            if isinstance(value, str):
                cleaned = value.replace("\\u002F", "/").replace("\\/", "/")
                if cleaned.startswith(("http://", "https://")) and cleaned not in urls:
                    urls.append(cleaned)
            elif isinstance(value, list):
                for item in value:
                    add(item)
            elif isinstance(value, dict):
                for key in ("UrlList", "urlList", "urls", "url", "playAddr", "downloadAddr"):
                    add(value.get(key))

        for key in ("playAddr", "downloadAddr"):
            add(video.get(key))
        bitrate_items = video.get("bitrateInfo")
        if isinstance(bitrate_items, list):
            for item in bitrate_items:
                add(item)
        return urls

    def _douyin_client(self, use_cookie: bool) -> DouyinWebClient:
        cookie_file = self.settings.cookies_for("douyin")
        return DouyinWebClient(cookie_file if (use_cookie or cookie_file) else None)

    def _douyin_detail_for_url(self, url: str, use_cookie: bool) -> dict[str, Any]:
        aweme_id = self._douyin_aweme_id(url)
        if not aweme_id:
            raise DownloadError("Could not detect Douyin aweme_id from this URL.")
        return self._douyin_client(use_cookie).get_video_detail(aweme_id)

    def _inspect_douyin_api(self, url: str, use_cookie: bool) -> dict[str, Any]:
        detail = self._douyin_detail_for_url(url, use_cookie)
        return self._normalize_douyin_aweme(detail)

    def _download_douyin_api(
        self,
        url: str,
        use_cookie: bool,
        progress: Progress | None,
        previous_error: str,
    ) -> dict[str, Any]:
        client = self._douyin_client(use_cookie)
        aweme_id = self._douyin_aweme_id(url)
        if not aweme_id:
            raise DownloadError("Could not detect Douyin aweme_id from this URL.")
        detail = client.get_video_detail(aweme_id)
        info = self._normalize_douyin_aweme(detail)
        candidates = self._douyin_media_candidates(detail)
        if not candidates:
            raise DownloadError(f"Douyin signed API found metadata but no media URL. Original error: {previous_error}")

        name = safe_name(f"{info.get('uploader') or 'douyin'}_{info.get('id')}_{info.get('title') or 'video'}")
        out = self.settings.output_dir / "downloads" / "douyin" / f"{name}.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        if progress:
            progress({"stage": "download", "message": "Downloading Douyin signed media"})

        last_error: str | None = None
        for media_url in candidates:
            try:
                response = client.request_media(media_url, stream=True, timeout=90)
                if response.status_code >= 400:
                    last_error = f"media status={response.status_code}"
                    continue
                with out.open("wb") as fh:
                    for chunk in response.iter_content(chunk_size=1024 * 512):
                        if chunk:
                            fh.write(chunk)
                if out.exists() and out.stat().st_size > 0:
                    if progress:
                        progress({"stage": "done", "message": "Download finished", "path": str(out)})
                    return info | {
                        "download_path": str(out),
                        "warning": f"Douyin signed API fallback used after yt-dlp: {previous_error}",
                    }
                last_error = "media response produced no bytes"
            except Exception as exc:
                last_error = str(exc)

        raise DownloadError(f"Douyin media download failed after signed API metadata. {last_error or previous_error}")

    def _inspect_rednote_page(self, url: str, use_cookie: bool) -> dict[str, Any]:
        html = self._fetch_page(url, "rednote", use_cookie)
        soup = BeautifulSoup(html, "html.parser")
        page_title = soup.title.string.strip() if soup.title and soup.title.string else None
        title = self._meta_content(soup, "og:title") or page_title or "Rednote"
        desc = self._meta_content(soup, "description") or self._meta_content(soup, "og:description")
        thumbnail = (
            self._meta_content(soup, "og:image")
            or self._meta_content(soup, "twitter:image")
            or self._meta_content(soup, "image")
        )
        video_url = self._find_rednote_video_url(html)
        return {
            "kind": "video",
            "platform": "rednote",
            "id": safe_name(url.split("?")[0].rstrip("/").split("/")[-1], "rednote"),
            "title": title,
            "description": desc,
            "thumbnail": thumbnail,
            "webpage_url": url,
            "download_url": url,
            "direct_video_url": video_url,
        }

    def _download_rednote_page(
        self,
        url: str,
        use_cookie: bool,
        progress: Progress | None,
        previous_error: str,
    ) -> dict[str, Any]:
        info = self._inspect_rednote_page(url, use_cookie)
        video_url = info.get("direct_video_url")
        if not video_url:
            cookie_scope_warning = self._cookie_scope_warning("rednote", url, use_cookie)
            cookie_detail = f" {cookie_scope_warning}" if cookie_scope_warning else ""
            raise DownloadError(
                "Rednote download blocked. yt-dlp failed and no direct video URL was found. "
                f"{cookie_detail} Original error: {previous_error}"
            )
        out = self.settings.output_dir / "downloads" / "rednote" / f"{info['id']}-{now_id()}.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        if progress:
            progress({"stage": "download", "message": "Downloading Rednote direct media"})
        with self._request_get(video_url, "rednote", use_cookie, stream=True, timeout=(10, 45)) as r:
            r.raise_for_status()
            with out.open("wb") as fh:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        fh.write(chunk)
        if not out.exists() or out.stat().st_size == 0:
            raise DownloadError("Rednote fallback download produced no media bytes.")
        return info | {"download_path": str(out), "warning": f"yt-dlp fallback used after: {previous_error}"}

    def _fetch_page(self, url: str, platform: str, use_cookie: bool) -> str:
        response = self._request_get(url, platform, use_cookie)
        if response.status_code >= 400 and platform == "facebook" and "/reels" in url:
            alt_url = url.rstrip("/").removesuffix("/reels") + "?sk=reels"
            response = self._request_get(alt_url, platform, use_cookie)
        try:
            response.raise_for_status()
        except Exception as exc:
            raise DownloadError(f"{platform} page request failed status={response.status_code} url={response.url}") from exc
        return response.text

    def _request_get(
        self,
        url: str,
        platform: str,
        use_cookie: bool,
        *,
        timeout: int | float | tuple[int | float, int | float] | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        kwargs.setdefault("headers", self._headers(platform, use_cookie, url))
        kwargs.setdefault("timeout", timeout or (self.DEFAULT_CONNECT_TIMEOUT, self.DEFAULT_READ_TIMEOUT))
        return self._session.get(url, **kwargs)

    def _headers(self, platform: str, use_cookie: bool, url: str | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept-Language": "vi,en-US;q=0.9,en;q=0.8,zh-CN;q=0.7",
        }
        cookie_file = self.settings.cookies_for(platform)
        if use_cookie and cookie_file:
            cookies = self._read_cookie_header(cookie_file, url)
            if cookies:
                headers["Cookie"] = cookies
        return headers

    @staticmethod
    def _find_rednote_video_url(html: str) -> str | None:
        patterns = [
            r'https?:\\?/\\?/[^"\']+\.(?:mp4|m3u8)[^"\']*',
            r'"masterUrl"\s*:\s*"([^"]+)"',
            r'"backupUrls"\s*:\s*\[\s*"([^"]+)"',
        ]
        for pattern in patterns:
            match = re.search(pattern, html)
            if match:
                value = match.group(1) if match.groups() else match.group(0)
                return value.replace("\\u002F", "/").replace("\\/", "/")
        return None

    @staticmethod
    def _meta_content(soup: BeautifulSoup, name: str) -> str | None:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        value = tag.get("content") if tag else None
        return value.strip() if value else None

    @staticmethod
    def _read_cookie_header(cookie_file: Path, url: str | None = None) -> str:
        cookies: list[str] = []
        host = (urlparse(url).hostname or "").lower() if url else ""
        for record in VideoDownloader._read_cookie_records(cookie_file):
            domain = str(record.get("domain") or "").lower()
            if host and domain and not VideoDownloader._cookie_domain_matches(domain, host):
                continue
            cookies.append(f"{record['name']}={record['value']}")
        return "; ".join(cookies)

    @staticmethod
    def _read_cookie_dict(cookie_file: Path) -> dict[str, str]:
        return {str(record["name"]): str(record["value"]) for record in VideoDownloader._read_cookie_records(cookie_file)}

    @staticmethod
    def _read_cookie_domains(cookie_file: Path) -> set[str]:
        return {str(record.get("domain") or "").lower() for record in VideoDownloader._read_cookie_records(cookie_file) if record.get("domain")}

    @staticmethod
    def _read_cookie_records(cookie_file: Path) -> list[dict[str, str]]:
        records: list[dict[str, str]] = []
        for line in cookie_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("#HttpOnly_"):
                line = line.removeprefix("#HttpOnly_")
            elif line.startswith("#"):
                continue
            if "\t" in line:
                parts = line.split("\t")
                if len(parts) >= 7 and parts[5] and parts[6]:
                    records.append({"domain": parts[0].lower(), "name": parts[5], "value": parts[6]})
            elif "=" in line and not line.lower().startswith(("http", "cookie:")):
                key, value = line.rstrip(";").split("=", 1)
                if key.strip() and value.strip():
                    records.append({"domain": "", "name": key.strip(), "value": value.strip()})
        return records

    @staticmethod
    def _cookie_domain_matches(domain: str, host: str) -> bool:
        cookie_domain = domain.lstrip(".").lower()
        normalized_host = host.lower()
        return normalized_host == cookie_domain or normalized_host.endswith(f".{cookie_domain}")

    def _cookie_scope_warning(self, platform: str, url: str, use_cookie: bool) -> str | None:
        if not use_cookie:
            return None
        cookie_file = self.settings.cookies_for(platform)
        host = (urlparse(url).hostname or "").lower()
        if not cookie_file or not cookie_file.exists() or not host:
            return None
        domains = sorted(domain for domain in self._read_cookie_domains(cookie_file) if domain)
        if not domains or any(self._cookie_domain_matches(domain, host) for domain in domains):
            return None
        domain_preview = ", ".join(domains[:4])
        suffix = "..." if len(domains) > 4 else ""
        return (
            f"Cookie file chỉ áp dụng cho {domain_preview}{suffix}, không hợp lệ với {host}. "
            "Hãy export cookie từ đúng domain của URL đầu vào rồi thử lại."
        )

    @staticmethod
    def _flatten_entries(entries: list[Any]) -> list[dict[str, Any]]:
        flattened: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            child_entries = entry.get("entries")
            if child_entries:
                flattened.extend(VideoDownloader._flatten_entries(list(child_entries)))
                continue
            flattened.append(entry)
        return flattened

    @staticmethod
    def _has_usable_item_metadata(item: dict[str, Any]) -> bool:
        return bool(item.get("download_url") or item.get("webpage_url") or item.get("id") or item.get("title"))

    @staticmethod
    def _selected_urls(items_or_urls: list[Any]) -> list[dict[str, Any]]:
        selected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items_or_urls or []:
            source_item: Any = item
            url: str | None = None
            if isinstance(item, str):
                url = item
            elif isinstance(item, dict):
                url = (
                    item.get("download_url")
                    or item.get("webpage_url")
                    or item.get("url")
                    or item.get("direct_video_url")
                )
            if not url:
                continue
            url = str(url).strip()
            if not url or url in seen:
                continue
            selected.append({"url": url, "item": source_item if isinstance(source_item, dict) else None})
            seen.add(url)
        return selected

    def _crawl_embedded_links(
        self,
        url: str,
        platform: str,
        use_cookie: bool,
        limit: int,
    ) -> list[dict[str, Any]]:
        try:
            html = self._fetch_page(url, platform, use_cookie)
        except Exception:
            return []

        soup = BeautifulSoup(html, "html.parser")
        page_title = soup.title.string.strip() if soup.title and soup.title.string else None
        patterns = {
            "tiktok": [
                r"https?:\\?/\\?/www\.tiktok\.com/@[^\"'\\\s]+/video/\d+",
                r"/@[^\"'\\\s]+/video/\d+",
            ],
            "douyin": [
                r"https?:\\?/\\?/www\.douyin\.com/video/\d+",
                r"/video/\d+",
            ],
            "rednote": [
                r"https?:\\?/\\?/(?:www\.)?(?:xiaohongshu|rednote)\.com/explore/[0-9a-fA-F]+[^\"'\\\s]*",
                r"/explore/[0-9a-fA-F]+[^\"'\\\s]*",
            ],
            "instagram": [
                r"https?:\\?/\\?/www\.instagram\.com/(?:reel|reels|p)/[A-Za-z0-9_-]+/?",
                r"/(?:reel|reels|p)/[A-Za-z0-9_-]+/?",
            ],
            "facebook": [
                r"https?:\\?/\\?/www\.facebook\.com/reel/\d+",
                r"/reel/\d+",
                r"https?:\\?/\\?/www\.facebook\.com/watch/\?v=\d+",
            ],
            "youtube": [
                r"https?:\\?/\\?/(?:www\.)?youtube\.com/watch\?v=[A-Za-z0-9_-]+",
                r"https?:\\?/\\?/(?:www\.)?youtube\.com/shorts/[A-Za-z0-9_-]+",
                r"https?:\\?/\\?/youtu\.be/[A-Za-z0-9_-]+",
                r"/watch\?v=[A-Za-z0-9_-]+",
                r"/shorts/[A-Za-z0-9_-]+",
            ],
        }
        found: list[str] = []
        for pattern in patterns.get(platform, []):
            for match in re.findall(pattern, html):
                cleaned = self._clean_embedded_url(match)
                absolute = urljoin(url, cleaned)
                if absolute not in found:
                    found.append(absolute)
                if len(found) >= limit:
                    break
            if len(found) >= limit:
                break

        items: list[dict[str, Any]] = []
        for idx, item_url in enumerate(found[:limit], start=1):
            item_id = item_url.rstrip("/").split("/")[-1].split("?")[0]
            items.append(
                {
                    "kind": "video",
                    "platform": platform,
                    "id": item_id,
                    "title": f"{page_title or platform} #{idx}",
                    "description": None,
                    "uploader": page_title,
                    "uploader_url": url,
                    "duration": None,
                    "view_count": None,
                    "like_count": None,
                    "comment_count": None,
                    "repost_count": None,
                    "save_count": None,
                    "timestamp": None,
                    "thumbnail": None,
                    "webpage_url": item_url,
                    "download_url": item_url,
                    "extractor": "html-fallback",
                    "availability": None,
                    "age_limit": None,
                }
            )
        return items

    def _crawl_platform_api(
        self,
        url: str,
        platform: str,
        use_cookie: bool,
        limit: int,
    ) -> list[dict[str, Any]]:
        if platform == "douyin":
            return self._crawl_douyin_profile_api(url, use_cookie, limit)
        if platform == "facebook":
            return self._crawl_facebook_profile_browser(url, use_cookie, limit)
        if platform == "instagram":
            return self._crawl_instagram_profile_api(url, use_cookie, limit)
        if platform == "rednote":
            return self._crawl_rednote_profile_page(url, use_cookie, limit)
        return []

    def _crawl_douyin_profile_api(self, url: str, use_cookie: bool, limit: int) -> list[dict[str, Any]]:
        sec_uid = self._douyin_sec_uid(url)
        if not sec_uid:
            return []
        try:
            client = self._douyin_client(use_cookie)
            details = client.get_user_posts(sec_uid, limit)
        except Exception:
            return []
        items: list[dict[str, Any]] = []
        for item in details:
            if not isinstance(item, dict):
                continue
            detail = item
            aweme_id = str(item.get("aweme_id") or "")
            if aweme_id:
                try:
                    fresh_detail = client.get_video_detail(aweme_id)
                    if isinstance(fresh_detail, dict) and fresh_detail:
                        detail = self._merge_douyin_aweme(item, fresh_detail)
                except Exception:
                    detail = item
            items.append(self._normalize_douyin_aweme(detail))
            if len(items) >= limit:
                break
        return items

    def _crawl_rednote_profile_page(self, url: str, use_cookie: bool, limit: int) -> list[dict[str, Any]]:
        try:
            html = self._fetch_page(url, "rednote", use_cookie)
            state = self._rednote_initial_state(html)
        except Exception:
            return []
        return self._rednote_items_from_state(state, url, limit)

    @staticmethod
    def _rednote_initial_state(page_html: str) -> dict[str, Any]:
        marker = "window.__INITIAL_STATE__="
        start = page_html.find(marker)
        if start < 0:
            return {}
        start += len(marker)
        end = page_html.find("</script>", start)
        if end < 0:
            return {}
        raw = page_html[start:end].strip().rstrip(";")
        raw = re.sub(r"(?<=[:\[,])undefined(?=[,}\]])", "null", raw)
        try:
            data = json.loads(raw)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _rednote_items_from_state(state: dict[str, Any], source_url: str, limit: int) -> list[dict[str, Any]]:
        user_state = state.get("user") if isinstance(state, dict) else {}
        if not isinstance(user_state, dict):
            return []
        basic = user_state.get("userPageData", {}).get("basicInfo") if isinstance(user_state.get("userPageData"), dict) else None
        if not isinstance(basic, dict):
            basic = user_state.get("basicInfo") if isinstance(user_state.get("basicInfo"), dict) else {}
        uploader = basic.get("nickname") or basic.get("redId")
        uploader_avatar = basic.get("images") or basic.get("imageb")
        note_groups = user_state.get("notes") or []
        if not isinstance(note_groups, list):
            return []

        flat_notes: list[dict[str, Any]] = []
        for group in note_groups:
            if isinstance(group, list):
                flat_notes.extend(item for item in group if isinstance(item, dict))
            elif isinstance(group, dict):
                flat_notes.append(group)

        items: list[dict[str, Any]] = []
        for index, raw in enumerate(flat_notes):
            card = raw.get("noteCard") if isinstance(raw.get("noteCard"), dict) else raw
            if not isinstance(card, dict):
                continue
            note_id = str(card.get("noteId") or raw.get("id") or "").strip()
            xsec_token = str(card.get("xsecToken") or raw.get("xsecToken") or "").strip()
            title = str(card.get("displayTitle") or card.get("title") or f"Rednote #{index + 1}").strip()
            author = card.get("user") if isinstance(card.get("user"), dict) else {}
            interact = card.get("interactInfo") if isinstance(card.get("interactInfo"), dict) else {}
            cover = card.get("cover") if isinstance(card.get("cover"), dict) else {}
            thumbnail = (
                cover.get("urlDefault")
                or cover.get("urlPre")
                or cover.get("url")
                or VideoDownloader._rednote_cover_from_info_list(cover.get("infoList"))
            )
            if isinstance(thumbnail, str):
                thumbnail = html_lib.unescape(thumbnail.replace("\\u002F", "/"))
                if thumbnail.startswith("http://"):
                    thumbnail = "https://" + thumbnail.removeprefix("http://")
            else:
                thumbnail = None
            item_url = None
            if note_id:
                item_url = f"{VideoDownloader._rednote_origin(source_url)}/explore/{note_id}"
                if xsec_token:
                    item_url += f"?xsec_token={xsec_token}&xsec_source=pc_user"
            blocked_reason = None if note_id else "Rednote did not expose note_id. A fresh logged-in cookie is required for download URLs."
            items.append(
                {
                    "kind": "video" if card.get("type") == "video" else "post",
                    "platform": "rednote",
                    "id": note_id or f"rednote-card-{index + 1}",
                    "selection_id": note_id or f"rednote-card-{index + 1}",
                    "title": title,
                    "description": None,
                    "uploader": author.get("nickname") or author.get("nickName") or uploader,
                    "uploader_url": source_url,
                    "duration": None,
                    "view_count": None,
                    "like_count": VideoDownloader._parse_compact_count(interact.get("likedCount")),
                    "comment_count": None,
                    "repost_count": None,
                    "save_count": None,
                    "timestamp": None,
                    "thumbnail": thumbnail or uploader_avatar,
                    "webpage_url": item_url,
                    "download_url": item_url,
                    "extractor": "rednote-initial-state",
                    "availability": "needs_fresh_cookie" if blocked_reason else None,
                    "age_limit": None,
                    "blocked_reason": blocked_reason,
                    "xsec_token_present": bool(xsec_token),
                }
            )
            if len(items) >= limit:
                break
        return items

    @staticmethod
    def _rednote_cover_from_info_list(info_list: Any) -> str | None:
        if not isinstance(info_list, list):
            return None
        for item in info_list:
            if isinstance(item, dict) and item.get("url"):
                return str(item["url"])
        return None

    @staticmethod
    def _rednote_origin(source_url: str) -> str:
        host = (urlparse(source_url).hostname or "").lower()
        if host in {"www.rednote.com", "rednote.com"}:
            return "https://www.rednote.com"
        return "https://www.xiaohongshu.com"

    def _crawl_facebook_profile_browser(self, url: str, use_cookie: bool, limit: int) -> list[dict[str, Any]]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                items = asyncio.run(self._crawl_facebook_profile_browser_async(url, use_cookie, limit))
                return self._enrich_facebook_items(items, use_cookie)
            except Exception:
                return []
        try:
            loop = asyncio.new_event_loop()
            items = loop.run_until_complete(self._crawl_facebook_profile_browser_async(url, use_cookie, limit))
            return self._enrich_facebook_items(items, use_cookie)
        except Exception:
            return []
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _crawl_facebook_profile_browser_async(self, url: str, use_cookie: bool, limit: int) -> list[dict[str, Any]]:
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return []

        cookie_file = self.settings.cookies_for("facebook")
        cookies = self._read_cookie_dict(cookie_file) if use_cookie and cookie_file else {}
        targets = self._facebook_profile_targets(url)
        if not targets:
            return []

        async with async_playwright() as playwright:
            browser = None
            last_error: Exception | None = None
            for channel in ("chrome", "msedge", None):
                try:
                    options: dict[str, Any] = {"headless": True}
                    if channel:
                        options["channel"] = channel
                    browser = await playwright.chromium.launch(**options)
                    break
                except Exception as exc:
                    last_error = exc
            if browser is None:
                if last_error:
                    raise last_error
                return []

            try:
                context = await browser.new_context(
                    viewport={"width": 1280, "height": 900},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                    ),
                    locale="en-US",
                )
                if cookies:
                    await context.add_cookies(
                        [
                            {
                                "name": name,
                                "value": value,
                                "domain": ".facebook.com",
                                "path": "/",
                                "secure": True,
                                "httpOnly": name in {"datr", "fr", "xs", "sb", "ps_l", "ps_n"},
                            }
                            for name, value in cookies.items()
                            if name and value
                        ]
                    )

                page = await context.new_page()
                page.set_default_timeout(15_000)
                request_urls: list[str] = []
                graphql_items: list[dict[str, Any]] = []
                pending_response_tasks: set[asyncio.Task[Any]] = set()
                graphql_response_count = 0
                current_source = {"url": url}

                async def collect_graphql_items(response: Any) -> None:
                    nonlocal graphql_response_count
                    if "api/graphql" not in response.url:
                        return
                    try:
                        text = await response.text()
                    except Exception:
                        return
                    markers = ("aggregated_fb_shorts", "profile_reel_node", "/reel/", "permalink_url", "play_count")
                    if not any(marker in text for marker in markers):
                        return
                    parsed_items = self._facebook_items_from_graphql_text(text, current_source["url"])
                    if parsed_items:
                        graphql_response_count += 1
                        graphql_items.extend(parsed_items)

                def track_graphql_response(response: Any) -> None:
                    try:
                        task = asyncio.create_task(collect_graphql_items(response))
                    except RuntimeError:
                        return
                    pending_response_tasks.add(task)
                    task.add_done_callback(pending_response_tasks.discard)

                async def drain_graphql(timeout: float = 2.0) -> None:
                    if not pending_response_tasks:
                        return
                    try:
                        await asyncio.wait(list(pending_response_tasks), timeout=timeout)
                    except Exception:
                        pass

                page.on("request", lambda request: request_urls.append(request.url))
                page.on("response", track_graphql_response)
                collected: list[dict[str, Any]] = []
                seen: set[str] = set()
                item_index: dict[str, int] = {}
                overall_started = time.monotonic()
                overall_deadline_seconds = min(180, max(90, limit * 1.3))

                def add_items(new_items: list[dict[str, Any]]) -> int:
                    added = 0
                    for item in new_items:
                        item_id = str(item.get("id") or "")
                        if item_id and item_id in item_index:
                            collected[item_index[item_id]] = self._merge_richer_item(collected[item_index[item_id]], item)
                            continue
                        if item_id:
                            seen.add(item_id)
                            item_index[item_id] = len(collected)
                            collected.append(item)
                            added += 1
                        if len(collected) >= limit:
                            break
                    return added

                for target in targets:
                    if time.monotonic() - overall_started > overall_deadline_seconds:
                        break
                    if len(collected) >= limit:
                        break
                    current_source["url"] = target
                    request_urls.clear()
                    graphql_items.clear()
                    try:
                        await page.goto(target, wait_until="domcontentloaded", timeout=45_000)
                        await self._facebook_wait_for_reels(page)
                        await drain_graphql(3.0)
                    except Exception:
                        continue
                    title = await page.title()
                    initial_payloads = await self._facebook_link_payloads(page)
                    add_items(self._facebook_items_from_browser_links(initial_payloads, request_urls, target, title))
                    if len(collected) < limit:
                        try:
                            html = await page.content()
                            paginated = await self._facebook_reels_graphql_pages(
                                page,
                                html,
                                target,
                                max(0, limit - len(collected)),
                            )
                            add_items(paginated)
                        except Exception:
                            pass
                    if len(collected) >= limit:
                        break
                    stale_rounds = 0
                    stable_height_rounds = 0
                    previous_height = 0
                    max_scrolls = min(180, max(48, limit * 2))
                    min_scrolls = min(40, max(10, limit // 3))
                    stale_limit = min(28, max(12, limit // 5))
                    started_at = time.monotonic()
                    deadline_seconds = min(
                        min(150, max(70, limit * 1.1)),
                        max(20, overall_deadline_seconds - (time.monotonic() - overall_started)),
                    )
                    for scroll_index in range(max_scrolls):
                        if time.monotonic() - started_at > deadline_seconds:
                            break
                        graphql_count_before = graphql_response_count
                        await drain_graphql(0.8)
                        had_graphql_response = graphql_response_count > graphql_count_before
                        title = await page.title()
                        link_payloads = await self._facebook_link_payloads(page)
                        pending_graphql = list(graphql_items)
                        graphql_items.clear()
                        items = pending_graphql + self._facebook_items_from_browser_links(
                            link_payloads,
                            request_urls,
                            target,
                            title,
                        )
                        added = add_items(items)
                        if len(collected) >= limit:
                            break
                        stale_rounds = 0 if added or had_graphql_response else stale_rounds + 1
                        current_height = await self._facebook_scroll_height(page)
                        if current_height and current_height == previous_height:
                            stable_height_rounds += 1
                        else:
                            stable_height_rounds = 0
                        previous_height = current_height
                        if scroll_index >= min_scrolls and stale_rounds >= stale_limit and stable_height_rounds >= 8:
                            break
                        await self._facebook_scroll_for_more(page, scroll_index, stale_rounds)
                        await drain_graphql(2.5)
                return collected[:limit]
            finally:
                await browser.close()

    @staticmethod
    async def _facebook_wait_for_reels(page: Any) -> None:
        try:
            await page.wait_for_selector('a[href*="/reel/"], a[href*="/watch/?v="], a[href*="/videos/"]', timeout=12_000)
        except Exception:
            await page.wait_for_timeout(3500)

    @staticmethod
    def _facebook_reels_pagination_state(html: str) -> dict[str, Any] | None:
        match = re.search(
            r'"aggregated_fb_shorts":\{"edges":.*?"page_info":\{"end_cursor":"([^"]+)",'
            r'"has_next_page":(true|false)\}\},"id":"([^"]+)"',
            html,
            flags=re.S,
        )
        if not match:
            return None
        cursor, has_next, collection_id = match.groups()
        return {
            "cursor": cursor,
            "has_next_page": has_next == "true",
            "collection_id": collection_id,
        }

    async def _facebook_reels_graphql_pages(
        self,
        page: Any,
        html: str,
        source_url: str,
        max_items: int,
    ) -> list[dict[str, Any]]:
        state = self._facebook_reels_pagination_state(html)
        if not state or not state["has_next_page"] or max_items <= 0:
            return []
        try:
            doc_id = await page.evaluate(
                "() => require('ProfileCometAppCollectionReelsRendererPaginationQuery_facebookRelayOperation')"
            )
        except Exception:
            doc_id = "26513722268310161"

        cursor = str(state["cursor"])
        collection_id = str(state["collection_id"])
        items: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        while cursor and cursor not in seen_cursors and len(items) < max_items:
            seen_cursors.add(cursor)
            variables = {
                "count": min(10, max(1, max_items - len(items))),
                "cursor": cursor,
                "id": collection_id,
                "renderLocation": None,
                "scale": 1,
                "useDefaultActor": False,
            }
            text = await page.evaluate(
                """async ({docId, variables}) => {
                    let fbDtsg = "";
                    let lsd = "";
                    try { fbDtsg = require("DTSGInitialData").token || ""; } catch (e) {}
                    try { lsd = require("LSD").token || ""; } catch (e) {}
                    const body = new URLSearchParams();
                    body.set("fb_dtsg", fbDtsg);
                    body.set("lsd", lsd);
                    body.set("fb_api_caller_class", "RelayModern");
                    body.set("fb_api_req_friendly_name", "ProfileCometAppCollectionReelsRendererPaginationQuery");
                    body.set("variables", JSON.stringify(variables));
                    body.set("server_timestamps", "true");
                    body.set("doc_id", String(docId));
                    const response = await fetch("/api/graphql/", {
                        method: "POST",
                        credentials: "include",
                        headers: {
                            "content-type": "application/x-www-form-urlencoded",
                            "x-fb-friendly-name": "ProfileCometAppCollectionReelsRendererPaginationQuery",
                            "x-fb-lsd": lsd
                        },
                        body
                    });
                    return await response.text();
                }""",
                {"docId": doc_id, "variables": variables},
            )
            page_items = self._facebook_items_from_graphql_text(text, source_url)
            if not page_items:
                break
            items.extend(page_items)
            next_match = re.search(r'"page_info":\{"end_cursor":"([^"]+)","has_next_page":(true|false)', text)
            if not next_match or next_match.group(2) != "true":
                break
            cursor = next_match.group(1)
        return items[:max_items]

    @staticmethod
    async def _facebook_scroll_height(page: Any) -> int:
        try:
            value = await page.evaluate(
                "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
            )
            return int(value or 0)
        except Exception:
            return 0

    @staticmethod
    async def _facebook_scroll_for_more(page: Any, scroll_index: int, stale_rounds: int) -> None:
        distance = 2600 if stale_rounds < 4 else 4200
        try:
            await page.mouse.wheel(0, distance)
        except Exception:
            pass
        try:
            await page.evaluate(
                """(distance) => {
                    const root = document.scrollingElement || document.documentElement || document.body;
                    root.scrollTop = Math.min(root.scrollHeight, root.scrollTop + distance);
                    window.scrollBy(0, Math.max(distance, window.innerHeight * 2));
                }""",
                distance,
            )
        except Exception:
            pass
        if scroll_index % 5 == 4 or stale_rounds >= 6:
            try:
                await page.keyboard.press("End")
            except Exception:
                pass
        await page.wait_for_timeout(1300 if stale_rounds < 6 else 2600)
        try:
            await page.wait_for_load_state("networkidle", timeout=2800 if stale_rounds >= 6 else 1800)
        except Exception:
            pass

    @staticmethod
    async def _facebook_link_payloads(page: Any) -> list[dict[str, Any]]:
        payloads = await page.eval_on_selector_all(
            "a[href]",
            """(anchors) => anchors.map((anchor) => {
                const img = anchor.querySelector('img') || anchor.closest('div')?.querySelector('img');
                return {
                    href: anchor.href || '',
                    text: (anchor.innerText || anchor.getAttribute('aria-label') || '').trim(),
                    thumbnail: img?.src || ''
                };
            })""",
        )
        return payloads if isinstance(payloads, list) else []

    @staticmethod
    def _facebook_items_from_graphql_text(text: str, source_url: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for payload in VideoDownloader._facebook_graphql_payloads(text):
            for edge in VideoDownloader._find_facebook_reel_edges(payload):
                item = VideoDownloader._facebook_item_from_graphql_edge(edge, source_url)
                if item:
                    items.append(item)
        return items

    @staticmethod
    def _facebook_graphql_payloads(text: str) -> list[Any]:
        cleaned = text.removeprefix("for (;;);")
        payloads: list[Any] = []
        for line in cleaned.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                payloads.append(json.loads(line))
            except Exception:
                continue
        return payloads

    @staticmethod
    def _find_facebook_reel_edges(payload: Any) -> list[dict[str, Any]]:
        edges: list[dict[str, Any]] = []

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                shorts = value.get("aggregated_fb_shorts")
                if isinstance(shorts, dict) and isinstance(shorts.get("edges"), list):
                    edges.extend(edge for edge in shorts["edges"] if isinstance(edge, dict))
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        walk(payload)
        return edges

    @staticmethod
    def _facebook_item_from_graphql_edge(edge: dict[str, Any], source_url: str) -> dict[str, Any] | None:
        story = ((edge.get("profile_reel_node") or {}).get("node") or edge.get("node") or {})
        if not isinstance(story, dict):
            return None
        attachments = story.get("attachments") or []
        media = {}
        if attachments and isinstance(attachments[0], dict):
            media = attachments[0].get("media") or {}
        if not isinstance(media, dict):
            media = {}

        permalink = str(media.get("permalink_url") or media.get("shareable_url") or "")
        item_id = str(media.get("id") or VideoDownloader._facebook_video_id_from_url(permalink) or "")
        if not item_id:
            return None

        message = story.get("message") or {}
        description = message.get("text") if isinstance(message, dict) else None
        owner = media.get("owner") or {}
        owner_name = owner.get("name") if isinstance(owner, dict) else None
        owner_url = owner.get("url") if isinstance(owner, dict) else None
        title = description or f"Facebook Reel {item_id}"
        duration = media.get("playable_duration_in_ms")
        if isinstance(duration, (int, float)):
            duration = round(duration / 1000, 3)
        else:
            duration = media.get("length_in_second")

        thumbnail = (
            media.get("first_frame_thumbnail")
            or ((media.get("thumbnailImage") or {}).get("uri") if isinstance(media.get("thumbnailImage"), dict) else None)
            or ((media.get("preferred_thumbnail") or {}).get("image", {}) or {}).get("uri")
        )
        view_count = VideoDownloader._parse_compact_count(media.get("play_count_reduced") or media.get("play_count"))

        return {
            "kind": "video",
            "platform": "facebook",
            "id": item_id,
            "selection_id": item_id,
            "title": title[:180],
            "description": description,
            "uploader": owner_name,
            "uploader_url": owner_url or source_url,
            "duration": duration,
            "view_count": view_count,
            "like_count": None,
            "comment_count": None,
            "repost_count": None,
            "save_count": None,
            "timestamp": media.get("created_time"),
            "thumbnail": thumbnail if isinstance(thumbnail, str) else None,
            "webpage_url": f"https://www.facebook.com/reel/{item_id}",
            "download_url": f"https://www.facebook.com/reel/{item_id}",
            "extractor": "facebook-browser-graphql",
            "availability": None,
            "age_limit": None,
        }

    def _enrich_facebook_items(self, items: list[dict[str, Any]], use_cookie: bool) -> list[dict[str, Any]]:
        missing = [
            (index, item)
            for index, item in enumerate(items)
            if (
                str(item.get("title") or "").startswith("Facebook Reel")
                or (not item.get("duration") and item.get("extractor") != "facebook-browser-graphql")
            )
        ][:8]
        if not missing:
            return items

        def inspect(item: dict[str, Any]) -> dict[str, Any] | None:
            url = item.get("webpage_url") or item.get("download_url")
            if not url:
                return None
            try:
                return self._inspect_yt_dlp(str(url), "facebook", use_cookie)
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=min(4, len(missing))) as executor:
            futures = {executor.submit(inspect, item): index for index, item in missing}
            for future in as_completed(futures):
                data = future.result()
                if data:
                    index = futures[future]
                    if data.get("title") == "Video" and data.get("description"):
                        data["title"] = data["description"]
                    items[index] = self._merge_richer_item(items[index], data)
        return items

    @staticmethod
    def _merge_richer_item(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        merged = dict(existing)
        for key, value in incoming.items():
            if value in (None, ""):
                continue
            current = merged.get(key)
            if key == "title" and str(current or "").startswith("Facebook Reel") and not str(value).startswith("Facebook Reel"):
                merged[key] = value
            elif current in (None, ""):
                merged[key] = value
            elif key == "extractor" and value == "facebook-browser-graphql":
                merged[key] = value
            elif key in {"description", "duration", "view_count", "like_count", "comment_count", "repost_count", "save_count"} and value not in (None, ""):
                merged[key] = value
        return merged

    @staticmethod
    def _facebook_items_from_browser_links(
        link_payloads: list[dict[str, Any]],
        request_urls: list[str],
        source_url: str,
        page_title: str | None = None,
    ) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        for payload in link_payloads:
            href = str(payload.get("href") or "")
            if href:
                candidates.append(payload)
        for href in request_urls:
            candidates.append({"href": href, "text": "", "thumbnail": ""})

        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for payload in candidates:
            href = VideoDownloader._clean_embedded_url(str(payload.get("href") or ""))
            item_id = VideoDownloader._facebook_video_id_from_url(href)
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            label = str(payload.get("text") or "").strip()
            view_count = VideoDownloader._parse_compact_count(label)
            title = "" if view_count is not None else label
            title = title or f"Facebook Reel {item_id}"
            thumbnail = str(payload.get("thumbnail") or "").strip() or None
            if thumbnail and not thumbnail.startswith(("http://", "https://")):
                thumbnail = None
            items.append(
                {
                    "kind": "video",
                    "platform": "facebook",
                    "id": item_id,
                    "selection_id": item_id,
                    "title": title[:180],
                    "description": None,
                    "uploader": page_title,
                    "uploader_url": source_url,
                    "duration": None,
                    "view_count": view_count,
                    "like_count": None,
                    "comment_count": None,
                    "repost_count": None,
                    "save_count": None,
                    "timestamp": None,
                    "thumbnail": thumbnail,
                    "webpage_url": f"https://www.facebook.com/reel/{item_id}",
                    "download_url": f"https://www.facebook.com/reel/{item_id}",
                    "extractor": "facebook-browser-fallback",
                    "availability": None,
                    "age_limit": None,
                }
            )
        return items

    @staticmethod
    def _facebook_profile_targets(url: str) -> list[str]:
        parsed = urlparse(url)
        path = parsed.path.strip("/")
        if not path:
            return []
        slug = path.split("/", 1)[0]
        if slug in {"reel", "watch", "videos", "share", "photo", "photos", "groups", "marketplace"}:
            return [url]
        base = f"https://www.facebook.com/{slug}"
        if path.endswith("reels") or path.endswith("videos"):
            return [url]
        targets = [f"{base}/reels/", f"{base}/videos/", base]
        unique: list[str] = []
        for target in targets:
            if target not in unique:
                unique.append(target)
        return unique

    @staticmethod
    def _facebook_video_id_from_url(url: str) -> str | None:
        patterns = [
            r"/reel/(\d+)",
            r"[?&]v=(\d+)",
            r"/videos/(?:[^/?#]+/)?(\d+)",
            r"/watch/(\d+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, url)
            if match:
                return match.group(1)
        return None

    @staticmethod
    def _parse_compact_count(value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return int(value)
        text = str(value).strip()
        if not text:
            return None
        text = re.sub(r"(?i)\b(views?|lượt xem|likes?|comments?|shares?)\b", "", text).strip()
        match = re.fullmatch(r"([\d,.]+)\s*([KMBN]|Tr)?", text, flags=re.IGNORECASE)
        if not match:
            return None
        number_text, suffix = match.groups()
        if "," in number_text and "." not in number_text:
            number_text = number_text.replace(",", ".") if re.fullmatch(r"\d+,\d+", number_text) else number_text.replace(",", "")
        try:
            number = float(number_text.replace(",", ""))
        except ValueError:
            return None
        multiplier = {
            "K": 1_000,
            "N": 1_000,
            "M": 1_000_000,
            "TR": 1_000_000,
            "B": 1_000_000_000,
        }.get((suffix or "").upper(), 1)
        return int(number * multiplier)

    def _crawl_instagram_profile_api(self, url: str, use_cookie: bool, limit: int) -> list[dict[str, Any]]:
        username = self._instagram_username(url)
        if not username:
            return []

        headers = self._headers("instagram", use_cookie)
        headers.update(
            {
                "x-ig-app-id": "936619743392459",
                "x-requested-with": "XMLHttpRequest",
                "referer": url,
            }
        )
        profile_response = self._request_get(
            f"https://www.instagram.com/api/v1/users/web_profile_info/?username={username}",
            "instagram",
            use_cookie,
            timeout=(10, 20),
            headers=headers,
        )
        if not profile_response.ok:
            return []
        user = (profile_response.json().get("data") or {}).get("user") or {}
        user_id = user.get("id")
        if not user_id:
            return []

        items = []
        max_id: str | None = None
        seen: set[str] = set()
        while len(items) < limit:
            page_size = min(50, max(1, limit - len(items)))
            feed_url = f"https://www.instagram.com/api/v1/feed/user/{user_id}/?count={page_size}"
            if max_id:
                feed_url += f"&max_id={max_id}"
            feed_response = self._request_get(feed_url, "instagram", use_cookie, timeout=(10, 20), headers=headers)
            if not feed_response.ok:
                break
            feed = feed_response.json()
            raw_items = list(feed.get("items") or [])
            if not raw_items:
                break
            for raw in raw_items:
                item_id = str(raw.get("id") or raw.get("pk") or "")
                if item_id and item_id in seen:
                    continue
                if item_id:
                    seen.add(item_id)
                code = raw.get("code")
                media_type = raw.get("media_type")
                product_type = raw.get("product_type") or raw.get("media_product_type")
                is_reel = media_type == 2 or product_type in {"clips", "igtv"}
                media_url = f"https://www.instagram.com/{'reel' if is_reel else 'p'}/{code}/" if code else None
                caption = raw.get("caption") or {}
                caption_text = caption.get("text") if isinstance(caption, dict) else None
                image_versions = raw.get("image_versions2") or {}
                candidates = image_versions.get("candidates") or []
                thumbnail = candidates[0].get("url") if candidates else None
                user_data = raw.get("user") or user
                items.append(
                    {
                        "kind": "video" if is_reel else "post",
                        "platform": "instagram",
                        "id": raw.get("id") or raw.get("pk"),
                        "title": (caption_text or f"Instagram {username} {code or raw.get('pk')}")[:180],
                        "description": caption_text,
                        "uploader": user_data.get("username") or username,
                        "uploader_url": f"https://www.instagram.com/{username}/",
                        "duration": raw.get("video_duration"),
                        "view_count": raw.get("play_count") or raw.get("view_count"),
                        "like_count": raw.get("like_count"),
                        "comment_count": raw.get("comment_count"),
                        "repost_count": raw.get("share_count"),
                        "save_count": None,
                        "timestamp": raw.get("taken_at"),
                        "thumbnail": thumbnail,
                        "webpage_url": media_url,
                        "download_url": media_url,
                        "extractor": "instagram-api-fallback",
                        "availability": None,
                        "age_limit": None,
                    }
                )
                if len(items) >= limit:
                    break
            next_max_id = feed.get("next_max_id") or feed.get("next_max_id_str")
            if not feed.get("more_available") or not next_max_id or str(next_max_id) == str(max_id):
                break
            max_id = str(next_max_id)
        return [item for item in items if self._has_usable_item_metadata(item)]

    @staticmethod
    def _normalize_douyin_aweme(detail: dict[str, Any]) -> dict[str, Any]:
        aweme_id = str(detail.get("aweme_id") or "")
        author = detail.get("author") or {}
        stats = detail.get("statistics") or {}
        video = detail.get("video") or {}
        thumbnail = (
            VideoDownloader._first_url(video.get("cover"))
            or VideoDownloader._first_url(video.get("dynamic_cover"))
            or VideoDownloader._first_url(video.get("origin_cover"))
        )
        duration = detail.get("duration") or video.get("duration")
        if isinstance(duration, (int, float)) and duration > 1000:
            duration = round(duration / 1000, 3)
        sec_uid = author.get("sec_uid")
        title = VideoDownloader._douyin_display_title(detail)
        return {
            "kind": "video",
            "platform": "douyin",
            "id": aweme_id,
            "selection_id": aweme_id,
            "title": title,
            "description": title,
            "uploader": author.get("nickname") or author.get("unique_id") or author.get("short_id"),
            "uploader_url": f"https://www.douyin.com/user/{sec_uid}" if sec_uid else None,
            "duration": duration,
            "view_count": VideoDownloader._douyin_count(stats.get("play_count"), zero_is_missing=True),
            "like_count": VideoDownloader._douyin_count(stats.get("digg_count")),
            "comment_count": VideoDownloader._douyin_count(stats.get("comment_count")),
            "repost_count": VideoDownloader._douyin_count(stats.get("share_count")),
            "save_count": VideoDownloader._douyin_count(stats.get("collect_count")),
            "timestamp": detail.get("create_time"),
            "thumbnail": thumbnail,
            "webpage_url": f"https://www.douyin.com/video/{aweme_id}" if aweme_id else None,
            "download_url": f"https://www.douyin.com/video/{aweme_id}" if aweme_id else None,
            "extractor": "douyin-signed-api",
            "availability": None,
            "age_limit": None,
        }

    @staticmethod
    def _merge_douyin_aweme(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for key, value in incoming.items():
            if value in (None, ""):
                continue
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                nested = dict(merged[key])
                nested.update({nested_key: nested_value for nested_key, nested_value in value.items() if nested_value not in (None, "")})
                merged[key] = nested
            else:
                merged[key] = value
        return merged

    @staticmethod
    def _douyin_display_title(detail: dict[str, Any]) -> str:
        for key in ("desc", "item_title", "preview_title", "caption"):
            value = str(detail.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _douyin_count(value: Any, *, zero_is_missing: bool = False) -> int | None:
        parsed = VideoDownloader._parse_compact_count(value)
        if zero_is_missing and parsed == 0:
            return None
        return parsed

    @staticmethod
    def _douyin_media_candidates(detail: dict[str, Any]) -> list[str]:
        video = detail.get("video") or {}
        addrs: list[Any] = []
        bit_rates = video.get("bit_rate") or []
        if isinstance(bit_rates, list):
            sorted_rates = sorted(
                [item for item in bit_rates if isinstance(item, dict)],
                key=lambda item: int(item.get("bit_rate") or 0),
                reverse=True,
            )
            addrs.extend(item.get("play_addr") for item in sorted_rates)
        addrs.extend(video.get(key) for key in ("play_addr_h264", "play_addr", "download_addr", "play_addr_265"))

        urls: list[str] = []
        for addr in addrs:
            for candidate in VideoDownloader._addr_urls(addr):
                if candidate not in urls:
                    urls.append(candidate)
        return urls

    @staticmethod
    def _addr_urls(addr: Any) -> list[str]:
        if not isinstance(addr, dict):
            return []
        values = addr.get("url_list") or []
        if isinstance(values, str):
            values = [values]
        urls = []
        for value in values:
            url = VideoDownloader._clean_embedded_url(str(value))
            if url.startswith(("http://", "https://")):
                urls.append(url)
        return urls

    @staticmethod
    def _first_url(addr: Any) -> str | None:
        urls = VideoDownloader._addr_urls(addr)
        return urls[0] if urls else None

    @staticmethod
    def _douyin_aweme_id(url: str) -> str | None:
        match = re.search(r"/video/(\d+)", url)
        if match:
            return match.group(1)
        match = re.search(r"(?:aweme_id|modal_id)=(\d+)", url)
        return match.group(1) if match else None

    @staticmethod
    def _tiktok_video_id(url: str) -> str | None:
        match = re.search(r"/video/(\d+)", url)
        if match:
            return match.group(1)
        match = re.search(r"(?:item_id|video_id|modal_id)=(\d+)", url)
        return match.group(1) if match else None

    @staticmethod
    def _douyin_sec_uid(url: str) -> str | None:
        match = re.search(r"/user/([^/?#]+)", url)
        return match.group(1) if match else None

    @staticmethod
    def _clean_embedded_url(value: str) -> str:
        return (
            value.replace("\\u002F", "/")
            .replace("\\/", "/")
            .replace("&amp;", "&")
            .split("\\")[0]
            .split('"')[0]
            .split("'")[0]
        )

    @staticmethod
    def _instagram_username(url: str) -> str | None:
        from urllib.parse import urlparse

        parts = [part for part in urlparse(url).path.split("/") if part]
        if not parts:
            return None
        if parts[0] in {"reel", "reels", "p", "explore", "accounts"}:
            return None
        return parts[0]

    @staticmethod
    def _resolve_download_path(info: dict[str, Any], ydl: Any) -> Path | None:
        candidates: list[Path] = []
        for item in info.get("requested_downloads") or []:
            filepath = item.get("filepath") or item.get("filename")
            if filepath:
                candidates.append(Path(filepath))
        for key in ("filepath", "_filename", "filename"):
            if info.get(key):
                candidates.append(Path(info[key]))
        try:
            prepared = Path(ydl.prepare_filename(info))
            candidates.append(prepared)
            if not VideoDownloader._is_audio_only_download(info, prepared):
                candidates.append(prepared.with_suffix(".mp4"))
        except Exception:
            pass
        for candidate in candidates:
            if candidate.exists() and candidate.stat().st_size > 0:
                return candidate
        return None

    @staticmethod
    def _normalize_info(info: dict[str, Any], platform: str, base_url: str | None = None) -> dict[str, Any]:
        thumbnails = info.get("thumbnails") or []
        thumbnail = info.get("thumbnail")
        if not thumbnail and thumbnails:
            thumbnail = thumbnails[-1].get("url") or thumbnails[0].get("url")
        webpage_url = VideoDownloader._item_webpage_url(info, platform, base_url)
        download_url = webpage_url or VideoDownloader._http_url(info.get("url"), base_url)
        title = info.get("title") or info.get("fulltitle") or info.get("description")
        if platform == "facebook" and str(title or "").strip().lower() in {"video", "facebook"} and info.get("description"):
            title = info.get("description")
        return {
            "kind": "video",
            "platform": platform,
            "id": info.get("id"),
            "selection_id": info.get("id") or info.get("display_id") or info.get("url") or webpage_url,
            "title": title,
            "description": info.get("description"),
            "uploader": info.get("uploader") or info.get("channel") or info.get("creator"),
            "uploader_url": info.get("uploader_url") or info.get("channel_url"),
            "duration": info.get("duration"),
            "view_count": info.get("view_count"),
            "like_count": info.get("like_count"),
            "comment_count": info.get("comment_count") or info.get("comments"),
            "repost_count": info.get("repost_count") or info.get("share_count"),
            "save_count": info.get("save_count"),
            "timestamp": info.get("timestamp"),
            "thumbnail": thumbnail,
            "webpage_url": webpage_url,
            "download_url": download_url,
            "playlist_index": info.get("playlist_index"),
            "ie_key": info.get("ie_key"),
            "extractor": info.get("extractor"),
            "availability": info.get("availability"),
            "age_limit": info.get("age_limit"),
        }

    @staticmethod
    def _raw_summary(info: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(info, dict):
            return {}
        entries = info.get("entries")
        requested = info.get("requested_downloads")
        return {
            "id": info.get("id"),
            "title": info.get("title"),
            "extractor": info.get("extractor"),
            "extractor_key": info.get("extractor_key"),
            "playlist_count": info.get("playlist_count"),
            "entry_count": len(entries) if isinstance(entries, list) else None,
            "requested_download_count": len(requested) if isinstance(requested, list) else None,
            "cookie_fallback": bool(info.get("_studio_cookie_fallback")),
        }

    @staticmethod
    def _http_url(value: Any, base_url: str | None = None) -> str | None:
        if not value:
            return None
        url = str(value).strip()
        if url.startswith(("http://", "https://")):
            return url
        if url.startswith("/") and base_url:
            return urljoin(base_url, url)
        return None

    @staticmethod
    def _item_webpage_url(info: dict[str, Any], platform: str, base_url: str | None = None) -> str | None:
        for key in ("webpage_url", "original_url"):
            url = VideoDownloader._http_url(info.get(key), base_url)
            if url:
                return url

        raw_url = str(info.get("url") or "").strip()
        url = VideoDownloader._http_url(raw_url, base_url)
        if url:
            return url

        item_id = str(info.get("id") or raw_url or "").strip()
        if not item_id:
            return None
        if platform == "tiktok":
            username = VideoDownloader._tiktok_username(base_url or "")
            if username and re.fullmatch(r"\d+", item_id):
                return f"https://www.tiktok.com/@{username}/video/{item_id}"
        if platform == "douyin" and re.fullmatch(r"\d+", item_id):
            return f"https://www.douyin.com/video/{item_id}"
        if platform == "rednote" and re.fullmatch(r"[0-9a-fA-F]{8,}", item_id):
            return f"{VideoDownloader._rednote_origin(base_url or '')}/explore/{item_id}"
        if platform == "instagram" and re.fullmatch(r"[A-Za-z0-9_-]+", item_id):
            return f"https://www.instagram.com/reel/{item_id}/"
        if platform == "facebook" and re.fullmatch(r"\d+", item_id):
            return f"https://www.facebook.com/reel/{item_id}"
        if platform == "youtube" and re.fullmatch(r"[A-Za-z0-9_-]{11}", item_id):
            return f"https://www.youtube.com/watch?v={item_id}"
        return None

    @staticmethod
    def _tiktok_username(url: str) -> str | None:
        path = urlparse(url).path.strip("/")
        if not path.startswith("@"):
            return None
        return path.split("/", 1)[0].lstrip("@") or None
