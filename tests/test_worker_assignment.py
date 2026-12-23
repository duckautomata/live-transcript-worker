"""Sharing channels with other workers: which ones to work on, and leaving a
stream to a backup when it cannot be started here. The server's side is in
live-transcript-server's README, "Worker Assignment".

These run the real Storage, StatusReporter, ProcessAudio and StreamWatcher
against a fake server that follows its rules."""

import json
import threading
import time
import wave
from io import BytesIO
from unittest.mock import MagicMock

import av
import pytest

from live_transcript_worker import process_audio, stream_watcher
from live_transcript_worker.config import server_headers, valid_worker_name
from live_transcript_worker.custom_types import Media, ProcessObject, StreamInfoObject
from live_transcript_worker.process_audio import RECHECK_SECONDS, ProcessAudio
from live_transcript_worker.status_reporter import StatusReporter
from live_transcript_worker.storage import Storage
from live_transcript_worker.stream_watcher import StreamWatcher, _CompositeStopEvent
from live_transcript_worker.worker_state import STATE

KEY = "doki"
URL = "https://www.youtube.com/watch?v=vid1"


class Response:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self.text = body if isinstance(body, str) else json.dumps(body or {})

    def json(self):
        return json.loads(self.text)


class FakeServer:
    """Answers like live-transcript-server for one channel. holder is the
    worker that has it; the first line accepted makes the stream that worker's."""

    def __init__(self, me="regular-1"):
        self.me = me
        self.holder = me
        self.owner = ""
        self.backup = ""  # who gets the channel when this worker gives up; "" is nobody
        self.old = False  # a server from before assignments
        self.live = False
        self.lines = []
        self.start_failures = []
        self.heartbeats = []
        self.deactivated = []

    @property
    def mine(self):
        return (self.owner or self.holder) == self.me

    def request(self, method, url, params=None, json=None, **_):
        path = url.removeprefix("http://server").split("?")[0]
        if path == "/status":
            self.heartbeats.append(json)
            if self.old:
                return Response(200, "ok")
            return Response(200, {"worker": self.me, "channels": {k: {"assigned": self.holder == self.me} for k in json["keys"]}})
        action = path.split("/")[2]
        if action == "incoming" and method == "GET":
            return Response(200, {"urls": [URL] if self.mine else [], "assigned": self.holder == self.me})
        if action == "start_failed":
            self.start_failures.append(json["reason"])
            if self.old:
                return Response(404, "not found")
            self.holder = self.backup
            return Response(200, {"assigned": self.holder == self.me})
        if action == "deactivate":
            if not self.mine or not self.live:
                return Response(208, "not deactivated")
            self.live = False
            self.deactivated.append(url)
            return Response()
        if not self.mine:
            return Response(423, "Not assigned")
        if action == "activate":
            self.live = True
        elif action == "line":
            if json["id"] != len(self.lines):
                return Response(409, "out of sync")
            self.lines.append(json)
            self.owner = self.me
        elif action == "sync":
            self.lines = list(json["transcript"])
            self.owner = self.me
        return Response()

    def session(self):
        s = MagicMock()
        s.get.side_effect = lambda url, **k: self.request("GET", url, **k)
        s.post.side_effect = lambda url, **k: self.request("POST", url, **k)
        s.delete.side_effect = lambda url, **k: self.request("DELETE", url, **k)
        return s


class Model:
    """Whisper. broken makes it fail once used, the way a bad GPU driver does.
    Like the real one it is not used on audio in which nobody speaks, unless
    the voice filter is off."""

    broken = False
    loads = True
    silence = process_audio._silence().getvalue()

    def __init__(self, *_args, **_kwargs):
        if not Model.loads:
            raise RuntimeError("CUDA driver version is insufficient")

    def transcribe(self, data: BytesIO, vad_filter=False, **_):
        silent = data.getvalue() == Model.silence
        if Model.broken and not (vad_filter and silent):
            raise RuntimeError("CUDA failed with error unknown error")
        speech = [] if silent or not vad_filter else [MagicMock(start=0.0, text=" hi ")]
        return speech, MagicMock(duration=6.0)


