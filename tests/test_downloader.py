from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from studio_downloader.backend.config import AppSettings
from studio_downloader.backend.downloader import DownloadError, VideoDownloader


def test_rednote_fallback_uses_og_title_without_title_tag(monkeypatch, tmp_path):
    downloader = VideoDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))
    html = '<html><head><meta property="og:title" content="OG Rednote"><meta property="og:image" content="thumb.jpg"></head></html>'
    monkeypatch.setattr(downloader, "_fetch_page", lambda url, platform, use_cookie: html)

    info = downloader._inspect_rednote_page("https://www.xiaohongshu.com/explore/abc", False)

    assert info["title"] == "OG Rednote"
    assert info["thumbnail"] == "thumb.jpg"


def test_rednote_initial_state_profile_items_are_normalized():
    state = {
        "user": {
            "userPageData": {"basicInfo": {"nickname": "Creator", "images": "https://img.test/avatar.jpg"}},
            "notes": [
                [
                    {
                        "id": "6a094f7b000000003503855f",
                        "xsecToken": "token-1",
                        "noteCard": {
                            "type": "video",
                            "displayTitle": "Demo note",
                            "user": {"nickname": "Creator"},
                            "interactInfo": {"likedCount": "1.2K"},
                            "cover": {"urlDefault": "http:\\u002F\\u002Fimg.test\\u002Fcover.jpg"},
                        },
                    }
                ]
            ],
        }
    }

    items = VideoDownloader._rednote_items_from_state(state, "https://www.xiaohongshu.com/user/profile/u", 10)

    assert items[0]["kind"] == "video"
    assert items[0]["title"] == "Demo note"
    assert items[0]["like_count"] == 1200
    assert items[0]["thumbnail"] == "https://img.test/cover.jpg"
    assert items[0]["download_url"] == "https://www.xiaohongshu.com/explore/6a094f7b000000003503855f?xsec_token=token-1&xsec_source=pc_user"


def test_rednote_initial_state_uses_rednote_origin_when_source_is_rednote():
    state = {
        "user": {
            "notes": [[{"id": "6a094f7b000000003503855f", "noteCard": {"displayTitle": "Demo", "cover": {}}}]],
        }
    }

    items = VideoDownloader._rednote_items_from_state(state, "https://www.rednote.com/user/profile/u", 10)

    assert items[0]["download_url"] == "https://www.rednote.com/explore/6a094f7b000000003503855f"


def test_rednote_initial_state_marks_items_without_note_id_as_blocked():
    state = {
        "user": {
            "notes": [[{"noteCard": {"displayTitle": "Hidden", "xsecToken": "token-1", "cover": {}}}]],
        }
    }

    items = VideoDownloader._rednote_items_from_state(state, "https://www.xiaohongshu.com/user/profile/u", 10)

    assert items[0]["title"] == "Hidden"
    assert items[0]["download_url"] is None
    assert items[0]["availability"] == "needs_fresh_cookie"
    assert "fresh logged-in cookie" in items[0]["blocked_reason"]


def test_crawl_warns_when_items_have_no_download_urls(tmp_path):
    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            raise RuntimeError("blocked")

        def _crawl_platform_api(self, url, platform, use_cookie, limit):
            return [{"platform": "rednote", "id": "card-1", "title": "Hidden", "blocked_reason": "needs login"}]

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}, legacy_cookie_files={}))

    result = downloader.crawl("https://www.xiaohongshu.com/user/profile/u", use_cookie=True, limit=1, mode="channel")

    assert result["count"] == 1
    assert "none expose a downloadable URL" in result["warning"]


def test_cookie_header_reads_netscape_and_plain_cookie_lines(tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.example.com\tTRUE\t/\tTRUE\t0\thttponly\tsecret\n"
        ".example.com\tTRUE\t/\tFALSE\t0\tsessionid\tabc123\n"
        "plain=value\n",
        encoding="utf-8",
    )

    assert VideoDownloader._read_cookie_header(cookie_file) == "httponly=secret; sessionid=abc123; plain=value"


