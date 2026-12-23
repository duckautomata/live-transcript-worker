import contextlib
import logging
import marshal
import os
import queue
import re
import shutil
import threading
import time
from datetime import datetime
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from live_transcript_worker.config import Config, server_headers
from live_transcript_worker.custom_types import MediaUploadObject, StreamInfoObject
from live_transcript_worker.worker_state import STATE

logger = logging.getLogger(__name__)


class SingletonMeta(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            instance = super().__call__(*args, **kwargs)
            cls._instances[cls] = instance
        return cls._instances[cls]


class Storage(metaclass=SingletonMeta):
    """
    Storage Singleton used to communicate with the server
    """

    def __init__(self):
        server_config = Config.get_server_config()
        self.__enable_request = server_config.get("enabled", False)
        self.__headers = server_headers(server_config)
        self.__base_url = server_config.get("url", "http://localhost:8080")

        # Initialize persistent requests Session
        self.session = requests.Session()
        self.session.headers.update(self.__headers)

        retry_strategy = Retry(
            total=3,
            backoff_factor=2,  # 2, 4, 8
            status_forcelist=[400, 404, 502, 503, 504],  # 500 excluded: application errors are not retried
            allowed_methods=["GET", "POST"],
        )
        adapter = HTTPAdapter(
            max_retries=retry_strategy,
            pool_connections=4,
            pool_maxsize=10,
        )
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        # Separate session for the /events long poll, without the retry
        # adapter: the events listener loop does its own retry/backoff, and
        # stacked urllib3 retries on a request that is intentionally held open
        # for ~25s would block for minutes.
        self.longpoll_session = requests.Session()
        self.longpoll_session.headers.update(self.__headers)

        self.__base_url_session = self.__base_url

        self.__upload_queue: queue.Queue[MediaUploadObject] = queue.Queue()
        self._process_old_queue_files()
        threading.Thread(target=self._media_upload_worker, daemon=True).start()

    def create_paths(self, key: str):
        marshal_path = os.path.dirname(self._get_marshal_file(key))
        transcript_path = os.path.dirname(self._get_transcript_file(key))
        queue_path = self._get_queue_folder(key)
        if marshal_path:
            os.makedirs(marshal_path, exist_ok=True)
        if transcript_path:
            os.makedirs(transcript_path, exist_ok=True)
        if queue_path:
            os.makedirs(queue_path, exist_ok=True)

    def activate(self, info: StreamInfoObject) -> bool:
        """Sets the active id to the stream provided and sends new info to server.
        If this is a new stream:
            then we reset the current state to the stream provided. And set status to live
        Else:
            We just update the title, start time, and set status to live.

        Args:
            info (StreamInfoObject): stream info we want to activate.

        Returns: False when the server says another worker has the stream, so it
        must not be captured. True otherwise, also when the server could not be
        reached: a later line brings it up to date.
        """
        start_time = time.time()
        active_id = self._get_active_id(info.key)
        if info.stream_id != active_id:
            logger.info(f"[{info.key}][activate] New stream id. Resetting data")
            self._dict_to_file(
                info.key,
                {
                    "streamId": info.stream_id,
                    "streamTitle": info.stream_title,
                    "startTime": info.start_time,
                    "mediaType": info.media_type,
                    "isLive": True,
                    "transcript": [],
                },
            )
            if not self.__enable_request:
                # request disabled, so we reset the local file
                with open(self._get_transcript_file(info.key), "w") as f:
                    f.write(f"Activating stream {info.stream_title} [{info.stream_id}] started at [{info.start_time}]\n")

            # Clear upload queue and delete queue files
            while not self.__upload_queue.empty():
                try:
                    self.__upload_queue.get_nowait()
                    self.__upload_queue.task_done()
                except queue.Empty:
                    break
            self._clear_queue_folder(info.key)

        else:
            logger.info(f"[{info.key}][activate] Same stream id. Updating isLive")
            data = self._file_to_dict(info.key)
            data["isLive"] = True
            data["streamTitle"] = info.stream_title
            data["startTime"] = info.start_time
            self._dict_to_file(info.key, data)

        if self.__enable_request:
            logger.debug(
                f"[{info.key}][activate] sending request id={info.stream_id} title={info.stream_title} startTime={info.start_time} mediaType={info.media_type}"
            )
            storage_time = time.time() - start_time
            try:
                # Using persistent session
                response = self._post_with_retry(
                    f"{self.__base_url_session}/{info.key}/activate?id={quote(info.stream_id)}&title={quote(info.stream_title)}&startTime={quote(info.start_time)}&mediaType={quote(info.media_type)}",
                    timeout=(5, 10),  # (connect timeout, read timeout)
                )
                storage_time = time.time() - start_time
                if response.status_code == 423:
                    logger.info(f"[{info.key}][activate][{(storage_time):.3f}] not capturing {info.stream_id}: {response.text.strip()}")
                    STATE.refuse(info.key, info.stream_id)
                    self.set_not_live(info.key)
                    return False
                if response.status_code not in (200, 208):
                    logger.warning(
                        f"[{info.key}][activate][{(storage_time):.3f}] Relay did not accept activation request. Response: {response.status_code} {response.text}"
                    )
                else:
                    logger.info(f"[{info.key}][activate][{(storage_time):.3f}] Stream {info.stream_id} successfully activated")
            except requests.RequestException as e:
                logger.error(f"[{info.key}][activate][{(storage_time):.3f}] Unable to send activation request to relay: {e}")
        return True

    def set_not_live(self, key: str):
        """Records locally that the stream is over, without telling the server:
        for a stream that is another worker's to end."""
        data = self._file_to_dict(key)
        data["isLive"] = False
        self._dict_to_file(key, data)

    def active_stream(self, key: str) -> str:
        """The id of the stream the channel's lines are for."""
        return self._get_active_id(key)

    def has_lines(self, key: str) -> bool:
        """Whether the channel's current stream has lines from this worker."""
        return bool(self._file_to_dict(key).get("transcript"))

    def deactivate(self, key: str, stream_id: str):
        """Sets stream status to not live if the stream id is the same as the current active id. Then sends new info to server.

        Args:
            key (str): server key
            stream_id (str): the id of the stream
        """
        start_time = time.time()
        data = self._file_to_dict(key)
        data["isLive"] = False
        self._dict_to_file(key, data)

        if self.__enable_request and stream_id != "":
            storage_time = time.time() - start_time
            try:
                response = self._post_with_retry(
                    f"{self.__base_url_session}/{key}/deactivate?id={quote(stream_id)}",
                    timeout=(5, 10),  # (connect timeout, read timeout)
                )
                storage_time = time.time() - start_time
                if response.status_code not in (200, 208):  # 208: over already, or another worker's
                    logger.warning(
                        f"[{key}][deactivate][{(storage_time):.3f}] Relay did not accept deactivation request. Response: {response.status_code} {response.text}"
                    )
                else:
                    logger.info(f"[{key}][deactivate][{(storage_time):.3f}] Stream {stream_id} successfully deactivated")
            except requests.RequestException as e:
                logger.error(f"[{key}][deactivate][{(storage_time):.3f}] Unable to send deactivation request to relay: {e}")
        else:
            # local only, so we should log
            logger.info(f"[{key}][deactivate] Stream {stream_id} successfully deactivated")

    def add_new_line(self, key: str, line: dict, raw_bytes: bytes | None):
        """Sends new line transcript to the server. Automatically sets the line id to the next number.
        If the server is out of sync, and responds with 409, then we call sync_server to reset the servers state.

        Args:
            key (str): server key
            line (dict): {'id': -1, 'timestamp': 123, 'segments': [{'timestamp' 123, 'text': 'abc'}]}
            raw_bytes (bytes | None): the raw media binary. The type of media is determined by what the stream was activated with. If None, then no media is uploaded.
        """
        storage_start_time = time.time()
        data = self._file_to_dict(key)
        transcript: list = data["transcript"]
        stream_id: str = data["streamId"]
        last_id = -1
        if len(transcript) > 0:
            last_id = transcript[-1]["id"]
        line["id"] = last_id + 1
        transcript.append(line)
        data["transcript"] = transcript
        self._dict_to_file(key, data)

        if self.__enable_request:
            storage_time = time.time() - storage_start_time
            try:
                response = self._post_with_retry(
                    f"{self.__base_url_session}/{key}/line/{stream_id}",
                    json=line,
                    timeout=(5, 10),  # (connect timeout, read timeout)
                )
                storage_time = time.time() - storage_start_time
                if response.status_code == 409:
                    self.sync_server(key, data)
                    # Add media to queue after sync so that this line's media doesn't get missed.
                    if STATE.may_send(key, stream_id):
                        self._enqueue_media(key, stream_id, line["id"], raw_bytes)
                elif response.status_code == 423:
                    logger.warning(f"[{key}][add_new_line] stream {stream_id} is another worker's. Stopping its capture")
                    STATE.refuse(key, stream_id)
                elif response.status_code != 200:
                    logger.warning(
                        f"[{key}][add_new_line][{(storage_time):.3f}] Relay did not accept line request. Response: {response.status_code} {response.text}"
                    )
                else:
                    logger.debug(f"[{key}][add_new_line][{(storage_time):.3f}] successfully sent {line}")
                    STATE.land(key, stream_id)
                    # We need to enqueue after the line is sent so that the server bc the server needs the line to exist before it can add the media
                    self._enqueue_media(key, stream_id, line["id"], raw_bytes)
            except requests.RequestException as e:
                logger.error(f"Unable to send line request to relay: {e}")
        else:
            # request disabled, so we append new line to local file
            line_text = []
            line_time = line["timestamp"]
            start_time = int(data.get("startTime", "0"))
            if "segments" in line:
                for segment in line["segments"]:
                    if "text" in segment:
                        line_text.append(segment["text"])
            total_seconds = line_time - start_time
            hours = total_seconds // 3600
            remaining_seconds = total_seconds % 3600
            minutes = remaining_seconds // 60
            seconds = remaining_seconds % 60
            timestamp = (
                f"{hours:02d}:{minutes:02d}:{seconds:02d}"
                if start_time > 0
                else f"{datetime.fromtimestamp(line_time - start_time).strftime('%H:%M:%S')}"
            )
            with open(self._get_transcript_file(key), "a") as f:
                f.write(f"[{timestamp}] {' '.join(line_text)}\n")
            storage_time = time.time() - storage_start_time
            logger.debug(f"[{key}][add_new_line][{(storage_time):.3f}] successfully wrote {line}")
            STATE.land(key, stream_id)

    def poll_events(self, keys: list[str], since: int, wait_seconds: int) -> tuple[dict[str, list[str]], int] | None:
        """Long-polls the server's GET /events endpoint for pending worker
        signals across all keys at once. The server holds the request open for
        up to wait_seconds and answers as soon as a signal is posted.

        Returns ({key: ["incoming" | "restart" | "assignment", ...]}, cursor) on success —
        the cursor must be echoed back as `since` on the next call so already
        reported incoming URLs aren't reported again. Returns ({}, since) when
        nothing was pending (204), and None when the request failed or the
        server doesn't support /events, so the caller can fall back to legacy
        interval polling.
        """
        if not self.__enable_request:
            return None

        start_time = time.time()
        try:
            response = self.longpoll_session.get(
                f"{self.__base_url_session}/events",
                params={"channels": ",".join(keys), "since": since, "wait": wait_seconds},
                timeout=(5, wait_seconds + 10),
            )
            elapsed = time.time() - start_time
            if response.status_code == 200:
                body = response.json()
                events = body.get("events", {}) or {}
                logger.debug(f"[poll_events][{elapsed:.3f}] received events: {events}")
                return events, int(body.get("cursor", since))
            if response.status_code == 204:
                return {}, since
            if response.status_code == 403:
                logger.error(f"[poll_events][{elapsed:.3f}] 403 forbidden — check apiKey in config")
            elif response.status_code == 404:
                logger.error(
                    f"[poll_events][{elapsed:.3f}] 404 not found — server does not support /events; falling back to interval polling"
                )
            else:
                logger.warning(f"[poll_events][{elapsed:.3f}] unexpected response: {response.status_code} {response.text}")
        except requests.RequestException as e:
            logger.error(f"[poll_events] request error: {e}")

        return None

    def get_incoming_urls(self, key: str) -> list[str]:
        """Fetches the list of pending stream URLs from the server's /incoming queue.
        Returns the URLs ordered oldest first, or [] if requests are disabled or the
        call fails. The endpoint is idempotent — call DELETE explicitly to remove.
        The answer also says whether the channel is this worker's, which is recorded.
        """
        if not self.__enable_request:
            return []

        start_time = time.time()
        try:
            response = self.session.get(
                f"{self.__base_url_session}/{key}/incoming",
                timeout=(5, 10),
            )
            elapsed = time.time() - start_time
            if response.status_code == 200:
                body = response.json()
                urls = body.get("urls", [])
                if isinstance(body.get("assigned"), bool):
                    STATE.note(key, body["assigned"])
                if urls:
                    logger.debug(f"[{key}][get_incoming_urls][{elapsed:.3f}] received {len(urls)} URL(s)")
                return urls
            elif response.status_code == 403:
                logger.error(f"[{key}][get_incoming_urls][{elapsed:.3f}] 403 forbidden — check apiKey in config")
            elif response.status_code == 404:
                logger.error(f"[{key}][get_incoming_urls][{elapsed:.3f}] 404 not found — '{key}' is not configured on the server")
            else:
                logger.warning(f"[{key}][get_incoming_urls][{elapsed:.3f}] unexpected response: {response.status_code} {response.text}")
        except requests.RequestException as e:
            logger.error(f"[{key}][get_incoming_urls] request error: {e}")

        return []

    def delete_incoming_url(self, key: str, url: str) -> bool:
        """Removes a URL from the server's /incoming queue. Returns True on 204
        (removed) or 404 (already gone — DELETE is idempotent on the server side).
        Returns True when requests are disabled so callers can use this as a
        fire-and-forget signal.
        """
        if not self.__enable_request:
            return True

        start_time = time.time()
        try:
            response = self.session.delete(
                f"{self.__base_url_session}/{key}/incoming",
                params={"url": url},
                timeout=(5, 10),
            )
            elapsed = time.time() - start_time
            if response.status_code == 204:
                logger.info(f"[{key}][delete_incoming_url][{elapsed:.3f}] removed {url}")
                return True
            if response.status_code == 404:
                logger.debug(f"[{key}][delete_incoming_url][{elapsed:.3f}] {url} already gone (404)")
                return True
            if response.status_code == 423:
                logger.info(f"[{key}][delete_incoming_url][{elapsed:.3f}] {url} is another worker's to remove")
                STATE.note(key, False)
                return True
            if response.status_code == 403:
                logger.error(f"[{key}][delete_incoming_url][{elapsed:.3f}] 403 forbidden — check apiKey in config")
            else:
                logger.warning(f"[{key}][delete_incoming_url][{elapsed:.3f}] unexpected response: {response.status_code} {response.text}")
        except requests.RequestException as e:
            logger.error(f"[{key}][delete_incoming_url] request error: {e}")

        return False

    def is_restart_requested(self, key: str) -> bool:
        """Polls the server's /{key}/restart endpoint for a pending restart request.
        Returns True when the operator has POSTed a restart for this key, False
        otherwise (including disabled requests, network errors, 403/404, or no
        pending request).
        """
        if not self.__enable_request:
            return False

        start_time = time.time()
        try:
            response = self.session.get(
                f"{self.__base_url_session}/{key}/restart",
                timeout=(5, 10),
            )
            elapsed = time.time() - start_time
            if response.status_code == 200:
                return bool(response.json().get("pending", False))
            elif response.status_code == 423:
                logger.debug(f"[{key}][is_restart_requested][{elapsed:.3f}] the channel is another worker's")
            elif response.status_code == 403:
                logger.error(f"[{key}][is_restart_requested][{elapsed:.3f}] 403 forbidden — check apiKey in config")
            elif response.status_code == 404:
                logger.error(f"[{key}][is_restart_requested][{elapsed:.3f}] 404 not found — '{key}' is not configured on the server")
            else:
                logger.warning(f"[{key}][is_restart_requested][{elapsed:.3f}] unexpected response: {response.status_code} {response.text}")
        except requests.RequestException as e:
            logger.error(f"[{key}][is_restart_requested] request error: {e}")

        return False

    def delete_restart_request(self, key: str) -> bool:
        """Clears the server's pending restart for this key after the worker has
        acknowledged it. The server treats this DELETE as idempotent; 404 means
        there was nothing to clear and is not an error.

        Per the server contract, if a fresh POST races between our GET and this
        DELETE, the DELETE wins — operators can re-POST if their signal is lost.
        """
        if not self.__enable_request:
            return True

        start_time = time.time()
        try:
            response = self.session.delete(
                f"{self.__base_url_session}/{key}/restart",
                timeout=(5, 10),
            )
            elapsed = time.time() - start_time
            if response.status_code in (200, 204, 404, 423):  # 423: another worker's to handle
                logger.info(f"[{key}][delete_restart_request][{elapsed:.3f}] cleared")
                return True
            if response.status_code == 403:
                logger.error(f"[{key}][delete_restart_request][{elapsed:.3f}] 403 forbidden — check apiKey in config")
            else:
                logger.warning(
                    f"[{key}][delete_restart_request][{elapsed:.3f}] unexpected response: {response.status_code} {response.text}"
                )
        except requests.RequestException as e:
            logger.error(f"[{key}][delete_restart_request] request error: {e}")

        return False

    def start_failed(self, key: str, reason: str) -> bool:
        """Tells the server this worker cannot start the channel's live stream,
        so that a backup gets it now rather than when our time for the first line
        runs out. Returns False when the server is from before assignments: it
        has no backups, so the stream stays ours.
        """
        if not self.__enable_request:
            return False
        try:
            # No retry adapter: a server that does not know the call answers 404,
            # which the adapter would retry for 14 seconds.
            response = self.longpoll_session.post(
                f"{self.__base_url_session}/{key}/start_failed",
                json={"reason": reason[:300]},
                timeout=(5, 10),
            )
            return response.status_code not in (404, 405)
        except requests.RequestException as e:
            logger.error(f"[{key}][start_failed] request error: {e}")
            return True

    def sync_server(self, key: str, data):
        """Called when the server is out of sync and we need to reset the servers state.
        This will send the entire current state to the server. Forcing it to reset to it.

        Args:
            key (str): server key
            data (_type_): current state for the given key
        """
        start_time = time.time()
        if self.__enable_request:
            storage_time = time.time() - start_time
            try:
                response = self._post_with_retry(
                    f"{self.__base_url_session}/{key}/sync",
                    json=data,
                    timeout=(5, 30),  # (connect timeout, read timeout)
                )
                storage_time = time.time() - start_time
                if response.status_code == 423:
                    logger.warning(f"[{key}][sync_server] stream {data['streamId']} is another worker's. Stopping its capture")
                    STATE.refuse(key, data["streamId"])
                elif response.status_code != 200:
                    logger.warning(
                        f"[{key}][sync_server][{(storage_time):.3f}] Relay did not accept sync request. Response: {response.status_code} {response.text}"
                    )
                else:
                    logger.info(f"[{key}][sync_server][{(storage_time):.3f}] Uploaded entire state to server")
                    STATE.land(key, data["streamId"])
            except requests.RequestException as e:
                logger.error(f"[{key}][sync_server][{(storage_time):.3f}] Unable to send sync request to relay: {e}")

    def _get_marshal_file(self, key: str):
        project_root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        marshal_path = os.path.join(project_root_dir, "tmp", key, "data.marshal")
        return marshal_path

    def _get_transcript_file(self, key: str):
        project_root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        transcript_path = os.path.join(project_root_dir, "tmp", key, "transcript.text")
        return transcript_path

    def _get_queue_folder(self, key: str):
        project_root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        queue_path = os.path.join(project_root_dir, "tmp", key, "queue")
        return queue_path

    def _get_active_id(self, key: str) -> str:
        initial_state = self._file_to_dict(key)
        return initial_state["streamId"]

    def _file_to_dict(self, key: str) -> dict:
        data = {"streamId": ""}
        try:
            with open(self._get_marshal_file(key), "rb") as file:
                data = marshal.load(file)
        except Exception:
            pass

        return data

    def _dict_to_file(self, key: str, data: dict):
        # Serialize the dictionary to a file
        try:
            with open(self._get_marshal_file(key), "wb") as file:
                marshal.dump(data, file)
        except Exception:
            pass

    def _enqueue_media(self, key: str, stream_id: str, line_id: int, raw_bytes: bytes | None):
        """Saves media to disk and enqueues it for upload.

        Uses an atomic write (write to .tmp then rename) so that a process killed
        mid-write never leaves a partial .bin file on disk. _process_old_queue_files
        only picks up .bin files, so orphaned .tmp files are silently ignored on
        the next startup.
        """

        if not raw_bytes or len(raw_bytes) == 0:
            return

        queue_folder = self._get_queue_folder(key)
        media_path = os.path.join(queue_folder, f"media_stream_id={stream_id} line_id={line_id}.bin")
        tmp_path = media_path + ".tmp"
        try:
            with open(tmp_path, "wb") as f:
                f.write(raw_bytes)
            os.replace(tmp_path, media_path)  # atomic on the same filesystem
            new_media = MediaUploadObject(key, stream_id, line_id, media_path)
            self.__upload_queue.put(new_media)
        except Exception as e:
            logger.error(f"[{key}][enqueue_media] Error saving media to disk: {e}")
            with contextlib.suppress(OSError):
                os.remove(tmp_path)

    def _clear_queue_folder(self, key):
        """Clears the queue folder for the given key. First deletes the folder then recreates it"""
        queue_folder = self._get_queue_folder(key)
        logger.debug(f"[{key}][clear_queue_folder] clearing queue folder {queue_folder}")

        if os.path.exists(queue_folder):
            try:
                shutil.rmtree(queue_folder)
            except OSError as e:
                logger.error(f"[{key}][clear_queue_folder] Error deleting queue folder {queue_folder}: {e}")
            except Exception as e:
                logger.error(f"[{key}][clear_queue_folder] unknown error deleting queue foler {queue_folder}: {e}")

        # Recreate the empty folder
        try:
            os.makedirs(queue_folder)
        except OSError as e:
            logger.error(f"[{key}][clear_queue_folder] Error recreating queue folder {queue_folder}: {e}")
        except Exception as e:
            logger.error(f"[{key}][clear_queue_folder] unknown error recreating queue foler {queue_folder}: {e}")

        logger.debug(f"[{key}][clear_queue_folder] successfully cleared queue folder")

    def _media_upload_worker(self):
        while True:
            item = self.__upload_queue.get()
            start_time = time.time()
            if os.path.exists(item.path):
                if self.__enable_request:
                    try:
                        logger.debug(f"[{item.key}][upload_media][{item.stream_id}][{item.id}] uploading media")
                        with open(item.path, "rb") as f:
                            files = {"file": f}
                            response = self._post_with_retry(
                                f"{self.__base_url_session}/{item.key}/media/{item.stream_id}/{item.id}",
                                files=files,
                                timeout=(5, 60),  # (connect timeout, read timeout)
                            )
                            logger.debug(
                                f"[{item.key}][upload_media][{item.stream_id}][{item.id}] media upload response: {response.status_code} {response.text}"
                            )
                        storage_time = time.time() - start_time
                        if response.status_code == 500:
                            logger.error(
                                f"[{item.key}][upload_media][{item.id}][{(storage_time):.3f}] Server error on media upload — dropping file and moving on. Response: {response.text}"
                            )
                        elif response.status_code != 200:
                            logger.warning(
                                f"[{item.key}][upload_media][{item.id}][{(storage_time):.3f}] Relay did not accept media upload. Response: {response.status_code} {response.text}"
                            )
                        else:
                            logger.debug(f"[{item.key}][upload_media][{item.id}][{(storage_time):.3f}] successfully uploaded media")
                    except Exception as e:
                        logger.error(f"[{item.key}][upload_media][{item.id}] Error uploading media: {e}")

                # Delete file after attempt
                try:
                    os.remove(item.path)
                except Exception as e:
                    logger.error(f"[{item.key}][upload_media][{item.id}] Error deleting file {item.path}: {e}")

            self.__upload_queue.task_done()

    def _process_old_queue_files(self):
        """Processes old files in the queue folder and adds them to the upload queue in BFS order."""
        streamers = Config.get_all_streamers_config()
        if not streamers:
            return

        all_keys_files: dict[str, list[tuple[int, str, str]]] = {}
        for streamer in streamers:
            key: str | None = streamer.get("key")
            if not key:
                continue
            queue_folder: str = self._get_queue_folder(key)
            if not os.path.exists(queue_folder) or not os.path.isdir(queue_folder):
                continue

            files: list[tuple[int, str, str]] = []
            for filename in os.listdir(queue_folder):
                if filename.startswith("media_") and filename.endswith(".bin"):
                    try:
                        pattern = r"media_stream_id=(.*)\sline_id=(.*)\.bin"
                        match = re.search(pattern, filename)
                        if match:
                            stream_id = match.group(1)
                            line_id = int(match.group(2))
                            files.append(
                                (
                                    line_id,
                                    stream_id,
                                    os.path.join(queue_folder, filename),
                                )
                            )
                    except ValueError:
                        continue

            if files:
                files.sort()  # Sort by line_id to ensure order within each key
                all_keys_files[key] = files

        if not all_keys_files:
            return

        # Interleave files from different keys (BFS-like ordering)
        sorted_keys = sorted(all_keys_files.keys())
        max_files = max(len(f) for f in all_keys_files.values())

        for i in range(max_files):
            for key in sorted_keys:
                if i < len(all_keys_files[key]):
                    line_id, stream_id, path = all_keys_files[key][i]
                    logger.info(f"[{key}][storage] Enqueuing old media file: {path}")
                    self.__upload_queue.put(MediaUploadObject(key, stream_id, line_id, path))

    def wait_for_uploads(self, timeout: float = 30):
        """Waits for the upload queue to be empty.

        Args:
            timeout (float): Max time to wait in seconds. Defaults to 30.
        """
        logger.info(f"[storage] Waiting up to {timeout}s for uploads to finish...")
        end_time = time.time() + timeout
        # Sleep to give _enqueue_media enough time to write any files to disk and enqueue them.
        time.sleep(3)
        while not self.__upload_queue.empty():
            if time.time() > end_time:
                logger.warning("[storage] Timeout waiting for uploads to finish.")
                return
            time.sleep(0.5)
        logger.info("[storage] All uploads finished.")

    def _post_with_retry(self, url: str, **kwargs):
        max_attempts = 3
        last_exc = requests.RequestException()
        for attempt in range(1, max_attempts + 1):
            try:
                response = self.session.post(url, **kwargs)
                if response.status_code in [200, 208, 409, 423, 500] or attempt == max_attempts:
                    return (
                        response  # success, already reported, out of sync, not ours, server error, or last attempt - let caller handle it
                    )
                wait = 2**attempt
                logger.warning(f"Request returned {response.status_code} (attempt {attempt}/{max_attempts}), retrying in {wait}s")
                time.sleep(wait)
            except requests.RequestException as e:
                last_exc = e
                if attempt == max_attempts:
                    raise e
                wait = 2**attempt
                logger.warning(f"Request failed (attempt {attempt}/{max_attempts}), retrying in {wait}s: {e}")
                time.sleep(wait)
        raise last_exc
