# Studio Downloader

Desktop app Python + pywebview for downloading, crawling metadata, transcribing, translating, and dubbing short-form videos from TikTok, Douyin, Rednote/Xiaohongshu, Instagram, Facebook, and YouTube.

## Run

```powershell
python -m pip install -r requirements.txt
python run.py
```

The app writes files to:

```text
studio_downloader/outputs/
```

Cookie files are auto-detected from:

```text
C:/Users/Pc/Desktop/atv/tiktok.txt
C:/Users/Pc/Desktop/atv/douyn.txt
C:/Users/Pc/Desktop/atv/rednote.txt
C:/Users/Pc/Desktop/atv/instagram.txt
C:/Users/Pc/Desktop/atv/facebook.txt
C:/Users/Pc/Desktop/atv/youtube.txt
```

## Notes

- Downloader core uses `yt-dlp` first for TikTok, Douyin, Instagram, Facebook, and YouTube.
- Douyin falls back to a signed web API client (`a_bogus`) for video metadata, profile crawl, and direct media download when `yt-dlp` is blocked.
- Facebook profile/fanpage crawl falls back to Playwright with local Chrome/Edge, then extracts reel/video links for selected downloads.
- Facebook Reels crawl now keeps scrolling past the first grid, merges GraphQL metadata, and enriches the first visible reels with captions/duration/view counts.
- Rednote/Xiaohongshu uses `yt-dlp` first, then a page parser fallback for metadata/direct media URLs.
- Cookies are optional in the UI and are only passed when the user enables "Dùng cookie nếu cần".
- FFmpeg is supplied through `imageio-ffmpeg`, so a system FFmpeg install is not required.
- Transcription uses `faster-whisper`. The default UI model is `small`; `tiny` is useful for quick tests.
- Translation uses `deep-translator`; TTS uses `edge-tts`.

## Verified In This Workspace

- TikTok single URL inspect: passed.
- TikTok single URL download: passed, MP4 created.
- TikTok downloaded MP4 transcribe with `tiny`: passed, Vietnamese SRT created.
- TikTok downloaded MP4 dub to English with `tiny`: passed, dubbed MP4 created with burned translated captions.
- Instagram/Facebook/Rednote single URL inspect: passed.
- Douyin single URL with supplied cookie: passed through signed API fallback, MP4 created.
- Douyin profile crawl with supplied cookie: passed through signed API fallback.
- Facebook fanpage/profile crawl with supplied cookie: passed through browser fallback and returned selectable reel items.
- TikTok profile crawl returned zero entries in this environment; the app surfaces the result instead of failing.
