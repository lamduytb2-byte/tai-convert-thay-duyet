from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from studio_downloader.backend.config import AppSettings
from studio_downloader.backend.transcribe import MediaPipeline, MediaPipelineError


def test_segments_to_srt_normalizes_text_and_end_time() -> None:
    srt = MediaPipeline._segments_to_srt(
        [{"start": -1, "end": -2, "text": " hello\r\nworld  "}]
    )

    assert srt == "1\n00:00:00,000 --> 00:00:00,001\nhello world\n"


def test_segments_to_ass_escapes_dialogue_text() -> None:
    ass = MediaPipeline._segments_to_ass(
        [{"start": 1.23, "end": 2.34, "text": "a {b}\\c\r\nd"}]
    )

    assert "Dialogue: 0,0:00:01.23,0:00:02.34,Default,,0,0,0,,a \\{b\\}\\\\c d" in ass


def test_ffmpeg_filter_path_escapes_windows_style_chars(tmp_path: Path) -> None:
    path = tmp_path / "sub's [demo].ass"
    escaped = MediaPipeline._ffmpeg_filter_path(path)

    assert "\\:" in escaped
    assert "\\'" in escaped
    assert "\\ " in escaped
    assert "\\[" in escaped
    assert "\\]" in escaped


def test_tts_chunks_splits_long_text_without_empty_chunks() -> None:
    chunks = MediaPipeline._tts_chunks(["one " * 500, "two"], limit=80)

    assert chunks
    assert all(0 < len(chunk) <= 80 for chunk in chunks)
    assert "two" in chunks[-1]


def test_language_aliases_are_used_for_translate_identity() -> None:
    pipeline = MediaPipeline(AppSettings())
    segments = [{"start": 0, "end": 1, "text": "xin chao"}]

    translated = pipeline.translate_segments(segments, target="zh-cn", source="zh")

    assert translated == segments
    assert translated is not segments


def test_run_async_works_inside_existing_event_loop() -> None:
    async def value() -> str:
        return "ok"

    async def caller() -> str:
        return MediaPipeline._run_async(value())

    assert asyncio.run(caller()) == "ok"


def test_ffmpeg_handles_missing_stderr_without_attribute_error(monkeypatch) -> None:
    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=1, stderr=None)

    monkeypatch.setattr("studio_downloader.backend.transcribe.subprocess.run", fake_run)

    with pytest.raises(MediaPipelineError, match="FFmpeg failed"):
        MediaPipeline(AppSettings())._ffmpeg(["-version"])


def test_compose_dub_passes_absolute_media_paths(tmp_path, monkeypatch) -> None:
    video = tmp_path / "in.mp4"
    speech = tmp_path / "speech.mp3"
    ass = tmp_path / "caption.ass"
    out = tmp_path / "out.mp4"
    video.write_bytes(b"video")
    speech.write_bytes(b"speech")
    ass.write_text("[Script Info]\n", encoding="utf-8")
    seen: dict[str, object] = {}

    pipeline = MediaPipeline(AppSettings(output_dir=tmp_path))

    def fake_ffmpeg(args, cwd=None):
        seen["args"] = args
        seen["cwd"] = cwd
        out.write_bytes(b"done")

    monkeypatch.chdir(tmp_path.parent)
    monkeypatch.setattr(pipeline, "_ffmpeg", fake_ffmpeg)

    pipeline._compose_dub(Path(tmp_path.name) / "in.mp4", Path(tmp_path.name) / "speech.mp3", Path(tmp_path.name) / "caption.ass", out)

    args = seen["args"]
    assert str(video.resolve()) in args
    assert str(speech.resolve()) in args
