from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
APP_DIR = ROOT / "studio_downloader"
OUTPUT_DIR = APP_DIR / "outputs"
DATA_DIR = APP_DIR / "data"
COOKIE_DIR = DATA_DIR / "cookies"

SUPPORTED_COOKIE_PLATFORMS = ("tiktok", "douyin", "rednote", "instagram", "facebook", "youtube")
COOKIE_FILENAMES = {
    "tiktok": "tiktok.txt",
    "douyin": "douyin.txt",
    "rednote": "rednote.txt",
    "instagram": "instagram.txt",
    "facebook": "facebook.txt",
    "youtube": "youtube.txt",
}
COOKIE_FILES = {
    platform: COOKIE_DIR / filename for platform, filename in COOKIE_FILENAMES.items()
}

LEGACY_COOKIE_DIR = Path("C:/Users/Pc/Desktop/atv")
LEGACY_COOKIE_FILES = {
    "tiktok": LEGACY_COOKIE_DIR / "tiktok.txt",
    "douyin": LEGACY_COOKIE_DIR / "douyn.txt",
    "rednote": LEGACY_COOKIE_DIR / "rednote.txt",
    "instagram": LEGACY_COOKIE_DIR / "instagram.txt",
    "facebook": LEGACY_COOKIE_DIR / "facebook.txt",
    "youtube": LEGACY_COOKIE_DIR / "youtube.txt",
}


@dataclass(frozen=True)
class AppSettings:
    output_dir: Path = OUTPUT_DIR
    data_dir: Path = DATA_DIR
    cookie_files: dict[str, Path] | None = None
    legacy_cookie_files: dict[str, Path] | None = None
    default_language: str = "vi"

    def cookie_path(self, platform: str) -> Path | None:
        cookies = self._default_cookie_files() if self.cookie_files is None else self.cookie_files
        return cookies.get(platform)

    def legacy_cookie_path(self, platform: str) -> Path | None:
        cookies = LEGACY_COOKIE_FILES if self.legacy_cookie_files is None else self.legacy_cookie_files
        return cookies.get(platform)

    def cookies_for(self, platform: str) -> Path | None:
        for path in (self.cookie_path(platform), self.legacy_cookie_path(platform)):
            if path and path.exists():
                return path
        return None

    def _default_cookie_files(self) -> dict[str, Path]:
        if self.data_dir == DATA_DIR:
            return COOKIE_FILES
        return {
            platform: self.data_dir / "cookies" / filename
            for platform, filename in COOKIE_FILENAMES.items()
        }


def ensure_dirs() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    for name in ["downloads", "audio", "transcripts", "dubbed", "metadata", "thumbs"]:
        (OUTPUT_DIR / name).mkdir(parents=True, exist_ok=True)