def test_cookie_header_filters_netscape_domain_for_url(tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.rednote.com\tTRUE\t/\tTRUE\t0\tweb_session\tsecret\n",
        encoding="utf-8",
    )

    assert VideoDownloader._read_cookie_header(cookie_file, "https://www.xiaohongshu.com/explore/a") == ""
    assert VideoDownloader._read_cookie_header(cookie_file, "https://www.rednote.com/explore/a") == "web_session=secret"


def test_cookie_scope_warning_reports_rednote_domain_mismatch(tmp_path):
    cookie_file = tmp_path / "rednote.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.rednote.com\tTRUE\t/\tTRUE\t0\tweb_session\tsecret\n",
        encoding="utf-8",
    )
    downloader = VideoDownloader(
        AppSettings(output_dir=tmp_path, cookie_files={"rednote": cookie_file}, legacy_cookie_files={})
    )

    warning = downloader._cookie_scope_warning("rednote", "https://www.xiaohongshu.com/explore/a", True)

    assert warning is not None
    assert ".rednote.com" in warning
    assert "www.xiaohongshu.com" in warning


def test_rednote_public_requests_use_rednote_host_for_rednote_cookie(tmp_path):
    cookie_file = tmp_path / "rednote.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.rednote.com\tTRUE\t/\tTRUE\t0\tweb_session\tsecret\n",
        encoding="utf-8",
    )
    seen: dict[str, str] = {}

    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, url, platform, use_cookie, **kwargs):
            seen["url"] = url
            return {"id": "abc", "title": "Demo", "webpage_url": url}

    downloader = FakeDownloader(
        AppSettings(output_dir=tmp_path, cookie_files={"rednote": cookie_file}, legacy_cookie_files={})
    )

    downloader.inspect("https://www.xiaohongshu.com/explore/abc", use_cookie=True)

    assert seen["url"] == "https://www.rednote.com/explore/abc"


def test_crawl_flattens_entries_filters_empty_and_writes_metadata(tmp_path):
    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            return {
                "id": "profile",
                "title": "Profile",
                "entries": [
                    None,
                    {"entries": [{"id": "1", "title": "One", "url": "/@u/video/1"}, {}]},
                    {"id": "2", "title": "Two", "webpage_url": "https://www.tiktok.com/@u/video/2"},
                ],
            }

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.crawl("https://www.tiktok.com/@u", limit=10)

    assert result["count"] == 2
    assert result["items"][0]["webpage_url"] == "https://www.tiktok.com/@u/video/1"
    assert result["items"][1]["id"] == "2"
    assert (tmp_path / "metadata").exists()


def test_crawl_uses_flat_extraction_with_playlist_limit(tmp_path):
    seen: dict[str, object] = {}

    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            seen.update(kwargs)
            return {
                "id": "profile",
                "title": "Profile",
                "entries": [
                    {"id": "1", "title": "One", "url": "1"},
                    {"id": "2", "title": "Two", "url": "2"},
                    {"id": "3", "title": "Three", "url": "3"},
                ],
            }

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.crawl("https://www.tiktok.com/@u", limit=2, mode="channel")

    assert seen["extract_flat"] is True
    assert seen["ignore_errors"] is True
    assert seen["playlistend"] == 2
    assert result["mode"] == "channel"
    assert result["count"] == 2


def test_youtube_crawl_uses_full_metadata_extraction(tmp_path):
    seen: dict[str, object] = {}

    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            seen.update(kwargs)
            return {"entries": [{"id": "dQw4w9WgXcQ", "title": "One", "view_count": 10}]}

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.crawl("https://www.youtube.com/@YouTube/videos", limit=1, mode="channel")

    assert seen["extract_flat"] is False
    assert seen["playlistend"] == 1
    assert result["items"][0]["view_count"] == 10


def test_crawl_merges_platform_fallback_when_extractor_is_short(tmp_path):
    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            return {"entries": [{"id": "1", "title": "One", "webpage_url": "https://www.facebook.com/reel/1"}]}

        def _crawl_platform_api(self, url, platform, use_cookie, limit):
            assert platform == "facebook"
            assert limit == 3
            return [
                {"platform": "facebook", "id": "1", "view_count": 10, "webpage_url": "https://www.facebook.com/reel/1"},
                {"platform": "facebook", "id": "2", "title": "Two", "webpage_url": "https://www.facebook.com/reel/2"},
                {"platform": "facebook", "id": "3", "title": "Three", "webpage_url": "https://www.facebook.com/reel/3"},
            ]

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.crawl("https://www.facebook.com/demo/reels/", limit=3, mode="channel")

    assert result["count"] == 3
    assert [item["id"] for item in result["items"]] == ["1", "2", "3"]
    assert result["items"][0]["view_count"] == 10
    assert result["source"]["fallback"] == "browser"


