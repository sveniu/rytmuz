"""Audio playback using yt-dlp (as the downloader) and mpv (as the player).

yt-dlp must be the thing that fetches the audio bytes. YouTube's
``videoplayback`` URLs increasingly require yt-dlp's full download machinery
(client selection, nsig, PO tokens); a bare HTTP GET from mpv/ffmpeg -- even
with the right User-Agent -- gets HTTP 403. So we download the track to a local
cache file with yt-dlp first, then hand mpv the finished local file, which
plays and seeks reliably. The download doubles as the replay cache.
"""
import subprocess
import threading
import socket
import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import Optional, Callable

from .cache import AudioFileCache

logger = logging.getLogger(__name__)

# Cap on how long we wait for a single track to download before giving up.
_DOWNLOAD_TIMEOUT = 300


class AudioPlayer:
    """Manage audio playback using yt-dlp and mpv."""

    def __init__(self):
        """Initialize the audio player."""
        self.mpv_process: Optional[subprocess.Popen] = None
        self.current_video_id: Optional[str] = None
        self.is_playing: bool = False
        self.repeat_enabled: bool = True  # Repeat enabled by default

        # IPC with mpv over a socketpair. Using an inherited fd (rather than a
        # path) sidesteps snap filesystem restrictions.
        self._ipc_socket: Optional[socket.socket] = None
        self._mpv_socket: Optional[socket.socket] = None
        # Serialize request/reply IPC so concurrent callers each get their own
        # reply off the shared socket.
        self._ipc_lock = threading.Lock()
        self._ipc_buf = b""
        self._req_id = 0
        self._create_socketpair()

        self.file_cache = AudioFileCache()

    def _create_socketpair(self):
        """Create a new socketpair for IPC communication."""
        for sock in (self._ipc_socket, self._mpv_socket):
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass

        self._ipc_socket, self._mpv_socket = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_STREAM
        )
        self._ipc_buf = b""

    def play(
        self,
        video_id: str,
        on_end: Optional[Callable] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Download (if needed) and start playing audio.

        Blocks while the track downloads, so callers should run this off the UI
        thread (the app shows "Loading..." meanwhile). Raises on download
        failure; mpv runtime failures are reported via ``on_error``.

        Any currently playing track keeps playing during the download and is
        only stopped once the next track is ready, so there is no silent gap
        between songs (and a failed next-song download leaves the current one
        playing).

        Args:
            video_id: YouTube video ID to play
            on_end: Optional callback when playback ends normally
            on_error: Optional callback invoked with a message if mpv fails
                (exits non-zero, or dies within a few seconds of starting)
        """
        # Obtain a local file first -- cache hit, or download with yt-dlp --
        # WITHOUT stopping the current track, so it keeps playing meanwhile.
        # Download errors propagate here, before the current track is stopped.
        cached_file = self.file_cache.get_path(video_id)
        if cached_file:
            source = str(cached_file)
            logger.info(f"Playing from cache: {video_id}, path={source}")
        else:
            source = self._download_to_cache(video_id)
            logger.info(f"Playing downloaded file: {video_id}, path={source}")

        # The next track is ready: now stop the current one and swap in.
        self.stop()

        try:
            # New socketpair per mpv instance.
            self._create_socketpair()
            mpv_fd = self._mpv_socket.fileno()

            mpv_cmd = [
                "mpv",
                "--no-video",
                "--audio-display=no",
                # Ignore any user mpv.conf, and keep warnings/errors on stderr
                # so the monitor thread can report the reason for a failure.
                "--no-config",
                "--msg-level=all=warn",
                f"--input-ipc-client=fd://{mpv_fd}",
                f"--loop={'inf' if self.repeat_enabled else 'no'}",
                source,
            ]
            logger.debug(f"Starting mpv: {' '.join(mpv_cmd)}")

            process = subprocess.Popen(
                mpv_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(mpv_fd,),
            )
            self.mpv_process = process
            started_at = time.monotonic()

            # Close mpv's socket end in our process (mpv inherited it)
            self._mpv_socket.close()
            self._mpv_socket = None

            self.current_video_id = video_id
            self.is_playing = True

            # Monitor stderr and exit code. Bind the process and video_id as
            # locals so a rapid restart (which reassigns self.mpv_process)
            # can't make us wait on, or report, the wrong process.
            def monitor_mpv(proc=process, vid=video_id):
                # Keep the last few stderr lines so we can report the reason
                # a failing mpv gives, without spamming the log while healthy.
                stderr_tail: deque = deque(maxlen=10)
                if proc.stderr:
                    for line in proc.stderr:
                        line = line.strip()
                        if line:
                            stderr_tail.append(line)
                            logger.debug(f"mpv stderr [{vid}]: {line}")

                exit_code = proc.wait()
                ran_for = time.monotonic() - started_at
                reason = " | ".join(stderr_tail) if stderr_tail else "(no stderr output)"

                # A stop/song-switch/quit terminates mpv with a signal, which
                # looks like a non-zero exit; that is expected, not a failure.
                intentional = getattr(proc, "_intentional_stop", False)

                # Otherwise treat a non-zero exit, or a near-instant exit, as a
                # failure worth surfacing. A clean end-of-track exits 0.
                failed = not intentional and (exit_code != 0 or ran_for < 2.0)

                # Only clear state / fire callbacks if this is still the
                # current process (a newer play() may have superseded us).
                is_current = self.mpv_process is proc

                if intentional:
                    logger.debug(
                        f"mpv stopped for {vid}: exit={exit_code}, ran={ran_for:.1f}s"
                    )
                elif failed:
                    logger.warning(
                        f"mpv failed for {vid}: exit={exit_code}, "
                        f"ran={ran_for:.1f}s, reason: {reason}"
                    )
                    if is_current and on_error:
                        on_error(reason)
                else:
                    logger.info(
                        f"mpv exited cleanly for {vid}: code={exit_code}, "
                        f"ran={ran_for:.1f}s"
                    )

                if is_current:
                    self.is_playing = False
                    if not failed and on_end:
                        on_end()

            threading.Thread(target=monitor_mpv, daemon=True).start()

        except Exception as e:
            raise Exception(f"Failed to start playback: {e}")

    def _download_to_cache(self, video_id: str) -> str:
        """Download a track's audio with yt-dlp and store it in the cache.

        Returns the path to the cached file. Raises on failure.
        """
        temp_file = self.file_cache.cache_dir / f"{video_id}.tmp.m4a"
        temp_file.parent.mkdir(parents=True, exist_ok=True)
        temp_file.unlink(missing_ok=True)

        youtube_url = f"https://www.youtube.com/watch?v={video_id}"
        logger.info(f"Downloading audio for {video_id}")

        try:
            result = subprocess.run(
                [
                    "yt-dlp",
                    "-f", "bestaudio",
                    "--concurrent-fragments", "4",
                    "-o", str(temp_file),
                    youtube_url,
                ],
                capture_output=True,
                text=True,
                timeout=_DOWNLOAD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            temp_file.unlink(missing_ok=True)
            raise Exception("Download timed out")

        if result.returncode != 0 or not temp_file.exists():
            temp_file.unlink(missing_ok=True)
            detail = (result.stderr or "").strip().splitlines()
            reason = detail[-1] if detail else f"exit code {result.returncode}"
            raise Exception(f"yt-dlp failed: {reason}")

        # Promote into the cache (renames temp_file to <id>.m4a).
        self.file_cache.set(video_id, temp_file)
        cached_path = self.file_cache.cache_dir / f"{video_id}.m4a"
        if not cached_path.exists():
            raise Exception("Cached file missing after download")
        logger.info(f"Audio cached: {video_id}")
        return str(cached_path)

    def stop(self) -> None:
        """Stop current playback."""
        if self.mpv_process:
            # Mark the stop as intentional so the monitor thread doesn't report
            # the resulting signal exit as a playback failure.
            self.mpv_process._intentional_stop = True
            self.mpv_process.terminate()
            try:
                self.mpv_process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.mpv_process.kill()
            self.mpv_process = None

        if self._ipc_socket:
            try:
                self._ipc_socket.close()
            except Exception:
                pass
            self._ipc_socket = None

        self.is_playing = False
        self.current_video_id = None

    def toggle_pause(self) -> None:
        """Toggle pause/play state."""
        self._ipc_request(["cycle", "pause"], timeout=0.5)

    def seek(self, seconds: int) -> None:
        """Seek forward or backward.

        Args:
            seconds: Number of seconds to seek (positive or negative)
        """
        self._ipc_request(["seek", seconds], timeout=0.5)

    def adjust_volume(self, amount: int) -> None:
        """Adjust volume.

        Args:
            amount: Amount to adjust (positive or negative)
        """
        self._ipc_request(["add", "volume", amount], timeout=0.5)

    def set_repeat(self, enabled: bool) -> None:
        """Set repeat mode.

        Args:
            enabled: True to enable repeat, False to disable
        """
        self.repeat_enabled = enabled
        loop_value = "inf" if enabled else "no"
        self._ipc_request(["set_property", "loop", loop_value], timeout=0.5)

    def _ipc_request(self, command: list, timeout: float = 1.0) -> Optional[dict]:
        """Send an IPC command and return mpv's matching reply (or None).

        Replies are correlated by ``request_id`` and asynchronous events are
        skipped, so concurrent callers each get their own reply. Fire-and-forget
        callers can ignore the return value; the reply is still drained to keep
        the buffer coherent.
        """
        sock = self._ipc_socket
        if not sock or not self.mpv_process:
            logger.debug(f"Cannot send command {command}: no active mpv process")
            return None

        with self._ipc_lock:
            self._req_id += 1
            rid = self._req_id
            try:
                payload = json.dumps({"command": command, "request_id": rid}) + "\n"
                sock.sendall(payload.encode("utf-8"))
            except OSError as e:
                logger.warning(f"Failed to send mpv command {command}: {e}")
                return None

            end = time.monotonic() + timeout
            while True:
                while b"\n" in self._ipc_buf:
                    raw, self._ipc_buf = self._ipc_buf.split(b"\n", 1)
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if msg.get("request_id") == rid:
                        return msg
                    # Otherwise an async event or another reply: ignore.

                remaining = end - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    sock.settimeout(remaining)
                    chunk = sock.recv(65536)
                except (socket.timeout, TimeoutError):
                    return None
                except OSError as e:
                    logger.warning(f"IPC recv failed for {command}: {e}")
                    return None
                if not chunk:
                    return None
                self._ipc_buf += chunk
