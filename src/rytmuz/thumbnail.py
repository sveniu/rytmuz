"""Thumbnail downloading and display utilities."""
import io
import pickle
import logging
from pathlib import Path

import requests
from PIL import Image
from rich_pixels import Pixels

from .cache import ThumbnailCache, DEFAULT_CACHE_ROOT

logger = logging.getLogger(__name__)

# Version of the on-disk rendered-thumbnail format. The rendered cache stores
# pickled Pixels objects, whose layout depends both on this module's rendering
# pipeline (resize math, resampling) and on the rich / rich-pixels internals.
# Bump this whenever the rendering changes so stale entries are ignored instead
# of being displayed incorrectly. Pickles that fail to load for any other
# reason (e.g. a library upgrade) are handled by the fallback in
# download_thumbnail(), so this only needs bumping for *our* pipeline changes.
_RENDER_CACHE_VERSION = 1

# Disk cache for raw thumbnail images
_raw_cache = ThumbnailCache()

# Disk cache for processed, dimension-specific thumbnails (pickled Pixels).
# Regenerating a Pixels object is CPU-bound (it builds ~1800 rich Segments),
# so caching the rendered form avoids redoing that work on every launch. The
# terminal width rarely changes, giving a high hit rate across runs.
_rendered_cache = ThumbnailCache(cache_dir=str(Path(DEFAULT_CACHE_ROOT) / "rendered"))

# In-memory cache for processed thumbnails
# Key: (url, max_width) -> Value: Pixels object
_thumbnail_cache: dict[tuple[str, int], Pixels] = {}


def _rendered_cache_key(url: str, max_width: int) -> str:
    """Cache key for the rendered (pickled Pixels) form of a thumbnail.

    Keyed by URL, target width, and the render format version so that a change
    to the rendering pipeline invalidates previously cached renders.
    """
    return f"{url}@w{max_width}@v{_RENDER_CACHE_VERSION}"


def download_thumbnail(url: str, max_width: int = 40) -> str:
    """Download and convert a thumbnail to a text-based image.

    Args:
        url: URL to the thumbnail image
        max_width: Maximum width in characters (default: 40)

    Returns:
        Renderable text representation of the image
    """
    # Normalize protocol-relative URLs (//example.com -> https://example.com)
    if url.startswith("//"):
        url = "https:" + url

    # Strip query parameters to get JPEG instead of WebP
    # YouTube serves WebP with certain query params for efficiency,
    # but JPEG has better compatibility with Pillow installations
    if "?" in url:
        url = url.split("?")[0]

    # Check in-memory processed cache first
    cache_key = (url, max_width)
    if cache_key in _thumbnail_cache:
        logger.debug(f"In-memory thumbnail cache hit: {url[:50]}... (width={max_width})")
        return _thumbnail_cache[cache_key]

    # Check on-disk rendered cache (pickled Pixels) before doing any decoding
    # or rendering work. A failed unpickle (corruption, or a rich/rich-pixels
    # upgrade that changed the object layout) is treated as a miss: we fall
    # through and regenerate, overwriting the stale entry below.
    render_key = _rendered_cache_key(url, max_width)
    rendered_blob = _rendered_cache.get(render_key)
    if rendered_blob is not None:
        try:
            pixels = pickle.loads(rendered_blob)
            _thumbnail_cache[cache_key] = pixels
            logger.debug(f"Rendered cache hit: {url[:50]}... (width={max_width})")
            return pixels
        except Exception as e:
            logger.debug(f"Rendered cache unpickle failed, regenerating: {e}")

    try:
        # Try to get raw image from disk cache
        raw_data = _raw_cache.get(url)

        if raw_data is None:
            # Not cached, download from URL
            logger.debug(f"Downloading thumbnail from URL: {url[:50]}...")
            response = requests.get(url, timeout=5)
            response.raise_for_status()
            raw_data = response.content

            # Cache the raw data
            _raw_cache.set(url, raw_data)

        # Process the raw image
        image = Image.open(io.BytesIO(raw_data))

        # Resize to fit terminal width
        # rich-pixels uses half-block characters (fg=top, bg=bottom) for 2x vertical resolution
        # So each character represents 1 pixel width × 2 pixels height
        aspect_ratio = image.height / image.width
        new_width = max_width  # No hard cap - scale with terminal size
        # To maintain aspect ratio: if image is W×H, we want new_width chars × new_height chars
        # where new_width × 1 : new_height × 2 = W : H (accounting for char aspect ~2:1)
        # Therefore: new_height = (new_width × H) / (2 × W) = new_width × aspect_ratio / 2
        new_height = int(new_width * aspect_ratio * 0.5)

        # Only double height, not width - rich-pixels uses half-blocks for vertical resolution
        # but horizontally it's 1 char = 1 pixel
        image = image.resize((new_width, new_height * 2), Image.Resampling.LANCZOS)

        # Convert to text representation
        pixels = Pixels.from_image(image)

        # Cache the result in memory and persist the rendered form to disk so
        # subsequent launches skip decoding and rendering entirely.
        _thumbnail_cache[cache_key] = pixels
        try:
            _rendered_cache.set(
                render_key, pickle.dumps(pixels, protocol=pickle.HIGHEST_PROTOCOL)
            )
        except Exception as e:
            logger.debug(f"Failed to write rendered cache: {e}")
        logger.debug(f"Processed and cached thumbnail: {url[:50]}... (width={max_width})")

        return pixels

    except Exception as e:
        logger.warning(f"Failed to load thumbnail from {url[:50]}...: {e}")
        return f"[dim]Could not load thumbnail: {e}[/dim]"
