from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def now_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def safe_name(value: str, fallback: str = "video") -> str:
    cleaned = re.sub(r"[^\w\-.() ]+", "_", value, flags=re.UNICODE).strip(" .")
    return cleaned[:120] or fallback


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def run_process(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True, check=False)


def detect_platform(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    if "tiktok.com" in host:
        return "tiktok"
    if "douyin.com" in host:
        return "douyin"
    if "xiaohongshu.com" in host or "rednote.com" in host:
        return "rednote"
    if "instagram.com" in host:
        return "instagram"
    if "facebook.com" in host or "fb.watch" in host:
        return "facebook"
    return "generic"


def is_profile_url(platform: str, url: str) -> bool:
    path = urlparse(url).path.strip("/")
    if not path:
        return False
    if platform == "tiktok":
        return path.startswith("@") and "/video/" not in path
    if platform == "douyin":
        return path.startswith("user/")
    if platform == "rednote":
        return path.startswith("user/profile/")
    if platform == "instagram":
        first = path.split("/", 1)[0]
        non_profile = {"p", "reel", "reels", "stories", "explore", "accounts", "direct"}
        return first not in non_profile and (path.count("/") == 0 or path.endswith("/reels"))
    if platform == "facebook":
        first = path.split("/", 1)[0]
        non_profile = {"reel", "watch", "videos", "share", "photo", "photos", "groups", "marketplace"}
        return path.endswith("/reels") or (first not in non_profile and "/videos/" not in path)
    if platform == "youtube":
        first = path.split("/", 1)[0]
        non_profile = {
            "watch",
            "shorts",
            "embed",
            "playlist",
            "results",
            "feed",
            "live",
            "clip",
            "redirect",
            "account",
        }
        if "youtu.be" in urlparse(url).netloc.lower() or first in non_profile:
            return False
        return first.startswith("@") or first in {"channel", "c", "user"}
    return False


def normalize_crawl_mode(platform: str, url: str, mode: str | None = None) -> str:
    value = (mode or "auto").strip().lower()
    aliases = {
        "": "auto",
        "account": "profile",
        "user": "profile",
        "creator": "profile",
        "feed": "profile",
        "profile": "profile",
        "channel": "channel",
        "trend": "trend",
        "trending": "trend",
        "hashtag": "trend",
        "tag": "trend",
        "auto": "auto",
    }
    normalized = aliases.get(value)
    if not normalized:
        raise ValueError(f"Unsupported crawl mode: {mode}")
    if normalized != "auto":
        return normalized

    path = urlparse(url).path.strip("/")
    first = path.split("/", 1)[0] if path else ""
    trend_paths = {
        "tiktok": {"tag", "channel", "discover", "search"},
        "douyin": {"search", "discover", "hot"},
        "rednote": {"search_result", "explore"},
        "instagram": {"explore", "tags"},
        "facebook": {"watch", "reels"},
        "youtube": {"feed", "hashtag", "results"},
    }
    if first in trend_paths.get(platform, set()):
        return "trend"
    if is_profile_url(platform, url):
        return "profile"
    return "channel"


def srt_timestamp(seconds: float) -> str:
    millis = int(round(seconds * 1000))
    hours, rem = divmod(millis, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{ms:03}"


def ass_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")
