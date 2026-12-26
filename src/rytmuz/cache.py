"""Caching for search results, thumbnails, and downloaded audio files."""
import os
import json
import time
import hashlib
import logging
from pathlib import Path
from typing import Optional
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


class SearchCache:
    """Cache YouTube search results to reduce API quota usage."""

    def __init__(self, cache_dir: str | None = None, ttl: int = 604800, max_entries: int = 100):
        """Initialize search cache.

        Args:
            cache_dir: Directory to store cache data (defaults to XDG cache dir)
            ttl: Time to live in seconds (default: 7 days)
            max_entries: Maximum number of search queries to cache (default: 100)
        """
        if cache_dir is None:
            cache_dir = DEFAULT_CACHE_ROOT
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(exist_ok=True)
        self.cache_file = self.cache_dir / "search_results.json"
        self.cache: dict = {}
        self.ttl = ttl
        self.max_entries = max_entries
        self.load()

    def load(self) -> None:
        """Load cache from disk."""
        if self.cache_file.exists():
            try:
                with open(self.cache_file, "r") as f:
                    self.cache = json.load(f)
            except Exception:
                self.cache = {}

    def save(self) -> None:
        """Save cache to disk."""
        try:
            with open(self.cache_file, "w") as f:
                json.dump(self.cache, f, indent=2)
        except Exception:
            pass

    def get(self, query: str) -> Optional[list]:
        """Get cached search results if available and not expired.

        Args:
            query: Search query string (case-insensitive)

        Returns:
            Cached search results or None if not cached or expired
        """
        # Normalize query to lowercase for case-insensitive matching
        key = query.lower().strip()

        if key in self.cache:
            entry = self.cache[key]
            timestamp = entry.get("timestamp", 0)

            # Check if expired
            if time.time() - timestamp < self.ttl:
                results = entry.get("results")
                logger.info(f"SearchCache hit: '{key}' ({len(results) if results else 0} results)")
                return results

            # Remove expired entry
            logger.debug(f"SearchCache evicted expired entry: '{key}'")
            del self.cache[key]
            self.save()

        logger.debug(f"SearchCache miss: '{key}'")
        return None

    def set(self, query: str, results: list) -> None:
        """Cache search results.

        Args:
            query: Search query string
            results: List of search result dictionaries
        """
        # Normalize query to lowercase for case-insensitive matching
        key = query.lower().strip()

        self.cache[key] = {
            "results": results,
            "timestamp": time.time()
        }
        self.save()
        logger.debug(f"SearchCache set: '{key}' ({len(results)} results)")
        self._enforce_limits()

    def clear_expired(self) -> None:
        """Remove all expired entries from cache."""
        now = time.time()
        expired = [
            query for query, entry in self.cache.items()
            if now - entry.get("timestamp", 0) >= self.ttl
        ]

        for query in expired:
            del self.cache[query]

        if expired:
            self.save()
            logger.info(f"SearchCache cleared {len(expired)} expired entries")

    def _enforce_limits(self) -> None:
        """Remove oldest entries if cache exceeds max_entries."""
        if len(self.cache) <= self.max_entries:
            return

        # Sort by timestamp (LRU)
        sorted_items = sorted(
            self.cache.items(),
            key=lambda x: x[1].get("timestamp", 0)
        )

        # Remove oldest entries until under limit
        num_to_remove = len(self.cache) - self.max_entries
        for query, _ in sorted_items[:num_to_remove]:
            del self.cache[query]

        if num_to_remove > 0:
            logger.info(f"SearchCache evicted {num_to_remove} queries - LRU cleanup")
            self.save()


