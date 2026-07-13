"""Transcription using Faster Whisper."""
import logging
import tempfile
import os
import requests
from typing import List, Dict, Optional
from pathlib import Path
from faster_whisper import WhisperModel

logger = logging.getLogger(__name__)

class WhisperModelSingleton:
    # Sequential transcription only: the batched pipeline's VAD chunking drops
    # speech adjacent to music (jingles), leaving ads out of the transcript.
    _instance = None

    @classmethod
    def get_instance(cls) -> WhisperModel:
        if cls._instance is None:
            model_size = os.getenv("WHISPER_MODEL", "small")
            device = os.getenv("WHISPER_DEVICE", "cpu")
            compute_type = "float16" if device == "cuda" else "int8"
            logger.info(f"Initializing Whisper model: {model_size} on {device} with {compute_type}")
            cls._instance = WhisperModel(
                model_size,
                device=device,
                compute_type=compute_type,
            )
        return cls._instance

class Transcriber:
    def __init__(self):
        # Model is now managed by singleton
        pass

    def download_audio(self, url: str, timeout: int = 600, dest_path: Optional[str] = None) -> Optional[str]:
        """Download audio file from URL.

        If dest_path is given, download there atomically (write to a .tmp
        sibling, fsync, then rename) so a partial download never leaves a
        truncated file that later gets reused as a valid original. Otherwise
        download to a throwaway temp file.
        """
        tmp_path = None
        try:
            logger.info(f"Downloading audio from: {url}")
            response = requests.get(url, stream=True, timeout=timeout)
            response.raise_for_status()

            # Check file size
            content_length = response.headers.get('Content-Length')
            if content_length:
                size_mb = int(content_length) / (1024 * 1024)
                if size_mb > 500:
                    logger.error(f"Audio file too large: {size_mb:.1f}MB (max 500MB)")
                    return None
                logger.info(f"Audio file size: {size_mb:.1f}MB")

            if dest_path:
                dest = Path(dest_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = str(dest) + ".tmp"
                with open(tmp_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        f.write(chunk)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, dest)  # atomic
                logger.info(f"Downloaded audio to: {dest}")
                return str(dest)

            # No dest_path: throwaway temp file
            with tempfile.NamedTemporaryFile(delete=False, suffix='.mp3') as tmp:
                for chunk in response.iter_content(chunk_size=8192):
                    tmp.write(chunk)
                tmp_path = tmp.name
            logger.info(f"Downloaded audio to: {tmp_path}")
            return tmp_path
        except Exception as e:
            logger.error(f"Failed to download audio: {e}")
            # Clean up a partial .tmp so it never gets reused
            if dest_path and tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return None

    def transcribe(self, audio_path: str) -> List[Dict]:
        """Transcribe audio file using Faster Whisper (sequential)."""
        try:
            model = WhisperModelSingleton.get_instance()

            logger.info(f"Starting transcription of: {audio_path}")

            # Create a simple prompt for podcast context
            initial_prompt = "This is a podcast episode."

            segments_generator, info = model.transcribe(
                audio_path,
                language="en",
                initial_prompt=initial_prompt,
                beam_size=5,
                vad_filter=True,  # Enable VAD filter to skip silent parts
                vad_parameters=dict(
                    min_silence_duration_ms=500,
                    speech_pad_ms=400
                )
            )

            # Collect segments with real-time progress logging
            result = []
            segment_count = 0
            last_log_time = 0

            for segment in segments_generator:
                segment_count += 1
                segment_dict = {
                    "start": segment.start,
                    "end": segment.end,
                    "text": segment.text.strip()
                }
                result.append(segment_dict)

                # Log progress every 10 segments
                if segment_count % 10 == 0:
                    progress_min = segment.end / 60
                    logger.info(f"Transcription progress: {segment_count} segments, {progress_min:.1f} minutes processed")

                # Log every 30 seconds of audio processed
                if segment.end - last_log_time > 30:
                    last_log_time = segment.end
                    # Log the last segment's text (truncated)
                    text_preview = segment.text.strip()[:100] + "..." if len(segment.text.strip()) > 100 else segment.text.strip()
                    logger.info(f"[{self.format_timestamp(segment.start)}] {text_preview}")

            duration_min = result[-1]['end'] / 60 if result else 0
            logger.info(f"Transcription completed: {len(result)} segments, {duration_min:.1f} minutes")
            return result
        except Exception as e:
            logger.error(f"Transcription failed: {e}")
            return None

    def format_timestamp(self, seconds: float) -> str:
        """Convert seconds to timestamp format."""
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = seconds % 60
        return f"{hours:02d}:{minutes:02d}:{secs:06.3f}"

    def segments_to_text(self, segments: List[Dict]) -> str:
        """Convert segments to readable text format."""
        lines = []
        for segment in segments:
            start_ts = self.format_timestamp(segment['start'])
            end_ts = self.format_timestamp(segment['end'])
            lines.append(f"[{start_ts} --> {end_ts}] {segment['text']}")
        return '\n'.join(lines)

    def process_episode(self, episode_url: str) -> Optional[Dict]:
        """Complete transcription pipeline for an episode."""
        audio_path = None
        try:
            # Download audio
            audio_path = self.download_audio(episode_url)
            if not audio_path:
                return None

            # Transcribe
            segments = self.transcribe(audio_path)
            if not segments:
                return None

            # Format transcript
            transcript_text = self.segments_to_text(segments)

            return {
                "segments": segments,
                "transcript": transcript_text,
                "segment_count": len(segments),
                "duration": segments[-1]['end'] if segments else 0
            }
        finally:
            # Clean up temp file
            if audio_path and os.path.exists(audio_path):
                try:
                    os.unlink(audio_path)
                    logger.info(f"Cleaned up temp file: {audio_path}")
                except:
                    pass