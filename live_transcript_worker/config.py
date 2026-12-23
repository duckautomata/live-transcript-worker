import logging
import os
import re
import sys
from typing import Any

import yaml

logger = logging.getLogger(__name__)

_WORKER_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def worker_name(server_config: dict[str, Any]) -> str:
    """This worker's name on the server, empty when it has none."""
    return str(server_config.get("worker_name") or "").strip()


def valid_worker_name(name: str) -> bool:
    return _WORKER_NAME.fullmatch(name) is not None


def server_headers(server_config: dict[str, Any]) -> dict[str, str]:
    """The headers every request to the server carries."""
    headers = {"X-API-Key": str(server_config.get("apiKey") or "").strip()}
    name = worker_name(server_config)
    if name:
        headers["X-Worker-ID"] = name
    return headers


class Config:
    config_filename = "config.yaml"

    @staticmethod
    def get_config() -> dict[str, Any] | None:
        project_root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        config_path = os.path.join(project_root_dir, "config", Config.config_filename)
        try:
            with open(config_path, encoding="utf-8") as f:
                config_data = yaml.safe_load(f)
                return config_data
        except FileNotFoundError:
            logger.critical(f"Configuration file '{Config.config_filename}' not found.")
            sys.exit(1)
        except yaml.YAMLError as e:
            logger.critical(f"Error parsing YAML file '{Config.config_filename}': {e}")
            sys.exit(1)
        except ImportError:
            logger.critical("PyYAML library not found for loading. Please install it: pip install PyYAML")
            sys.exit(1)
        except Exception as e:
            logger.critical(f"An error occurred while loading the config: {e}")
            sys.exit(1)

    @staticmethod
    def get_server_config() -> dict[str, Any]:
        config_data = Config.get_config()
        if not config_data:
            logger.error("Error: Cannot search in empty or invalid configuration.")
            return {}

        return config_data.get("server", {})

    @staticmethod
    def get_transcription_config() -> dict[str, Any]:
        config_data = Config.get_config()
        if not config_data:
            logger.error("Error: Cannot search in empty or invalid configuration.")
            return {}

        return config_data.get("transcription", {})

    @staticmethod
    def get_all_streamers_config() -> list[dict[str, Any]]:
        config_data = Config.get_config()
        if not config_data:
            logger.error("Error: Cannot search in empty or invalid configuration.")
            return []

        return config_data.get("streamers", [])

    @staticmethod
    def get_streamer_config(key: str) -> dict[str, Any]:
        config_data = Config.get_config()
        if not config_data:
            logger.error("Error: Cannot search in empty or invalid configuration.")
            return {}

        streamer_list = config_data.get("streamers", [])

        if not isinstance(streamer_list, list):
            logger.warning("'streamers' key in config is not a list.")
            return {}

        for streamer in streamer_list:
            if isinstance(streamer, dict) and "key" in streamer and streamer["key"] == key:
                return streamer

        return {}

    @staticmethod
    def get_id_blacklist_config() -> list[str]:
        config_data = Config.get_config()
        if not config_data:
            logger.error("Error: Cannot search in empty or invalid configuration.")
            return []

        return config_data.get("id_blacklist", [])