def test_crawl_builds_download_url_for_flat_tiktok_entries(tmp_path):
    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            return {"entries": [{"id": "123", "title": "One", "url": "123"}]}

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.crawl("https://www.tiktok.com/@u", limit=10)

    assert result["items"][0]["webpage_url"] == "https://www.tiktok.com/@u/video/123"
    assert result["items"][0]["download_url"] == "https://www.tiktok.com/@u/video/123"


def test_crawl_builds_download_url_for_flat_youtube_entries(tmp_path):
    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            return {"entries": [{"id": "dQw4w9WgXcQ", "title": "One", "url": "dQw4w9WgXcQ"}]}

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.crawl("https://www.youtube.com/@YouTube/videos", limit=10)

    assert result["items"][0]["platform"] == "youtube"
    assert result["items"][0]["webpage_url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert result["items"][0]["download_url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_instagram_profile_api_paginates_until_requested_limit(monkeypatch, tmp_path):
    class FakeResponse:
        def __init__(self, payload, ok=True):
            self.payload = payload
            self.ok = ok

        def json(self):
            return self.payload

    feed_urls = []

    def fake_get(url, platform, use_cookie, **kwargs):
        if "web_profile_info" in url:
            return FakeResponse({"data": {"user": {"id": "user-1", "username": "demo"}}})
        feed_urls.append(url)
        if "max_id=cursor-1" in url:
            return FakeResponse(
                {
                    "items": [
                        {"id": "3", "pk": "3", "code": "C", "media_type": 2},
                        {"id": "4", "pk": "4", "code": "D", "media_type": 2},
                    ],
                    "more_available": False,
                }
            )
        return FakeResponse(
            {
                "items": [
                    {"id": "1", "pk": "1", "code": "A", "media_type": 2},
                    {"id": "2", "pk": "2", "code": "B", "media_type": 2},
                ],
                "more_available": True,
                "next_max_id": "cursor-1",
            }
        )

    downloader = VideoDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))
    monkeypatch.setattr(downloader, "_request_get", fake_get)

    items = downloader._crawl_instagram_profile_api("https://www.instagram.com/demo/reels/", False, 3)

    assert [item["id"] for item in items] == ["1", "2", "3"]
    assert len(feed_urls) == 2
    assert "max_id=cursor-1" in feed_urls[1]


def test_crawl_uses_douyin_signed_api_fallback(tmp_path):
    class FakeDouyinClient:
        def get_user_posts(self, sec_uid, limit):
            assert sec_uid == "sec-1"
            assert limit == 1
            return [
                {
                    "aweme_id": "123",
                    "desc": "Demo",
                    "duration": 1234,
                    "create_time": 1,
                    "author": {"nickname": "Author", "sec_uid": "sec-1"},
                    "statistics": {"digg_count": 2, "comment_count": 3, "share_count": 4, "collect_count": 5},
                    "video": {"cover": {"url_list": ["https://example.com/thumb.jpg"]}},
                }
            ]

        def get_video_detail(self, aweme_id):
            assert aweme_id == "123"
            return {}

    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            raise RuntimeError("yt-dlp blocked")

        def _douyin_client(self, use_cookie):
            return FakeDouyinClient()

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.crawl("https://www.douyin.com/user/sec-1", use_cookie=True, limit=1, mode="channel")

    assert result["source"]["fallback"] == "platform-api"
    assert result["items"][0]["id"] == "123"
    assert result["items"][0]["duration"] == 1.234
    assert result["items"][0]["like_count"] == 2
    assert result["items"][0]["download_url"] == "https://www.douyin.com/video/123"


