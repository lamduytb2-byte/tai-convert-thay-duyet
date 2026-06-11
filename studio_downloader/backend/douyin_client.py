from __future__ import annotations

import random
import string
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

try:
    from curl_cffi import requests as http_requests
except Exception:  # pragma: no cover - requests is the final fallback
    import requests as http_requests  # type: ignore


class DouyinClientError(RuntimeError):
    pass


class DouyinWebClient:
    BASE_URL = "https://www.douyin.com"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
    )
    DETAIL_AID_CANDIDATES = ("6383", "1128")

    def __init__(self, cookie_file: Path | None = None):
        try:
            from studio_downloader.vendor.douyin.abogus import ABogus, BrowserFingerprintGenerator
        except Exception as exc:  # pragma: no cover - exercised only when deps are missing
            raise DouyinClientError("Missing Douyin signer dependency: install gmssl") from exc

        self._abogus_cls = ABogus
        self._fingerprint_cls = BrowserFingerprintGenerator
        self.cookie_file = cookie_file
        self.cookies = self._read_cookie_dict(cookie_file) if cookie_file else {}
        self.ms_token = self.cookies.get("msToken") or self._fake_ms_token()
        try:
            self._session = http_requests.Session()
        except Exception:
            self._session = None
        self.headers = {
            "User-Agent": self.USER_AGENT,
            "Referer": "https://www.douyin.com/?recommend=1",
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        cookie_header = self._cookie_header()
        if cookie_header:
            self.headers["Cookie"] = cookie_header

    def get_video_detail(self, aweme_id: str) -> dict[str, Any]:
        for aid in self.DETAIL_AID_CANDIDATES:
            params = self._default_query()
            params.update({"aweme_id": aweme_id, "aid": aid})
            data = self._request_json("/aweme/v1/web/aweme/detail/", params)
            detail = data.get("aweme_detail") if isinstance(data, dict) else None
            if isinstance(detail, dict) and detail:
                return detail
        raise DouyinClientError("Douyin API returned no video detail. Browser verification may be required.")

    def get_user_posts(self, sec_uid: str, limit: int = 24) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor = 0
        seen: set[str] = set()
        while len(items) < limit:
            params = self._default_query()
            params.update(
                {
                    "sec_user_id": sec_uid,
                    "max_cursor": cursor,
                    "locate_query": "false",
                    "show_live_replay_strategy": "1",
                    "need_time_list": "1",
                    "time_list_query": "0",
                    "whale_cut_token": "",
                    "cut_version": "1",
                    "count": min(18, max(1, limit - len(items))),
                    "publish_video_strategy_type": "2",
                }
            )
            data = self._request_json("/aweme/v1/web/aweme/post/", params)
            page_items = data.get("aweme_list") if isinstance(data, dict) else None
            if not isinstance(page_items, list) or not page_items:
                break
            for item in page_items:
                if not isinstance(item, dict):
                    continue
                item_id = str(item.get("aweme_id") or "")
                if item_id and item_id not in seen:
                    seen.add(item_id)
                    items.append(item)
                if len(items) >= limit:
                    break
            next_cursor = data.get("max_cursor") if isinstance(data, dict) else None
            if not data.get("has_more") or next_cursor in (None, cursor):
                break
            cursor = int(next_cursor)
        return items

    def request_media(self, url: str, *, stream: bool = False, timeout: int = 60) -> Any:
        headers = {
            **self.headers,
            "Referer": "https://www.douyin.com/",
            "Accept": "*/*",
        }
        return self._get(url, headers=headers, timeout=timeout, stream=stream)

    def _request_json(self, path: str, params: dict[str, Any], max_retries: int = 3) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(max_retries):
            signed_url, user_agent = self._signed_url(path, params)
            headers = {**self.headers, "User-Agent": user_agent}
            try:
                response = self._get(signed_url, headers=headers, timeout=30)
                if response.status_code == 200 and response.content:
                    data = response.json()
                    return data if isinstance(data, dict) else {}
                last_error = DouyinClientError(
                    f"Douyin API empty response status={response.status_code} attempt={attempt + 1}"
                )
            except Exception as exc:
                last_error = exc
            time.sleep([0.5, 1.0, 2.0][min(attempt, 2)])
        if last_error:
            raise DouyinClientError(str(last_error)) from last_error
        return {}

    def _signed_url(self, path: str, params: dict[str, Any]) -> tuple[str, str]:
        query = urlencode(params)
        fingerprint = self._fingerprint_cls.generate_fingerprint("Chrome")
        signer = self._abogus_cls(fp=fingerprint, user_agent=self.USER_AGENT)
        signed_query, _abogus, user_agent, _body = signer.generate_abogus(query, "")
        return f"{self.BASE_URL}{path}?{signed_query}", user_agent

    def _default_query(self) -> dict[str, Any]:
        return {
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "update_version_code": "170400",
            "pc_client_type": "1",
            "pc_libra_divert": "Windows",
            "version_code": "290100",
            "version_name": "29.1.0",
            "cookie_enabled": "true",
            "screen_width": "1536",
            "screen_height": "864",
            "browser_language": "zh-CN",
            "browser_platform": "Win32",
            "browser_name": "Chrome",
            "browser_version": "139.0.0.0",
            "browser_online": "true",
            "engine_name": "Blink",
            "engine_version": "139.0.0.0",
            "os_name": "Windows",
            "os_version": "10",
            "cpu_core_num": "16",
            "device_memory": "8",
            "platform": "PC",
            "downlink": "10",
            "effective_type": "4g",
            "round_trip_time": "200",
            "support_h265": "1",
            "support_dash": "1",
            "uifid": "",
            "msToken": self.ms_token,
        }

    def _get(self, url: str, **kwargs: Any) -> Any:
        client = self._session or http_requests
        try:
            return client.get(url, impersonate="chrome120", **kwargs)
        except TypeError:
            return client.get(url, **kwargs)

    def _cookie_header(self) -> str:
        cookies = dict(self.cookies)
        cookies.setdefault("msToken", self.ms_token)
        return "; ".join(f"{key}={value}" for key, value in cookies.items() if key and value)

    @staticmethod
    def _fake_ms_token() -> str:
        return "".join(random.choice(string.ascii_letters + string.digits) for _ in range(182)) + "=="

    @staticmethod
    def _read_cookie_dict(cookie_file: Path) -> dict[str, str]:
        cookies: dict[str, str] = {}
        for raw in cookie_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#HttpOnly_"):
                line = line.removeprefix("#HttpOnly_")
            elif line.startswith("#"):
                continue
            if "\t" in line:
                parts = line.split("\t")
                if len(parts) >= 7 and parts[5] and parts[6]:
                    cookies[parts[5]] = parts[6]
            elif "=" in line and not line.lower().startswith(("http", "cookie:")):
                key, value = line.rstrip(";").split("=", 1)
                if key.strip() and value.strip():
                    cookies[key.strip()] = value.strip()
        return cookies
