"""Track recently played songs."""
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import List, Dict
from platformdirs import user_cache_dir

logger = logging.getLogger(__name__)


# XDG-compliant cache directory
# Can be overridden with RYTMUZ_CACHE_DIR environment variable
DEFAULT_CACHE_ROOT = os.environ.get("RYTMUZ_CACHE_DIR") or user_cache_dir("rytmuz")


def _env_int(name: str, default: int) -> int:
    """Read a positive integer from the environment, falling back on default."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning(f"Ignoring invalid {name}={raw!r}; using {default}")
        return default
    if value <= 0:
        logger.warning(f"Ignoring non-positive {name}={raw!r}; using {default}")
        return default
    return value


class PlayHistory:
    """Manage play history for recent songs."""

    def __init__(self, history_file: str | None = None, max_entries: int | None = None):
        """Initialize play history.

        Args:
            history_file: Path to the history JSON file (defaults to XDG cache dir)
            max_entries: How many recent songs to keep and show (default 50, or
                RYTMUZ_RECENT_COUNT)
        """
        if history_file is None:
            cache_dir = Path(DEFAULT_CACHE_ROOT)
            cache_dir.mkdir(parents=True, exist_ok=True)
            history_file = str(cache_dir / "history.json")

        self.history_file = history_file
        self.max_entries = (
            max_entries if max_entries is not None
            else _env_int("RYTMUZ_RECENT_COUNT", 50)
        )
        self.history: List[Dict] = []
        self.load()

    def load(self) -> None:
        """Load history from file."""
        if os.path.exists(self.history_file):
            try:
                with open(self.history_file, "r") as f:
                    self.history = json.load(f)
            except Exception:
                self.history = []

    def save(self) -> None:
        """Save history to file."""
        try:
            with open(self.history_file, "w") as f:
                json.dump(self.history, f, indent=2)
        except Exception:
            pass

    def add(self, video_data: Dict) -> None:
        """Add a song to history.

        Args:
            video_data: Video metadata dictionary
        """
        entry = {
            "video_id": video_data["video_id"],
            "title": video_data["title"],
            "channel": video_data["channel"],
            "thumbnail_url": video_data["thumbnail_url"],
            "played_at": datetime.now().isoformat(),
        }

        # Remove if already exists (to update position)
        self.history = [h for h in self.history if h["video_id"] != video_data["video_id"]]

        # Add to beginning
        self.history.insert(0, entry)

        # Keep only the most recent entries
        self.history = self.history[:self.max_entries]

        self.save()

    def get_recent(self, count: int | None = None) -> List[Dict]:
        """Get recent songs.

        Args:
            count: Number of recent songs to return; defaults to max_entries.

        Returns:
            List of recent song dictionaries
        """
        limit = self.max_entries if count is None else count
        return self.history[:limit]
