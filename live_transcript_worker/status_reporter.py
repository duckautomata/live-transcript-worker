import logging
import os
import threading

import requests

from live_transcript_worker.config import Config, server_headers
from live_transcript_worker.worker_state import STATE

logger = logging.getLogger(__name__)


class StatusReporter(threading.Thread):
    def __init__(self, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.stop_event = stop_event
        self.server_config = Config.get_server_config()
        self.enable_request = self.server_config.get("enabled", False)
        self.base_url = self.server_config.get("url", "http://localhost:8080")
        self.headers = server_headers(self.server_config)
        # Set once the first heartbeat was answered or failed, or none will be sent.
        self.first_beat = threading.Event()

        # Initialize persistent requests Session
        self.session = requests.Session()
        self.session.headers.update(self.headers)

    def start_and_wait(self, timeout: float = 15):
        """Starts the heartbeats and waits for the first answer, which says which
        channels are this worker's. Until then every one would be watched."""
        self.start()
        self.first_beat.wait(timeout)

    def run(self):
        if self.enable_request is False:
            self.first_beat.set()
            logger.info("[StatusReporter] Request disabled - skipping status reporter.")
            return
        logger.info("[StatusReporter] Starting status reporter thread")
        while not self.stop_event.is_set():
            try:
                self.send_status()
            except Exception as e:
                logger.error(f"[StatusReporter] Error sending status: {e}")
            self.first_beat.set()

            # Wait for 60 seconds or until stop event is set
            if self.stop_event.wait(60):
                break

        logger.info("[StatusReporter] Stopping status reporter thread")

    def send_status(self):
        version = os.getenv("APP_VERSION", "local")
        build_time = os.getenv("BUILD_DATE", "unknown")

        streamers = Config.get_all_streamers_config()
        # Only the channels being watched: the server gives a channel to a worker
        # that lists it here.
        keys: list[str] = [s.get("key") for s in streamers if s.get("key") and s.get("active", True)]  # type: ignore

        payload = {"version": version, "build_time": build_time, "keys": keys}
        if STATE.problem:
            payload["problem"] = STATE.problem

        try:
            response = self.session.post(
                f"{self.base_url}/status",
                json=payload,
                timeout=(5, 10),  # (connect timeout, read timeout)
            )
            if response.status_code != 200:
                logger.warning(f"[StatusReporter] Server returned {response.status_code}: {response.text}")
                return
            self._read_answer(response, keys)
        except requests.RequestException as e:
            logger.error(f"[StatusReporter] Network error sending status: {e}")

    @staticmethod
    def _read_answer(response: requests.Response, keys: list[str]):
        """Records which channels are this worker's. An older server answers in
        plain text, which says nothing."""
        try:
            channels = response.json()["channels"]
            told = {key: bool(channels[key]["assigned"]) for key in keys if key in channels}
        except (ValueError, TypeError, KeyError):
            return
        for key, assigned in told.items():
            STATE.note(key, assigned)
