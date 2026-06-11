from __future__ import annotations

import asyncio
import tempfile
import threading
import subprocess
from pathlib import Path
from typing import Any, Callable

from .config import AppSettings
from .utils import ass_escape, now_id, safe_name, srt_timestamp

Progress = Callable[[dict[str, Any]], None]

LANGUAGES = {
    "vi": {"name": "Vietnamese", "voice": "vi-VN-HoaiMyNeural"},
    "en": {"name": "English", "voice": "en-US-AriaNeural"},
    "zh": {"name": "Chinese", "voice": "zh-CN-XiaoxiaoNeural"},
}

LANGUAGE_ALIASES = {
    "cn": "zh",
    "zh-cn": "zh",
    "zh_cn": "zh",
    "chinese": "zh",
    "english": "en",
    "vietnamese": "vi",
}

TRANSLATOR_LANGUAGE = {
    "vi": "vi",
    "en": "en",
    "zh": "zh-CN",
}

MAX_TTS_CHARS = 1800


class MediaPipelineError(RuntimeError):
    pass


class MediaPipeline:
    def __init__(self, settings: AppSettings):
        self.settings = settings

    def transcribe(
        self,
        video_path: str,
        source_language: str | None = None,
        model_size: str = "small",
        progress: Progress | None = None,
    ) -> dict[str, Any]:
        video = Path(video_path)
        if not video.exists():
            raise MediaPipelineError(f"Video not found: {video}")

        if progress:
            progress({"stage": "audio", "message": "Extracting audio"})
        audio = self.extract_audio(video)

        if progress:
            progress({"stage": "whisper", "message": f"Running faster-whisper {model_size}"})
        segments, detected_language = self._run_whisper(audio, source_language, model_size)

        stem = safe_name(video.stem)
        srt_path = self.settings.output_dir / "transcripts" / f"{stem}-{now_id()}.srt"
        txt_path = srt_path.with_suffix(".txt")
        srt_path.write_text(self._segments_to_srt(segments), encoding="utf-8")
        txt_path.write_text("\n".join(item["text"].strip() for item in segments), encoding="utf-8")

        return {
            "video_path": str(video),
            "audio_path": str(audio),
            "srt_path": str(srt_path),
            "txt_path": str(txt_path),
            "language": detected_language,
            "segments": segments,
        }

    def dub(
        self,
        video_path: str,
        target_language: str,
        source_language: str | None = None,
        model_size: str = "small",
        progress: Progress | None = None,
    ) -> dict[str, Any]:
        target_language = self._normalize_language(target_language)
        source_language = self._normalize_language(source_language)
        if target_language not in LANGUAGES:
            raise MediaPipelineError(f"Unsupported target language: {target_language}")

        transcription = self.transcribe(video_path, source_language, model_size, progress)
        segments = transcription["segments"]
        source = transcription["language"]

        if progress:
            progress({"stage": "translate", "message": f"Translating {source} -> {target_language}"})
        translated = self.translate_segments(segments, target_language, source)

        video = Path(video_path)
        stem = safe_name(video.stem)
        translated_srt = self.settings.output_dir / "transcripts" / f"{stem}-{target_language}-{now_id()}.srt"
        translated_srt.write_text(self._segments_to_srt(translated), encoding="utf-8")
        ass_path = translated_srt.with_suffix(".ass")
        ass_path.write_text(self._segments_to_ass(translated), encoding="utf-8")

        if progress:
            progress({"stage": "tts", "message": f"Generating {LANGUAGES[target_language]['name']} voice"})
        speech = self.settings.output_dir / "audio" / f"{stem}-{target_language}-{now_id()}.mp3"
        self._run_async(self._tts_segments(translated, target_language, speech))

        if progress:
            progress({"stage": "mux", "message": "Mixing audio and burning translated captions"})
        out = self.settings.output_dir / "dubbed" / f"{stem}-dub-{target_language}-{now_id()}.mp4"
        self._compose_dub(video, speech, ass_path, out)

        return transcription | {
            "target_language": target_language,
            "translated_srt_path": str(translated_srt),
            "dub_audio_path": str(speech),
            "dub_video_path": str(out),
            "translated_segments": translated,
        }

    def extract_audio(self, video: Path) -> Path:
        audio = self.settings.output_dir / "audio" / f"{safe_name(video.stem)}-{now_id()}.wav"
        self._ffmpeg(
            [
                "-y",
                "-i",
                str(video),
                "-vn",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(audio),
            ]
        )
        return audio

    def translate_segments(self, segments: list[dict[str, Any]], target: str, source: str | None) -> list[dict[str, Any]]:
        target = self._normalize_language(target)
        source = self._normalize_language(source)
        if source == target:
            return [item.copy() for item in segments]
        try:
            from deep_translator import GoogleTranslator
        except ImportError as exc:
            raise MediaPipelineError("Missing dependency: pip install deep-translator") from exc

        translator = GoogleTranslator(
            source="auto" if not source else TRANSLATOR_LANGUAGE.get(source, source),
            target=TRANSLATOR_LANGUAGE.get(target, target),
        )
        translated: list[dict[str, Any]] = []
        for item in segments:
            new_item = item.copy()
            new_item["text"] = translator.translate(item["text"]) or item["text"]
            translated.append(new_item)
        return translated

    def _run_whisper(
        self,
        audio: Path,
        source_language: str | None,
        model_size: str,
    ) -> tuple[list[dict[str, Any]], str | None]:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise MediaPipelineError(
                "Missing dependency: faster-whisper. Use Python 3.10-3.12 and run pip install -r requirements.txt"
            ) from exc

        model = WhisperModel(model_size, device="cpu", compute_type="int8")
        raw_segments, info = model.transcribe(str(audio), language=source_language or None, vad_filter=True)
        segments = [
            {"index": idx + 1, "start": seg.start, "end": seg.end, "text": seg.text.strip()}
            for idx, seg in enumerate(raw_segments)
            if seg.text.strip()
        ]
        return segments, info.language

    async def _tts_segments(self, segments: list[dict[str, Any]], language: str, out: Path) -> None:
        texts = self._tts_chunks([str(item.get("text", "")).strip() for item in segments])
        if not texts:
            raise MediaPipelineError("No text available for TTS")

        if len(texts) == 1:
            await self._tts(texts[0], language, out)
            return

        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="studio-tts-") as tmp:
            tmp_dir = Path(tmp)
            parts: list[Path] = []
            for idx, text in enumerate(texts, start=1):
                part = tmp_dir / f"part-{idx:04}.mp3"
                await self._tts(text, language, part)
                parts.append(part)
            concat_file = tmp_dir / "concat.txt"
            concat_file.write_text(
                "".join(f"file '{self._ffmpeg_concat_path(part)}'\n" for part in parts),
                encoding="utf-8",
            )
            self._ffmpeg(["-y", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", "copy", str(out)])

    async def _tts(self, text: str, language: str, out: Path) -> None:
        try:
            import edge_tts
        except ImportError as exc:
            raise MediaPipelineError("Missing dependency: pip install edge-tts") from exc
        out.parent.mkdir(parents=True, exist_ok=True)
        communicate = edge_tts.Communicate(text=text, voice=LANGUAGES[language]["voice"])
        await communicate.save(str(out))

    def _compose_dub(self, video: Path, speech: Path, ass_path: Path, out: Path) -> None:
        video = video.resolve()
        speech = speech.resolve()
        ass_path = ass_path.resolve()
        out = out.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="studio-ass-") as tmp:
            tmp_dir = Path(tmp)
            filter_ass = tmp_dir / "subtitle.ass"
            filter_ass.write_bytes(ass_path.read_bytes())
            subtitle = self._ffmpeg_filter_path(Path("subtitle.ass"), resolve=False)
            try:
                self._ffmpeg(
                    [
                        "-y",
                        "-i",
                        str(video),
                        "-i",
                        str(speech),
                        "-filter_complex",
                        f"[0:a]volume=0.18[a0];[1:a]volume=1.0[a1];[a0][a1]amix=inputs=2:duration=longest[aout];"
                        f"[0:v]subtitles=filename={subtitle}[vout]",
                        "-map",
                        "[vout]",
                        "-map",
                        "[aout]",
                        "-c:v",
                        "libx264",
                        "-c:a",
                        "aac",
                        "-shortest",
                        str(out),
                    ],
                    cwd=tmp_dir,
                )
            except Exception:
                out.unlink(missing_ok=True)
                raise

    def _ffmpeg(self, args: list[str], cwd: Path | None = None) -> None:
        exe = self._ffmpeg_exe()
        try:
            result = subprocess.run([exe, *args], cwd=cwd, text=False, capture_output=True, check=False)
        except FileNotFoundError as exc:
            raise MediaPipelineError("FFmpeg not found. Install imageio-ffmpeg or add ffmpeg to PATH") from exc
        if result.returncode != 0:
            stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
            raise MediaPipelineError(stderr or "FFmpeg failed")

    @staticmethod
    def _ffmpeg_exe() -> str:
        try:
            import imageio_ffmpeg

            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            return "ffmpeg"

    @staticmethod
    def _segments_to_srt(segments: list[dict[str, Any]]) -> str:
        blocks = []
        for idx, item in enumerate(segments, start=1):
            start = max(0.0, float(item["start"]))
            end = max(start + 0.001, float(item["end"]))
            blocks.append(
                f"{idx}\n{srt_timestamp(start)} --> {srt_timestamp(end)}\n"
                f"{MediaPipeline._srt_text(item['text'])}\n"
            )
        return "\n".join(blocks)

    @staticmethod
    def _segments_to_ass(segments: list[dict[str, Any]]) -> str:
        header = """[Script Info]
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,28,&H00FFFFFF,&H000000FF,&H00111111,&HAA000000,0,0,0,0,100,100,0,0,1,2,0,2,32,32,38,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        lines = [header]
        for item in segments:
            start_value = max(0.0, float(item["start"]))
            end_value = max(start_value + 0.001, float(item["end"]))
            start = MediaPipeline._ass_timestamp(start_value)
            end = MediaPipeline._ass_timestamp(end_value)
            lines.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{ass_escape(MediaPipeline._plain_text(item['text']))}\n")
        return "".join(lines)

    @staticmethod
    def _ass_timestamp(seconds: float) -> str:
        centis = int(round(seconds * 100))
        hours, rem = divmod(centis, 360_000)
        minutes, rem = divmod(rem, 6_000)
        secs, cs = divmod(rem, 100)
        return f"{hours}:{minutes:02}:{secs:02}.{cs:02}"

    @staticmethod
    def _normalize_language(language: str | None) -> str | None:
        if not language:
            return None
        normalized = language.strip().lower()
        return LANGUAGE_ALIASES.get(normalized, normalized)

    @staticmethod
    def _plain_text(text: Any) -> str:
        return " ".join(str(text).replace("\r\n", "\n").replace("\r", "\n").split())

    @staticmethod
    def _srt_text(text: Any) -> str:
        return MediaPipeline._plain_text(text)

    @staticmethod
    def _tts_chunks(texts: list[str], limit: int = MAX_TTS_CHARS) -> list[str]:
        chunks: list[str] = []
        current = ""
        for raw in texts:
            text = MediaPipeline._plain_text(raw)
            if not text:
                continue
            while len(text) > limit:
                split_at = text.rfind(" ", 0, limit + 1)
                if split_at < limit // 2:
                    split_at = limit
                piece = text[:split_at].strip()
                if piece:
                    if current:
                        chunks.append(current)
                        current = ""
                    chunks.append(piece)
                text = text[split_at:].strip()
            if not text:
                continue
            candidate = f"{current}\n{text}" if current else text
            if len(candidate) > limit and current:
                chunks.append(current)
                current = text
            else:
                current = candidate
        if current:
            chunks.append(current)
        return chunks

    @staticmethod
    def _ffmpeg_filter_path(path: Path, resolve: bool = True) -> str:
        value = path.resolve().as_posix() if resolve else path.as_posix()
        return (
            value.replace("\\", "\\\\")
            .replace(":", "\\\\:")
            .replace("'", "\\'")
            .replace(" ", "\\ ")
            .replace(",", "\\,")
            .replace(";", "\\;")
            .replace("[", "\\[")
            .replace("]", "\\]")
        )

    @staticmethod
    def _ffmpeg_concat_path(path: Path) -> str:
        return path.resolve().as_posix().replace("'", "'\\''")

    @staticmethod
    def _run_async(coro):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)

        result: dict[str, Any] = {}

        def runner() -> None:
            try:
                result["value"] = asyncio.run(coro)
            except BaseException as exc:
                result["error"] = exc

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join()
        if "error" in result:
            raise result["error"]
        return result.get("value")