def test_douyin_channel_enriches_items_with_detail_card_cover_and_fresh_stats(tmp_path):
    class FakeDouyinClient:
        def get_user_posts(self, sec_uid, limit):
            return [
                {
                    "aweme_id": "123",
                    "desc": "",
                    "duration": 5000,
                    "author": {"nickname": "Author", "sec_uid": sec_uid},
                    "statistics": {"play_count": 0, "digg_count": 1, "comment_count": 2, "share_count": 3},
                    "video": {
                        "origin_cover": {"url_list": ["https://example.com/origin.jpg"]},
                        "cover": {"url_list": ["https://example.com/list-cover.jpg"]},
                    },
                }
            ]

        def get_video_detail(self, aweme_id):
            return {
                "aweme_id": aweme_id,
                "item_title": "Detail title",
                "statistics": {"play_count": 0, "digg_count": 10, "comment_count": 20, "share_count": 30, "collect_count": 40},
                "video": {
                    "origin_cover": {"url_list": ["https://example.com/detail-origin.jpg"]},
                    "cover": {"url_list": ["https://example.com/detail-card.jpg"]},
                },
            }

    class FakeDownloader(VideoDownloader):
        def _douyin_client(self, use_cookie):
            return FakeDouyinClient()

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    items = downloader._crawl_douyin_profile_api("https://www.douyin.com/user/sec-1", use_cookie=True, limit=1)

    assert items[0]["title"] == "Detail title"
    assert items[0]["thumbnail"] == "https://example.com/detail-card.jpg"
    assert items[0]["view_count"] is None
    assert items[0]["like_count"] == 10
    assert items[0]["comment_count"] == 20
    assert items[0]["repost_count"] == 30
    assert items[0]["save_count"] == 40


def test_douyin_normalize_does_not_fabricate_title_or_zero_views():
    item = VideoDownloader._normalize_douyin_aweme(
        {
            "aweme_id": "123",
            "desc": "",
            "statistics": {"play_count": 0, "digg_count": 5},
            "video": {
                "origin_cover": {"url_list": ["https://example.com/origin.jpg"]},
                "cover": {"url_list": ["https://example.com/card.jpg"]},
            },
        }
    )

    assert item["title"] == ""
    assert item["description"] == ""
    assert item["view_count"] is None
    assert item["like_count"] == 5
    assert item["thumbnail"] == "https://example.com/card.jpg"


def test_facebook_browser_links_are_normalized_to_reel_items():
    payloads = [
        {"href": "https://www.facebook.com/reel/777982288611856/?s=fb_shorts_profile", "text": "First", "thumbnail": "https://img.test/a.jpg"},
        {"href": "https://www.facebook.com/watch/?v=955082027292625", "text": "", "thumbnail": ""},
        {"href": "https://www.facebook.com/reel/?s=tab", "text": "Reels tab", "thumbnail": ""},
    ]
    request_urls = ["https://www.facebook.com/page/videos/1472168960745342/?mibextid=123"]

    items = VideoDownloader._facebook_items_from_browser_links(payloads, request_urls, "https://www.facebook.com/page", "Page")

    assert [item["id"] for item in items] == ["777982288611856", "955082027292625", "1472168960745342"]
    assert items[0]["title"] == "First"
    assert items[0]["thumbnail"] == "https://img.test/a.jpg"
    assert items[1]["title"] == "Facebook Reel 955082027292625"
    assert items[2]["download_url"] == "https://www.facebook.com/reel/1472168960745342"


def test_facebook_graphql_reel_items_include_caption_and_view_count():
    payload = {
        "data": {
            "node": {
                "aggregated_fb_shorts": {
                    "edges": [
                        {
                            "profile_reel_node": {
                                "node": {
                                    "message": {"text": "Caption text"},
                                    "attachments": [
                                        {
                                            "media": {
                                                "id": "123",
                                                "permalink_url": "https://www.facebook.com/reel/123/",
                                                "play_count_reduced": "6.4K",
                                                "playable_duration_in_ms": 15082,
                                                "first_frame_thumbnail": "https://img.test/thumb.jpg",
                                                "owner": {"name": "Uploader", "url": "https://www.facebook.com/u"},
                                            }
                                        }
                                    ],
                                }
                            }
                        }
                    ]
                }
            }
        }
    }
    text = "for (;;);" + __import__("json").dumps(payload)

    items = VideoDownloader._facebook_items_from_graphql_text(text, "https://www.facebook.com/u")

    assert items[0]["id"] == "123"
    assert items[0]["title"] == "Caption text"
    assert items[0]["uploader"] == "Uploader"
    assert items[0]["view_count"] == 6400
    assert items[0]["duration"] == 15.082