class ThumbnailCache:
    """Cache raw thumbnail images to avoid repeated downloads."""

    def __init__(
        self,
        cache_dir: str | None = None,
        ttl: int = 604800,
        max_files: int | None = None,
        max_size_mb: int | None = None
    ):
        """Initialize thumbnail cache.

        Args:
            cache_dir: Directory to store cached thumbnails (defaults to XDG cache dir/thumbnails)
            ttl: Time to live in seconds (default: 7 days)
            max_files: Maximum number of files to cache. Defaults to covering
                the recent list (RYTMUZ_RECENT_COUNT) plus the search view, or
                RYTMUZ_THUMB_MAX_FILES.
            max_size_mb: Maximum cache size in megabytes, scaled to match
                max_files so it won't evict before the file cap; or
                RYTMUZ_THUMB_MAX_SIZE_MB.
        """
        if cache_dir is None:
            cache_dir = str(Path(DEFAULT_CACHE_ROOT) / "thumbnails")

        # Auto-scale the file cap so every recent-list thumbnail fits, with
        # headroom for the ~20 results of the current search view. (The 50
        # mirrors the RYTMUZ_RECENT_COUNT default in history.py; even if they
        # drift, the 200 floor covers recent lists up to 150.)
        recent_count = _env_int("RYTMUZ_RECENT_COUNT", 50)
        if max_files is None:
            max_files = _env_int("RYTMUZ_THUMB_MAX_FILES", max(200, recent_count + 50))
        if max_size_mb is None:
            # Thumbnails are small JPEGs (~10-30 KB); budget ~100 KB each so
            # the size cap never bites before the file cap.
            max_size_mb = _env_int("RYTMUZ_THUMB_MAX_SIZE_MB", max(50, max_files // 10))

        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.metadata_file = self.cache_dir / "metadata.json"
        self.metadata: dict = {}
        self.ttl = ttl
        self.max_files = max_files
        self.max_size_bytes = max_size_mb * 1024 * 1024
        self.load_metadata()

    def load_metadata(self) -> None:
        """Load cache metadata from disk."""
        if self.metadata_file.exists():
            try:
                with open(self.metadata_file, "r") as f:
                    self.metadata = json.load(f)
            except Exception:
                self.metadata = {}

    def save_metadata(self) -> None:
        """Save cache metadata to disk."""
        try:
            with open(self.metadata_file, "w") as f:
                json.dump(self.metadata, f, indent=2)
        except Exception:
            pass

    def _get_cache_key(self, url: str) -> str:
        """Generate a cache key from thumbnail URL.

        Args:
            url: Thumbnail URL

        Returns:
            Hash-based filename for the cached image
        """
        # Use hash of URL as filename to avoid filesystem issues
        url_hash = hashlib.md5(url.encode()).hexdigest()
        return f"{url_hash}.jpg"

    def get(self, url: str) -> Optional[bytes]:
        """Get cached thumbnail if available and not expired.

        Args:
            url: Thumbnail URL

        Returns:
            Raw image bytes or None if not cached or expired
        """
        cache_key = self._get_cache_key(url)
        cache_file = self.cache_dir / cache_key

        # Check if file exists and metadata is available
        if cache_file.exists() and cache_key in self.metadata:
            timestamp = self.metadata[cache_key].get("timestamp", 0)

            # Check if expired
            if time.time() - timestamp < self.ttl:
                try:
                    with open(cache_file, "rb") as f:
                        data = f.read()
                        logger.debug(f"ThumbnailCache hit: {cache_key} ({len(data)} bytes)")
                        return data
                except Exception:
                    pass

            # Remove expired entry
            logger.debug(f"ThumbnailCache evicted expired entry: {cache_key}")
            self._remove(cache_key)

        logger.debug(f"ThumbnailCache miss: {cache_key}")
        return None

    def set(self, url: str, image_data: bytes) -> None:
        """Cache raw thumbnail data.

        Args:
            url: Thumbnail URL
            image_data: Raw image bytes
        """
        cache_key = self._get_cache_key(url)
        cache_file = self.cache_dir / cache_key

        try:
            # Write image data
            with open(cache_file, "wb") as f:
                f.write(image_data)

            # Update metadata
            self.metadata[cache_key] = {
                "url": url,
                "timestamp": time.time(),
                "size": len(image_data)
            }
            self.save_metadata()
            logger.debug(f"ThumbnailCache set: {cache_key} ({len(image_data)} bytes)")

            # Enforce cache limits
            self._enforce_limits()
        except Exception:
            pass

    def _remove(self, cache_key: str) -> None:
        """Remove a cache entry.

        Args:
            cache_key: Cache key to remove
        """
        cache_file = self.cache_dir / cache_key

        # Remove file
        if cache_file.exists():
            try:
                cache_file.unlink()
            except Exception:
                pass

        # Remove metadata
        if cache_key in self.metadata:
            del self.metadata[cache_key]
            self.save_metadata()

    def clear_expired(self) -> None:
        """Remove all expired thumbnail files from cache."""
        now = time.time()
        expired = [
            key for key, entry in self.metadata.items()
            if now - entry.get("timestamp", 0) >= self.ttl
        ]

        for key in expired:
            self._remove(key)

        if expired:
            logger.info(f"ThumbnailCache cleared {len(expired)} expired entries")

    def _enforce_limits(self) -> None:
        """Remove oldest files if cache exceeds limits."""
        # Calculate total size
        total_size = sum(entry.get("size", 0) for entry in self.metadata.values())
        num_files = len(self.metadata)

        # Check if we need to evict
        if total_size <= self.max_size_bytes and num_files <= self.max_files:
            return

        # Sort by timestamp (LRU)
        sorted_items = sorted(
            self.metadata.items(),
            key=lambda x: x[1].get("timestamp", 0)
        )

        evicted_count = 0
        evicted_size = 0

        # Remove oldest until under limits
        for cache_key, entry in sorted_items:
            if total_size <= self.max_size_bytes and num_files <= self.max_files:
                break

            # Remove file
            cache_file = self.cache_dir / cache_key
            if cache_file.exists():
                try:
                    cache_file.unlink()
                    file_size = entry.get("size", 0)
                    total_size -= file_size
                    evicted_size += file_size
                    num_files -= 1
                    evicted_count += 1
                except Exception:
                    pass

            # Remove metadata
            if cache_key in self.metadata:
                del self.metadata[cache_key]

        if evicted_count > 0:
            logger.info(f"ThumbnailCache evicted {evicted_count} files ({evicted_size / 1024 / 1024:.1f} MB) - LRU cleanup")
            self.save_metadata()


class AudioFileCache:
    """Cache full audio files for instant replay."""

    def __init__(
        self,
        cache_dir: str | None = None,
        max_size_mb: int | None = None,
        max_files: int | None = None
    ):
        """Initialize audio file cache.

        Args:
            cache_dir: Directory to store cached audio files (defaults to XDG cache dir/audio)
            max_size_mb: Maximum cache size in megabytes (default 500, or
                RYTMUZ_CACHE_MAX_SIZE_MB)
            max_files: Maximum number of files to cache (default 100, or
                RYTMUZ_CACHE_MAX_FILES)
        """
        if cache_dir is None:
            cache_dir = str(Path(DEFAULT_CACHE_ROOT) / "audio")
        if max_size_mb is None:
            max_size_mb = _env_int("RYTMUZ_CACHE_MAX_SIZE_MB", 500)
        if max_files is None:
            max_files = _env_int("RYTMUZ_CACHE_MAX_FILES", 100)
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.metadata_file = self.cache_dir / "metadata.json"
        self.metadata: dict = {}
        self.max_size_bytes = max_size_mb * 1024 * 1024
        self.max_files = max_files
        self.load_metadata()

    def load_metadata(self) -> None:
        """Load cache metadata from disk."""
        if self.metadata_file.exists():
            try:
                with open(self.metadata_file, "r") as f:
                    self.metadata = json.load(f)
            except Exception:
                self.metadata = {}

    def save_metadata(self) -> None:
        """Save cache metadata to disk."""
        try:
            with open(self.metadata_file, "w") as f:
                json.dump(self.metadata, f, indent=2)
        except Exception:
            pass

    def get_path(self, video_id: str) -> Optional[Path]:
        """Get path to cached audio file if it exists.

        Args:
            video_id: YouTube video ID

        Returns:
            Path to cached file or None if not cached
        """
        cache_file = self.cache_dir / f"{video_id}.m4a"

        if cache_file.exists() and video_id in self.metadata:
            # Update last accessed time and play count
            self.metadata[video_id]["last_accessed"] = time.time()
            play_count = self.metadata[video_id].get("play_count", 0) + 1
            self.metadata[video_id]["play_count"] = play_count
            self.save_metadata()
            logger.info(f"AudioFileCache hit: {video_id} (play #{play_count})")
            return cache_file

        logger.debug(f"AudioFileCache miss: {video_id}")
        return None

    def set(self, video_id: str, file_path: Path) -> None:
        """Add an audio file to the cache.

        Args:
            video_id: YouTube video ID
            file_path: Path to the downloaded audio file
        """
        # Check if file exists
        if not file_path.exists():
            return

        cache_file = self.cache_dir / f"{video_id}.m4a"

        try:
            # Move/copy file to cache
            if file_path != cache_file:
                file_path.rename(cache_file)

            # Get file size
            file_size = cache_file.stat().st_size

            # Update metadata
            self.metadata[video_id] = {
                "size": file_size,
                "cached_at": time.time(),
                "last_accessed": time.time(),
                "play_count": 0
            }
            self.save_metadata()
            logger.info(f"AudioFileCache set: {video_id} ({file_size / 1024 / 1024:.1f} MB)")

            # Enforce cache limits
            self._enforce_limits()

        except Exception:
            pass

    def _enforce_limits(self) -> None:
        """Remove oldest files if cache exceeds limits."""
        # Calculate total size
        total_size = sum(entry["size"] for entry in self.metadata.values())
        num_files = len(self.metadata)

        # Check if we need to evict
        if total_size <= self.max_size_bytes and num_files <= self.max_files:
            return

        # Sort by last accessed time (LRU)
        sorted_items = sorted(
            self.metadata.items(),
            key=lambda x: x[1].get("last_accessed", 0)
        )

        evicted_count = 0
        evicted_size = 0

        # Remove oldest until under limits
        for video_id, entry in sorted_items:
            if total_size <= self.max_size_bytes and num_files <= self.max_files:
                break

            # Remove file
            cache_file = self.cache_dir / f"{video_id}.m4a"
            if cache_file.exists():
                try:
                    cache_file.unlink()
                    file_size = entry["size"]
                    total_size -= file_size
                    evicted_size += file_size
                    num_files -= 1
                    evicted_count += 1
                except Exception:
                    pass

            # Remove metadata
            if video_id in self.metadata:
                del self.metadata[video_id]

        if evicted_count > 0:
            logger.info(f"AudioFileCache evicted {evicted_count} files ({evicted_size / 1024 / 1024:.1f} MB) - LRU cleanup")

        self.save_metadata()

    def get_cache_size(self) -> tuple[int, int]:
        """Get current cache size and file count.

        Returns:
            Tuple of (total_bytes, file_count)
        """
        total_size = sum(entry["size"] for entry in self.metadata.values())
        return (total_size, len(self.metadata))

    def clear(self) -> None:
        """Clear all cached audio files."""
        for video_id in list(self.metadata.keys()):
            cache_file = self.cache_dir / f"{video_id}.m4a"
            if cache_file.exists():
                try:
                    cache_file.unlink()
                except Exception:
                    pass

        self.metadata = {}
        self.save_metadata()
