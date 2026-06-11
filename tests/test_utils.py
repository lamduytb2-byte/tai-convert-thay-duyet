from studio_downloader.backend.utils import detect_platform, is_profile_url, srt_timestamp


def test_detect_platforms():
    assert detect_platform("https://www.tiktok.com/@u/video/1") == "tiktok"
    assert detect_platform("https://www.douyin.com/video/1") == "douyin"
    assert detect_platform("https://www.xiaohongshu.com/explore/1") == "rednote"
    assert detect_platform("https://www.rednote.com/explore/1") == "rednote"
    assert detect_platform("https://www.instagram.com/reels/abc/") == "instagram"
    assert detect_platform("https://www.facebook.com/reel/1") == "facebook"
    assert detect_platform("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "youtube"
    assert detect_platform("https://youtu.be/dQw4w9WgXcQ") == "youtube"


def test_profile_detection():
    assert is_profile_url("tiktok", "https://www.tiktok.com/@user")
    assert not is_profile_url("tiktok", "https://www.tiktok.com/@user/video/1")
    assert is_profile_url("instagram", "https://www.instagram.com/user/reels/")
    assert not is_profile_url("instagram", "https://www.instagram.com/reels/abc/")
    assert not is_profile_url("instagram", "https://www.instagram.com/")
    assert not is_profile_url("instagram", "https://www.instagram.com/explore/")
    assert is_profile_url("facebook", "https://www.facebook.com/user/reels/")
    assert not is_profile_url("facebook", "https://www.facebook.com/reel/1")
    assert not is_profile_url("facebook", "https://www.facebook.com/")
    assert not is_profile_url("facebook", "https://www.facebook.com/marketplace/")
    assert is_profile_url("youtube", "https://www.youtube.com/@YouTube/videos")
    assert is_profile_url("youtube", "https://www.youtube.com/channel/UC_x5XG1OV2P6uZZ5FSM9Ttw")
    assert not is_profile_url("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert not is_profile_url("youtube", "https://www.youtube.com/shorts/dQw4w9WgXcQ")
    assert not is_profile_url("youtube", "https://youtu.be/dQw4w9WgXcQ")


def test_srt_timestamp():
    assert srt_timestamp(0) == "00:00:00,000"
    assert srt_timestamp(3661.25) == "01:01:01,250"