def test_facebook_reels_pagination_state_reads_cursor_and_collection_id():
    html = (
        '"aggregated_fb_shorts":{"edges":[{"node":{}}],'
        '"page_info":{"end_cursor":"cursor-1","has_next_page":true}},'
        '"id":"collection-1"'
    )

    state = VideoDownloader._facebook_reels_pagination_state(html)

    assert state == {"cursor": "cursor-1", "has_next_page": True, "collection_id": "collection-1"}


def test_merge_richer_facebook_item_replaces_placeholder_title():
    existing = {"id": "1", "title": "Facebook Reel 1", "view_count": 10, "extractor": "facebook-browser-fallback"}
    incoming = {
        "id": "1",
        "title": "Real caption",
        "description": "Real caption",
        "duration": 12.5,
        "view_count": 20,
        "extractor": "facebook-browser-graphql",
    }

    merged = VideoDownloader._merge_richer_item(existing, incoming)

    assert merged["title"] == "Real caption"
    assert merged["description"] == "Real caption"
    assert merged["duration"] == 12.5
    assert merged["view_count"] == 20
    assert merged["extractor"] == "facebook-browser-graphql"


def test_crawl_raises_when_profile_entries_are_unusable(tmp_path):
    class FakeDownloader(VideoDownloader):
        def _extract_yt_dlp(self, *args, **kwargs):
            return {"entries": [None, {}]}

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    with pytest.raises(DownloadError, match="No videos were found"):
        downloader.crawl("https://www.tiktok.com/@u")


def test_extract_retries_with_cookie_when_uncookied_attempt_fails(monkeypatch, tmp_path):
    cookie_file = tmp_path / "tiktok.txt"
    cookie_file.write_text(".tiktok.com\tTRUE\t/\tFALSE\t0\tsid\tcookie\n", encoding="utf-8")
    seen_cookiefiles: list[str | None] = []

    class FakeYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            seen_cookiefiles.append(opts.get("cookiefile"))

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url, download=False):
            if not self.opts.get("cookiefile"):
                raise RuntimeError("login required")
            return {"id": "v1"}

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    downloader = VideoDownloader(AppSettings(output_dir=tmp_path, cookie_files={"tiktok": cookie_file}))

    info = downloader._extract_yt_dlp("https://www.tiktok.com/@u/video/1", "tiktok", use_cookie=False)

    assert seen_cookiefiles[0] is None
    assert seen_cookiefiles[1] != str(cookie_file)
    assert Path(seen_cookiefiles[1]).read_text(encoding="utf-8") == cookie_file.read_text(encoding="utf-8")
    assert info == {"id": "v1", "_studio_cookie_fallback": True}


def test_yt_dlp_uses_temporary_cookie_copy(tmp_path):
    cookie_file = tmp_path / "facebook.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n.facebook.com\tTRUE\t/\tTRUE\t0\tc_user\t1\n", encoding="utf-8")
    downloader = VideoDownloader(AppSettings(output_dir=tmp_path, data_dir=tmp_path / "data", cookie_files={"facebook": cookie_file}))

    opts = downloader._yt_opts("facebook", use_cookie=True)

    assert opts["cookiefile"] != str(cookie_file)
    assert (tmp_path / "data" / "tmp" / "cookies") in Path(opts["cookiefile"]).parents
    assert Path(opts["cookiefile"]).read_text(encoding="utf-8") == cookie_file.read_text(encoding="utf-8")


def test_youtube_yt_opts_enable_node_runtime(monkeypatch, tmp_path):
    monkeypatch.setattr("studio_downloader.backend.downloader.shutil.which", lambda name: "C:/node/node.exe" if name == "node" else None)
    downloader = VideoDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    opts = downloader._yt_opts("youtube", use_cookie=False)

    assert opts["js_runtimes"] == {"node": {"path": "C:/node/node.exe"}}
    assert opts["remote_components"] == ["ejs:github"]