@pytest.fixture
def server():
    return FakeServer()


@pytest.fixture
def storage(server, mock_config, mocker, tmp_path):
    mock_config.get_server_config.return_value = {"url": "http://server", "apiKey": "k", "enabled": True, "worker_name": "regular-1"}
    mock_config.get_all_streamers_config.return_value = [{"key": KEY}, {"key": "off", "active": False}]
    for module in ("storage", "status_reporter", "stream_watcher", "process_audio"):
        mocker.patch(f"live_transcript_worker.{module}.Config", mock_config)
    Storage._instances = {}
    for name in ("marshal_file", "transcript_file", "queue_folder"):
        mocker.patch.object(Storage, f"_get_{name}", lambda _self, key, n=name: str(tmp_path / key / n))
    mocker.patch("live_transcript_worker.storage.time.sleep")
    s = Storage()
    s.session = s.longpoll_session = server.session()
    s.create_paths(KEY)
    yield s
    Storage._instances = {}


@pytest.fixture
def processor(storage, mocker):
    Model.broken, Model.loads = False, True
    mocker.patch.object(process_audio, "WhisperModel", Model)
    yield ProcessAudio(threading.Event())
    Model.broken, Model.loads = False, True


@pytest.fixture
def clock(mocker):
    """Moves the processor's clock."""
    now = MagicMock(offset=0.0)
    real = time.time
    mocker.patch.object(process_audio, "time", MagicMock(time=lambda: real() + now.offset))
    return now


def begin(storage, stream_id="vid1"):
    info = StreamInfoObject(url=URL, is_live=True, stream_id=stream_id, stream_title="T", start_time="100", key=KEY, media_type=Media.AUDIO)
    accepted = storage.activate(info)
    if accepted:
        STATE.begin(KEY, stream_id, landed=storage.has_lines(KEY))
    return accepted


