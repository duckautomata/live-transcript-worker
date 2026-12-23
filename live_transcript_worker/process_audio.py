import gc
import logging
import time
import wave
from dataclasses import dataclass, field
from io import BytesIO
from math import floor
from threading import Event

import av
from faster_whisper import WhisperModel, decode_audio

from live_transcript_worker.config import Config
from live_transcript_worker.custom_types import Media, ProcessObject
from live_transcript_worker.storage import Storage
from live_transcript_worker.worker_state import STATE

logger = logging.getLogger(__name__)

# Chunks in a row that could not be transcribed before the worker says so: to
# hand over a stream that has no line yet, and as a problem in its heartbeat.
FAILURES_TO_GIVE_UP = 3
# How often a model that does not work is tried again while nothing is captured.
RECHECK_SECONDS = 600


@dataclass
class _Start:
    """The lines of a stream held back until one chunk of it is transcribed."""

    capture: int
    lines: list[tuple[dict, bytes | None]] = field(default_factory=list)


def _silence() -> BytesIO:
    """One second of silence as a WAV file."""
    data = BytesIO()
    with wave.open(data, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(16000)
        f.writeframes(b"\0" * 32000)
    data.seek(0)
    return data


class ProcessAudio:
    """
    Processes audio chunks, transcribes the audio chunks, and upload the results to the server.
    """

    _DECENSOR_MAP = {
        "f**k": "fuck",
        "f***ing": "fucking",
        "f*****g": "fucking",
        "f******": "fucking",
        "fuck***t": "fucking bullshit",
        "fuck***": "fucking",
        "f**ing": "fucking",
        "f*****": "fucker",
        "f***": "fuck",
        "f**": "fuck",
        "sh**": "shit",
        "s**t": "shit",
        "s***": "shit",
        "a**": "ass",
        "b**ch": "bitch",
        "b***h": "bitch",
        "c***": "cunt",
        "p***y": "pussy",
        "d**n": "damn",
        "****": "fuck",
    }

    def __init__(self, ready_event: Event):
        self.storage = Storage()
        self.whisper_model = None
        self._starts: dict[str, _Start] = {}
        self._failures = 0  # in a row, across channels
        self._last_error = ""
        self._checked_at = 0.0
        # Used to ensure that the model is downloaded before any other action occur.
        # One that does not work must not keep the worker from starting: it says so
        # in its heartbeat, and its channels go to other workers.
        self.check()
        ready_event.set()

    def check(self) -> bool:
        """Loads the model and makes sure it works. Records the outcome for the
        heartbeat."""
        self._checked_at = time.time()
        try:
            self.load_model()
            self._run_on_silence()
        except Exception as e:
            logger.critical(f"[check] The transcription model does not work: {e}")
            STATE.problem = f"the transcription model does not work: {e}"[:300]
            self.whisper_model = None  # so that the next try starts over
            self._failures = max(self._failures, 1)  # silence does not clear it
            return False
        if STATE.problem:
            logger.info("[check] The transcription model works again")
        self._failures = 0
        STATE.problem = ""
        return True

    def _run_on_silence(self):
        """Raises when the model does not work. A broken GPU driver can let it
        load and only fail once it is used. The voice filter is left off, as it
        would skip the model on silence."""
        segments, _ = self.whisper_model.transcribe(_silence(), language="en")  # type: ignore
        for _ in segments:
            pass

    def recheck(self):
        """Tries a model that did not work again, every RECHECK_SECONDS. With a
        problem reported the worker is given no streams, so nothing else would."""
        if STATE.problem and time.time() - self._checked_at >= RECHECK_SECONDS:
            self.check()

    def load_model(self):
        if self.whisper_model is None:
            config = Config.get_transcription_config()
            model = config.get("model", "base")
            device = config.get("device", "cpu")
            compute_type = config.get("compute_type", "int8")
            download_root = "./models"
            logger.info(f"[load_model] Loading model {model} with device {device} using type {compute_type}...")
            self.whisper_model = WhisperModel(model, device, compute_type=compute_type, download_root=download_root)
            logger.info("[load_model] Done.")

    def unload_model(self):
        self._starts.clear()  # only of captures that ended before their first line
        if self.whisper_model is not None:
            logger.info("[unload_model] total time since last queue item elapsed 10 minutes. Unloading model...")
            del self.whisper_model
            self.whisper_model = None
            gc.collect()
            logger.info("[unload_model] Done.")

    def process_audio(self, item: ProcessObject):
        if item.raw is None:
            # No audio to process
            return
        start_time = time.time()
        with BytesIO(item.raw) as data:
            transcription_start = time.time()
            items = self.transcribe(data)
            transcription_time = time.time() - transcription_start

        if items is None:
            # Audio is too short to be considered as a transcription line.
            return

        segments, duration = items
        new_segments = []
        for segment in segments:
            segment_timestamp, text = segment
            new_segment = {
                "timestamp": floor(item.audio_start_time + segment_timestamp),
                "text": text,
            }
            new_segments.append(new_segment)

        new_line = {
            "id": -1,  # we let storage take care of setting the line id
            "timestamp": floor(item.audio_start_time),
            "segments": new_segments,
            "mediaAvailable": False,
            "vodAccurate": item.vod_accurate,
        }

        size = 0
        if item.media_type != Media.NONE:
            size = len(item.raw)
        else:
            # We won't upload any media to the server, so we set it to None.
            del item.raw
            item.raw = None
        total_processing_time = time.time() - start_time
        duration_time_str = "ERROR" if duration < 0 else f"duration: {duration:.3f}"

        logger.info(
            f"[{item.key}][process_audio] time: {(total_processing_time):.3f}, t_time:{transcription_time:.3f}, {duration_time_str}, size: {(size / 1024.0):.3f} KiB"
        )
        self._deliver(item.key, new_line, item.raw, failed=duration < 0)

    def _deliver(self, key: str, line: dict, raw: bytes | None, failed: bool):
        """Sends a line, or holds it back while nothing of the stream has been
        transcribed yet: the first line makes the stream this worker's until it
        ends, so empty ones from a broken GPU would keep a backup from taking it.
        """
        stream_id = self.storage.active_stream(key)
        if not STATE.may_send(key, stream_id):
            self._starts.pop(key, None)
            return
        if STATE.has_landed(key, stream_id):
            self.storage.add_new_line(key, line, raw)
            return

        capture = STATE.capture_number(key)
        start = self._starts.get(key)
        if start is None or start.capture != capture:
            start = self._starts[key] = _Start(capture)
        start.lines.append((line, raw))
        if failed:
            if len(start.lines) < FAILURES_TO_GIVE_UP:
                return
            logger.error(f"[{key}][process_audio] cannot start {stream_id}: {self._last_error}")
            self.whisper_model = None  # so that the next try starts over
            if self.storage.start_failed(key, f"transcription is failing: {self._last_error}"):
                del self._starts[key]
                STATE.refuse(key, stream_id)
                return
        del self._starts[key]
        for held_line, held_raw in start.lines:
            if not STATE.may_send(key, stream_id):
                return
            self.storage.add_new_line(key, held_line, held_raw)

    def _note_failure(self, error: str, decoding: bool):
        """Counts a chunk that could not be transcribed. Audio that cannot be
        decoded says nothing about the model, so it is no problem to report."""
        self._last_error = error[:200]
        if decoding:
            return
        self._failures += 1
        if self._failures >= FAILURES_TO_GIVE_UP:
            if not STATE.problem:
                logger.error(f"[transcribe] {self._failures} chunks in a row could not be transcribed: {error}")
            STATE.problem = f"transcription is failing: {self._last_error}"
            self._checked_at = time.time()

    def transcribe(self, data: BytesIO) -> tuple[list[tuple[float, str]], float] | None:
        """Transcribes the audio into segments.

        Args:
            data (BytesIO): a BytesIO object of the raw binary audio data.

        Returns: None if the audio is too short, or a list of segment tuples (start_time, text)
        and the duration, which is negative when the audio could not be transcribed
        """
        try:
            if self.whisper_model is None:
                self.load_model()
                self._run_on_silence()
            segments, info = self.whisper_model.transcribe(  # type: ignore
                data,
                language="en",
                vad_filter=True,
                vad_parameters=dict(min_silence_duration_ms=100),
            )

            if segments is None or info is None:
                self._note_failure("the model returned nothing", decoding=False)
                return [], -1.0
            if info.duration < 0.5:
                # duration is small usually when we are using FixedBitrateWorker and an ad starts playing. So we skip it.
                return None

            new_segments: list[tuple[float, str]] = []
            for segment in segments:
                text = self.decensor(segment.text.strip())
                new_segments.append((segment.start, text))

            if not new_segments and self._failures:
                # The voice filter found nobody talking, so the model was not
                # used. After a failure that must not pass for it working.
                self._run_on_silence()
            self._failures = 0
            STATE.problem = ""
            return new_segments, info.duration

        except Exception as e:
            # This usually gets called when faster_whisper failed to decode the audio.
            # Usually of the form av.error.UndefinedError: [Errno 67308554] Error number -67308554 occurred: 'avcodec_send_packet()'
            # Best to ignore and move on
            logger.debug(f"Error during transcription of data: {e}")
            readable, duration = self._inspect(data)
            if readable and duration is not None:
                # Video without an audio track. There is nothing to transcribe,
                # as with silence, and nothing wrong with the model.
                return [], duration
            self._note_failure(str(e), decoding=not readable)
            return [], -1.0

    @staticmethod
    def _inspect(data: BytesIO) -> tuple[bool, float | None]:
        """Looks at a chunk that could not be transcribed. Returns whether its
        audio can be read at all, and the length of one that has no audio track."""
        try:
            data.seek(0)
            with av.open(data, mode="r", metadata_errors="ignore") as container:
                if not container.streams.audio:
                    return True, (container.duration or 0) / av.time_base
            data.seek(0)
            return len(decode_audio(data)) > 0, None
        except Exception:
            return False, None

    def decensor(self, text: str) -> str:
        # Case sensitive. We replace for both lowercase and uppercase versions.
        for old_word, new_word in self._DECENSOR_MAP.items():
            text = text.replace(old_word.lower(), new_word.lower())
            text = text.replace(old_word.capitalize(), new_word.capitalize())

        return text