def test_yt_opts_set_network_timeouts_and_fragment_concurrency(tmp_path):
    downloader = VideoDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    opts = downloader._yt_opts("tiktok", use_cookie=False)

    assert opts["socket_timeout"] == 20
    assert opts["concurrent_fragment_downloads"] == 4


def test_facebook_enrichment_caps_expensive_inspects(tmp_path):
    class FakeDownloader(VideoDownloader):
        def __init__(self, settings):
            super().__init__(settings)
            self.inspect_count = 0

        def _inspect_yt_dlp(self, url, platform, use_cookie, extract_flat=False):
            self.inspect_count += 1
            return {"id": url.rsplit("/", 1)[-1], "title": "Real title", "duration": 1}

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))
    items = [
        {
            "id": str(index),
            "title": f"Facebook Reel {index}",
            "webpage_url": f"https://www.facebook.com/reel/{index}",
            "download_url": f"https://www.facebook.com/reel/{index}",
        }
        for index in range(20)
    ]

    enriched = downloader._enrich_facebook_items(items, use_cookie=False)

    assert downloader.inspect_count == 8
    assert enriched[0]["title"] == "Real title"
    assert enriched[8]["title"] == "Facebook Reel 8"


def test_resolve_download_path_requires_existing_nonempty_file(tmp_path):
    missing = tmp_path / "missing.mp4"

    class FakeYDL:
        def prepare_filename(self, info):
            return str(missing)

    assert VideoDownloader._resolve_download_path({"id": "v1"}, FakeYDL()) is None

    existing = tmp_path / "video.mp4"
    existing.write_bytes(b"media")
    assert VideoDownloader._resolve_download_path({"requested_downloads": [{"filepath": str(existing)}]}, FakeYDL()) == existing


def test_resolve_download_path_ignores_stale_mp4_candidate_for_audio_only(tmp_path):
    audio = tmp_path / "audio.mp3"
    stale_mp4 = tmp_path / "audio.mp4"
    stale_mp4.write_bytes(b"old fake video")

    class FakeYDL:
        def prepare_filename(self, info):
            return str(audio)

    assert VideoDownloader._resolve_download_path({"ext": "mp3", "vcodec": "none"}, FakeYDL()) is None


def test_tiktok_audio_only_download_uses_tikwm_mp4_fallback(monkeypatch, tmp_path):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio")
    sidecar = tmp_path / "audio.info.json"
    sidecar.write_text("{}", encoding="utf-8")

    class FakeYoutubeDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url, download=False):
            return {
                "id": "7639010315090316564",
                "title": "Audio only",
                "uploader": "hienbabydayne",
                "vcodec": "none",
                "requested_downloads": [{"filepath": str(audio), "vcodec": "none"}],
            }

        def prepare_filename(self, info):
            return str(audio)

    class FakeResponse:
        headers = {"content-type": "video/mp4"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=1):
            yield b"real-mp4-bytes"

    class FakeDownloader(VideoDownloader):
        def _fetch_tikwm_payload(self, url):
            return {
                "id": "7639010315090316564",
                "title": "TikTok Shop video",
                "author": {"unique_id": "hienbabydayne"},
                "hdplay": "/video/test.mp4",
            }

        def _request_get(self, url, platform, use_cookie, **kwargs):
            assert url == "https://www.tikwm.com/video/test.mp4"
            assert use_cookie is False
            return FakeResponse()

        def _inspect_tiktok_page(self, url, use_cookie):
            raise AssertionError("Tikwm fallback should run before page fallback")

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.download("https://www.tiktok.com/@hienbabydayne/video/7639010315090316564")

    output = Path(result["download_path"])
    assert output.suffix == ".mp4"
    assert output.read_bytes() == b"real-mp4-bytes"
    assert not audio.exists()
    assert not sidecar.exists()
    assert not output.with_name(output.name + ".part").exists()


