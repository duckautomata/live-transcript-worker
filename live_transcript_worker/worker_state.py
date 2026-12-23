"""What this worker may work on, and whether it is able to.

Several workers can list the same channel; the server gives it to one of them
and keeps the others as backups. It says which in the answer to every heartbeat
and queue read, and refuses the rest with 423. The threads that talk to the
server record it here, and the watchers and the processor act on it.

The first line the server accepts makes a stream this worker's until the stream
ends. Before that it can be given to a backup, which is what happens when this
worker cannot start it.
"""

import logging
import threading

logger = logging.getLogger(__name__)


class WorkerState:
    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        self._assigned: dict[str, bool] = {}
        self._current: dict[str, str] = {}  # the stream each channel is capturing
        self._captures: dict[str, int] = {}  # how many captures each channel has begun
        self._landed: dict[str, str] = {}  # the last stream the server holds a line of from us
        self._refused: dict[str, str] = {}  # the last stream that is not ours
        # Why nothing can be transcribed, for the heartbeat; empty for nothing.
        self.problem = ""

    # ---------------------------------------------------------- channels

    def assigned(self, key: str) -> bool:
        """Whether the channel is ours. One nothing was said about is: the
        server is from before assignments, or has not answered yet, and it
        refuses what it must either way."""
        return self._assigned.get(key, True)

    def note(self, key: str, assigned: bool):
        """Records what the server just said about a channel."""
        with self._lock:
            if self._assigned.get(key) == assigned:
                return
            self._assigned[key] = assigned
        if assigned:
            logger.info(f"[{key}] this worker has the channel")
        else:
            logger.info(f"[{key}] this worker does not have the channel. Standing by as a backup")

    # ----------------------------------------------------------- streams

    def begin(self, key: str, stream_id: str, landed: bool):
        """A capture starts. landed: the stream already has lines from us."""
        with self._lock:
            self._current[key] = stream_id
            self._captures[key] = self._captures.get(key, 0) + 1
            self._refused.pop(key, None)
            if landed:
                self._landed[key] = stream_id

    def end(self, key: str):
        with self._lock:
            self._current.pop(key, None)

    def capture_number(self, key: str) -> int:
        """Tells one capture of a channel from the next."""
        return self._captures.get(key, 0)

    def land(self, key: str, stream_id: str):
        """The server accepted a line of the stream."""
        with self._lock:
            self._landed[key] = stream_id

    def has_landed(self, key: str, stream_id: str) -> bool:
        return self._landed.get(key) == stream_id

    def refuse(self, key: str, stream_id: str):
        """The stream is not ours: the server said so, or we cannot start it."""
        with self._lock:
            self._refused[key] = stream_id
        self.note(key, False)

    def may_send(self, key: str, stream_id: str) -> bool:
        """Whether a line of the stream may be sent."""
        if self._refused.get(key) == stream_id:
            return False
        return self.has_landed(key, stream_id) or self.assigned(key)

    def lost(self, key: str) -> bool:
        """Whether there is nothing on the channel for us to do: it is another
        worker's, apart from a stream that has our lines."""
        stream_id = self._current.get(key)
        if stream_id is None:
            return not self.assigned(key)
        return not self.may_send(key, stream_id)


STATE = WorkerState()
