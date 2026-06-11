from __future__ import annotations

from pathlib import Path

from studio_downloader.backend.api import StudioApi
from studio_downloader.backend.config import AppSettings, COOKIE_FILES
from studio_downloader.backend.downloader import VideoDownloader


def _api_with_settings(settings: AppSettings) -> StudioApi:
    api = StudioApi()
    api.settings = settings
    api.downloader = VideoDownloader(settings)
    return api


def test_default_cookie_paths_are_inside_workspace():
    tiktok_path = COOKIE_FILES["tiktok"]
    youtube_path = COOKIE_FILES["youtube"]

    assert "studio_downloader" in tiktok_path.parts
    assert "data" in tiktok_path.parts
    assert "cookies" in tiktok_path.parts
    assert "Users" not in tiktok_path.parts
    assert youtube_path.name == "youtube.txt"


def test_settings_prefers_workspace_cookie_then_legacy(tmp_path):
    workspace_cookie = tmp_path / "data" / "cookies" / "tiktok.txt"
    legacy_cookie = tmp_path / "legacy" / "tiktok.txt"
    legacy_cookie.parent.mkdir()
    legacy_cookie.write_text("legacy=1", encoding="utf-8")
    settings = AppSettings(
        data_dir=tmp_path / "data",
        cookie_files={"tiktok": workspace_cookie},
        legacy_cookie_files={"tiktok": legacy_cookie},
    )

    assert settings.cookies_for("tiktok") == legacy_cookie

    workspace_cookie.parent.mkdir(parents=True)
    workspace_cookie.write_text("workspace=1", encoding="utf-8")

    assert settings.cookies_for("tiktok") == workspace_cookie


def test_save_and_get_cookie_use_workspace_path(tmp_path):
    settings = AppSettings(
        output_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
        legacy_cookie_files={},
    )
    api = _api_with_settings(settings)

    saved = api.save_cookie("tiktok", "sessionid=abc")
    read = api.get_cookie("tiktok")

    cookie_path = Path(saved["data"]["path"])
    assert saved["ok"] is True
    assert read["data"]["content"] == "sessionid=abc"
    assert cookie_path == tmp_path / "data" / "cookies" / "tiktok.txt"
    assert cookie_path.exists()


def test_import_cookie_copies_existing_file_to_workspace(tmp_path):
    source = tmp_path / "existing" / "instagram.txt"
    source.parent.mkdir()
    source.write_text(".instagram.com\tTRUE\t/\tFALSE\t0\tsid\tcookie\n", encoding="utf-8")
    settings = AppSettings(output_dir=tmp_path / "out", data_dir=tmp_path / "data", legacy_cookie_files={})
    api = _api_with_settings(settings)

    imported = api.import_cookie("instagram", str(source))

    workspace_path = Path(imported["data"]["path"])
    assert imported["ok"] is True
    assert imported["data"]["imported_from"] == str(source)
    assert workspace_path.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def test_import_existing_cookies_reads_legacy_without_writing_to_legacy(tmp_path):
    legacy_cookie = tmp_path / "legacy" / "douyn.txt"
    legacy_cookie.parent.mkdir()
    legacy_cookie.write_text("legacy_cookie=1", encoding="utf-8")
    settings = AppSettings(
        output_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
        legacy_cookie_files={"douyin": legacy_cookie},
    )
    api = _api_with_settings(settings)

    result = api.import_existing_cookies()

    workspace_path = tmp_path / "data" / "cookies" / "douyin.txt"
    assert result["ok"] is True
    assert workspace_path.read_text(encoding="utf-8") == "legacy_cookie=1"
    assert legacy_cookie.read_text(encoding="utf-8") == "legacy_cookie=1"


def test_download_selected_accepts_ui_batch_payload_and_bool_urls_argument(tmp_path):
    settings = AppSettings(output_dir=tmp_path / "out", data_dir=tmp_path / "data", legacy_cookie_files={})
    api = _api_with_settings(settings)
    seen: dict[str, object] = {}

    class FakeDownloader:
        def download_selected(self, items, use_cookie=False, progress=None):
            seen["items"] = items
            seen["use_cookie"] = use_cookie
            seen["progress"] = progress
            return {"kind": "selected_download", "count": len(items)}

    api.downloader = FakeDownloader()

    result = api.download_selected(
        {
            "selected": [{"download_url": "https://example.com/one"}],
            "urls": ["https://example.com/two"],
        },
        True,
    )

    assert result["ok"] is True
    assert result["data"]["count"] == 2
    assert seen["items"] == [{"download_url": "https://example.com/one"}, "https://example.com/two"]
    assert seen["use_cookie"] is True
    assert seen["progress"] == api._emit