def test_tiktok_audio_only_download_without_video_url_fails_and_cleans_temp_files(monkeypatch, tmp_path):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio")
    sidecar = tmp_path / "audio.info.json"
    sidecar.write_text("{}", encoding="utf-8")

    class FakeYoutubeDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url, download=False):
            return {
                "id": "7639010315090316564",
                "title": "Audio only",
                "uploader": "hienbabydayne",
                "vcodec": "none",
                "requested_downloads": [{"filepath": str(audio), "vcodec": "none"}],
            }

        def prepare_filename(self, info):
            return str(audio)

    class FakeDownloader(VideoDownloader):
        def _fetch_tikwm_payload(self, url):
            return {"id": "7639010315090316564", "title": "No video"}

        def _inspect_tiktok_page(self, url, use_cookie):
            return {"id": "7639010315090316564", "direct_video_urls": []}

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    with pytest.raises(DownloadError, match="only exposed audio"):
        downloader.download("https://www.tiktok.com/@hienbabydayne/video/7639010315090316564")

    assert not audio.exists()
    assert not sidecar.exists()


def test_download_selected_downloads_urls_and_keeps_partial_errors(tmp_path):
    class FakeDownloader(VideoDownloader):
        def download(self, url, use_cookie=False, progress=None):
            if "bad" in url:
                raise RuntimeError("blocked")
            return {"download_path": str(tmp_path / "ok.mp4"), "webpage_url": url}

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.download_selected(
        [{"download_url": "https://example.com/ok"}, {"webpage_url": "https://example.com/bad"}],
        use_cookie=True,
    )

    assert result["success_count"] == 1
    assert result["error_count"] == 1
    assert result["results"][0]["source_url"] == "https://example.com/ok"
    assert result["errors"][0]["url"] == "https://example.com/bad"


def test_download_selected_preserves_input_order_when_parallel_downloads_finish_out_of_order(tmp_path):
    class FakeDownloader(VideoDownloader):
        def download(self, url, use_cookie=False, progress=None):
            if url.endswith("/slow"):
                time.sleep(0.05)
            return {"download_path": str(tmp_path / f"{url.rsplit('/', 1)[-1]}.mp4"), "webpage_url": url}

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.download_selected(
        [
            {"download_url": "https://example.com/slow"},
            {"download_url": "https://example.com/fast"},
        ]
    )

    assert result["success_count"] == 2
    assert [item["source_url"] for item in result["results"]] == [
        "https://example.com/slow",
        "https://example.com/fast",
    ]
    assert [item["selection_index"] for item in result["results"]] == [1, 2]


def test_download_selected_caps_parallel_workers(monkeypatch, tmp_path):
    worker_counts: list[int] = []

    class RecordingExecutor:
        def __init__(self, max_workers):
            worker_counts.append(max_workers)
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def submit(self, fn, *args, **kwargs):
            class ImmediateFuture:
                def result(self_inner):
                    return fn(*args, **kwargs)

            return ImmediateFuture()

    monkeypatch.setattr("studio_downloader.backend.downloader.ThreadPoolExecutor", RecordingExecutor)
    monkeypatch.setattr("studio_downloader.backend.downloader.as_completed", lambda futures: list(futures))

    class FakeDownloader(VideoDownloader):
        def download(self, url, use_cookie=False, progress=None):
            return {"download_path": str(tmp_path / "ok.mp4"), "webpage_url": url}

    downloader = FakeDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    result = downloader.download_selected([f"https://example.com/{index}" for index in range(10)])

    assert result["success_count"] == 10
    assert worker_counts == [3]


def test_download_selected_raises_when_no_urls_are_provided(tmp_path):
    downloader = VideoDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))

    with pytest.raises(DownloadError, match="No downloadable URLs"):
        downloader.download_selected([{"title": "missing url"}])


def test_request_get_uses_bounded_default_timeout_and_shared_session(tmp_path):
    calls: list[dict[str, object]] = []

    class FakeSession:
        def get(self, url, **kwargs):
            calls.append({"url": url, **kwargs})
            return SimpleNamespace(status_code=200, text="ok")

    downloader = VideoDownloader(AppSettings(output_dir=tmp_path, cookie_files={}))
    downloader._session = FakeSession()

    response = downloader._request_get("https://example.com/video", "generic", False)

    assert response.text == "ok"
    assert calls[0]["timeout"] == (
        VideoDownloader.DEFAULT_CONNECT_TIMEOUT,
        VideoDownloader.DEFAULT_READ_TIMEOUT,
    )
    assert "User-Agent" in calls[0]["headers"]