def tone() -> bytes:
    """A second of a sound, which the fake model takes for speech."""
    data = BytesIO()
    with wave.open(data, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(16000)
        f.writeframes(b"\0\x10\0\xf0" * 8000)
    return data.getvalue()


SPEECH, SILENCE = tone(), Model.silence


def chunk(processor, raw=SPEECH):
    processor.process_audio(ProcessObject(raw=raw, audio_start_time=100.0, key=KEY, media_type=Media.NONE, vod_accurate=False))


def stop_event():
    return _CompositeStopEvent(threading.Event(), key=KEY)


# ------------------------------------------------- the worker cannot transcribe


def test_a_working_gpu_sends_its_first_line_at_once(processor, storage, server):
    assert begin(storage)
    chunk(processor)
    assert [line["id"] for line in server.lines] == [0]
    assert server.owner == "regular-1" and server.start_failures == []


def test_a_broken_gpu_hands_the_stream_over_without_sending_a_line(processor, storage, server):
    server.backup = "cloud-1"
    begin(storage)
    stop = stop_event()
    Model.broken = True
    chunk(processor)
    chunk(processor)
    assert not stop.is_set() and server.start_failures == []
    chunk(processor)
    assert server.lines == []
    assert len(server.start_failures) == 1 and "CUDA failed" in server.start_failures[0]
    assert stop.is_set()  # the capture ends
    chunk(processor)  # what was still queued goes nowhere
    assert server.lines == [] and len(server.start_failures) == 1


@pytest.mark.parametrize("quiet_chunks", [1, 5])
def test_a_quiet_start_does_not_hide_a_broken_gpu(processor, storage, server, quiet_chunks):
    """Nobody speaks at the start of most streams, and the model is not used on
    silence. A line sent for it would make the stream this worker's for good."""
    server.backup = "cloud-1"
    Model.broken = True
    assert not processor.check()
    begin(storage)
    for _ in range(quiet_chunks):
        chunk(processor, SILENCE)
    chunk(processor)
    chunk(processor)
    assert server.lines == []
    assert server.holder == "cloud-1"
    assert STATE.problem


def test_a_quiet_start_on_a_working_gpu_is_sent(processor, storage, server):
    begin(storage)
    chunk(processor, SILENCE)
    assert [line["segments"] for line in server.lines] == [[]]


def test_a_model_loaded_again_is_tried_before_silence_counts(processor, storage, server):
    """The model is unloaded after ten idle minutes, so every stream starts by
    loading it, and the driver may have broken since the last time."""
    processor.unload_model()
    Model.broken = True
    begin(storage)
    for _ in range(3):
        chunk(processor, SILENCE)
    assert server.lines == [] and len(server.start_failures) == 1


def test_held_lines_are_sent_once_transcription_works(processor, storage, server):
    begin(storage)
    Model.broken = True
    chunk(processor)
    chunk(processor)
    assert server.lines == []
    Model.broken = False
    chunk(processor)
    assert [line["id"] for line in server.lines] == [0, 1, 2]
    assert [len(line["segments"]) for line in server.lines] == [0, 0, 1]
    assert server.start_failures == []


def test_a_restarted_stream_is_tried_with_a_new_model(processor, storage, server):
    """An admin restarts the stream after repairing the driver. A model from
    before the repair would go on failing."""
    begin(storage)
    Model.broken = True
    for _ in range(3):
        chunk(processor)
    assert server.holder == "" and stop_event().is_set()
    STATE.end(KEY)
    assert STATE.lost(KEY)  # nothing to do until the server says so
    used = processor.whisper_model
    Model.broken = False
    server.holder = "regular-1"
    storage.get_incoming_urls(KEY)
    assert begin(storage) and not stop_event().is_set()
    chunk(processor)
    assert len(server.lines) == 1 and len(server.lines[0]["segments"]) == 1
    assert used is None and processor.whisper_model is not None


def test_an_older_server_gets_empty_lines_as_before(processor, storage, server):
    server.old = True
    begin(storage)
    Model.broken = True
    for _ in range(4):
        chunk(processor)
    assert [line["segments"] for line in server.lines] == [[]] * 4
    assert not stop_event().is_set()


def test_failures_after_the_first_line_never_move_the_stream(processor, storage, server):
    server.backup = "cloud-1"
    begin(storage)
    chunk(processor)
    Model.broken = True
    for _ in range(5):
        chunk(processor)
    assert len(server.lines) == 6 and server.start_failures == []
    server.holder = "cloud-1"  # even if the channel's next stream is another's
    storage.get_incoming_urls(KEY)
    assert not stop_event().is_set()
    chunk(processor)
    assert len(server.lines) == 7


def test_a_resumed_stream_needs_no_new_start(processor, storage, server):
    """Restarted in the middle of a stream that has our lines."""
    begin(storage)
    chunk(processor)
    STATE.reset()
    begin(storage)
    Model.broken = True
    chunk(processor)
    assert len(server.lines) == 2


def test_audio_that_cannot_be_decoded_is_not_a_problem_with_the_model(processor, storage, server, mocker):
    begin(storage)
    chunk(processor)
    mocker.patch.object(processor.whisper_model, "transcribe", side_effect=RuntimeError("bad"))
    for _ in range(5):
        chunk(processor, b"not a media file")
    assert STATE.problem == ""


def video_without_audio() -> bytes:
    data = BytesIO()
    with av.open(data, mode="w", format="mpegts") as container:
        stream = container.add_stream("mpeg2video", rate=25)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        for _ in range(50):
            for packet in stream.encode(av.VideoFrame(64, 48, "yuv420p")):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return data.getvalue()


def test_video_without_an_audio_track_is_like_silence(processor, storage, server, mocker):
    """Whisper raises on it, which says nothing about the GPU."""
    begin(storage)
    mocker.patch.object(processor.whisper_model, "transcribe", side_effect=IndexError("tuple index out of range"))
    chunk(processor, video_without_audio())
    assert [line["segments"] for line in server.lines] == [[]]
    assert STATE.problem == "" and server.start_failures == []


# ----------------------------------------------------- the model does not load


@pytest.mark.parametrize("fault", ["loads", "broken"])
def test_a_model_that_does_not_work_is_reported_and_does_not_block_startup(storage, server, mocker, clock, fault):
    mocker.patch.object(process_audio, "WhisperModel", Model)
    Model.loads, Model.broken = fault != "loads", fault == "broken"
    ready = threading.Event()
    p = ProcessAudio(ready)  # used to raise, which hung the worker without a heartbeat
    assert ready.is_set()
    beat(server)
    assert "CUDA" in server.heartbeats[-1]["problem"]

    Model.loads, Model.broken = True, False
    p.recheck()
    assert STATE.problem  # not yet
    clock.offset = RECHECK_SECONDS + 1
    p.recheck()
    beat(server)
    assert "problem" not in server.heartbeats[-1]


# ----------------------------------------------------------- the heartbeat


def beat(server):
    reporter = StatusReporter(threading.Event())
    assert reporter.session.headers["X-Worker-ID"] == "regular-1"
    reporter.session = server.session()
    reporter.send_status()


def test_heartbeat_lists_watched_channels_and_reads_whose_they_are(storage, server):
    server.holder = "cloud-1"
    beat(server)
    assert server.heartbeats[-1]["keys"] == [KEY]  # not the inactive one
    assert not STATE.assigned(KEY)
    server.holder = "regular-1"
    beat(server)
    assert STATE.assigned(KEY)


def test_an_older_server_leaves_every_channel_ours(storage, server):
    server.old = True
    beat(server)
    assert STATE.assigned(KEY)
    storage.start_failed(KEY, "x")
    assert STATE.assigned(KEY)


def test_an_unnamed_worker_sends_no_name():
    assert server_headers({"apiKey": " k "}) == {"X-API-Key": "k"}
    assert server_headers({"apiKey": "k", "worker_name": None}) == {"X-API-Key": "k"}


@pytest.mark.parametrize("name,ok", [("regular-1", True), ("cloud_worker-2", True), ("a b", False), ("é", False), ("x" * 65, False)])
def test_worker_names(name, ok):
    assert valid_worker_name(name) is ok


# ------------------------------------------------------------- the watchers


@pytest.fixture
def watch(storage, server, mocker):
    """Runs a watcher until `until` is true or it had `ticks` turns. capture
    stands in for the capture itself."""
    probes = []

    def run(incoming, capture, until, ticks=60, on_tick=None):
        mocker.patch.object(
            stream_watcher.StreamHelper,
            "get_stream_stats_until_valid_start",
            side_effect=lambda *a: (
                probes.append(a) or StreamInfoObject(url=URL, is_live=True, stream_id="vid1", stream_title="T", start_time="100")
            ),
        )
        mocker.patch.object(stream_watcher.StreamHelper, "get_media_type", return_value=Media.AUDIO)
        real_thread = threading.Thread
        mocker.patch.object(stream_watcher, "Thread", side_effect=lambda *a, **k: MagicMock())
        sw = StreamWatcher()
        stops = []

        class FakeWorker:
            def __init__(self, _key, _queue, stop):
                stops.append(stop)

            def start(self, _info):
                capture(stops[-1])

        mocker.patch.object(stream_watcher, "Worker", FakeWorker)
        turns = [0]

        def tick(_seconds):
            turns[0] += 1
            if on_tick:
                on_tick(turns[0])
            if until() or turns[0] >= ticks:
                sw.stop_event.set()

        mocker.patch.object(stream_watcher.time, "sleep", side_effect=tick)
        t = real_thread(target=sw.watcher_incoming if incoming else sw.watcher, args=(KEY,) if incoming else (KEY, [URL]), daemon=True)
        t.start()
        t.join(10)
        assert not t.is_alive()
        return probes

    return run


@pytest.mark.parametrize("incoming", [False, True])
def test_a_backup_neither_probes_nor_captures(watch, server, incoming):
    server.holder = "cloud-1"
    STATE.note(KEY, False)
    captures = []
    assert watch(incoming, captures.append, until=lambda: False, ticks=20) == []
    assert captures == [] and not server.live


@pytest.mark.parametrize("incoming", [False, True])
def test_a_backup_starts_when_it_gets_the_channel(watch, server, incoming):
    server.holder = "cloud-1"
    STATE.note(KEY, False)
    captures = []

    def given(turn):
        if turn == 5:
            server.holder = "regular-1"
            STATE.note(KEY, True)

    watch(incoming, lambda _stop: captures.append(server.live), until=lambda: bool(captures), on_tick=given)
    assert captures[:1] == [True]


@pytest.mark.parametrize("incoming", [False, True])
def test_a_refused_activation_is_not_captured(watch, server, incoming):
    """The channel moved and this worker has not heard yet."""
    server.holder = "cloud-1"
    server.live = True
    captures = []
    watch(incoming, captures.append, until=lambda: not STATE.assigned(KEY))
    assert captures == [] and not STATE.assigned(KEY)
    assert server.live and server.deactivated == []


@pytest.mark.parametrize("incoming", [False, True])
def test_a_capture_that_lost_its_channel_stops_and_leaves_the_stream_live(watch, server, storage, incoming):
    stopped = []

    def capture(stop):
        assert not stop.is_set()
        server.holder = "cloud-1"  # our time for the first line ran out
        storage.get_incoming_urls(KEY)
        stopped.append(stop.is_set())

    watch(incoming, capture, until=lambda: bool(stopped))
    assert stopped == [True]
    assert server.live and server.deactivated == []


def test_a_capture_with_lines_is_ended_as_before(watch, server, processor):
    def capture(stop):
        chunk(processor)
        server.holder = "cloud-1"
        STATE.note(KEY, False)
        assert not stop.is_set()

    watch(False, capture, until=lambda: bool(server.deactivated))
    assert len(server.lines) == 1 and len(server.deactivated) == 1


def test_a_refused_line_stops_the_capture(storage, server, processor):
    begin(storage)
    server.holder = server.owner = "cloud-1"
    stop = stop_event()
    chunk(processor)
    assert stop.is_set() and server.lines == []


def test_an_assignment_event_is_followed_up(storage, server, mocker):
    mocker.patch.object(stream_watcher, "Thread", side_effect=lambda *a, **k: MagicMock())
    sw = StreamWatcher()
    server.holder = "cloud-1"

    def poll(_keys, _since, _wait):
        sw.stop_event.set()
        return {KEY: ["assignment"]}, 5

    mocker.patch.object(storage, "poll_events", side_effect=poll)
    sw._events_listener([KEY])
    assert not STATE.assigned(KEY)


def test_nothing_is_watched_before_the_first_heartbeat_was_answered(storage, server, mocker):
    order = []
    mocker.patch.object(stream_watcher, "Thread", side_effect=lambda *a, **k: MagicMock())
    sw = StreamWatcher()
    sw.add(KEY, [URL])
    sw.ready_event.set()
    sw.watcher_threads[0].start.side_effect = lambda: order.append("watch")
    reporter = StatusReporter(threading.Event())
    reporter.session = server.session()
    mocker.patch.object(reporter, "send_status", side_effect=lambda: order.append("beat"))
    sw.start(on_ready=reporter.start_and_wait)
    reporter.stop_event.set()
    assert order[:2] == ["beat", "watch"]
