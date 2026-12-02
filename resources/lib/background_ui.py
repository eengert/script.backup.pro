"""Service-owned presentation for unsolicited Backup Pro UI.

Backup execution never waits for an acknowledged dialog. Only one deferred
presentation is retained in memory; the scheduler drains it independently of its enabled/
settings-guard state. Manual operations do not use this policy.
"""
import threading
import time
from contextlib import contextmanager

import xbmc
import xbmcgui

from . import utils
from .progressbar import BackupProgressBar


def video_active():
    """Kodi's video player stays active when paused; audio alone is false."""
    try:
        return bool(xbmc.Player().isPlayingVideo())
    except Exception:
        # An uncertain player state must not allow unsolicited UI.
        return True


class BackgroundPresentation:
    SUCCESS = 1
    WARNING = 2
    FAILURE = 3

    def __init__(self, playing=video_active, clock=time.monotonic,
                 present=None, log=None, grace=5.0, notify=None):
        self.playing = playing
        self.clock = clock
        self.present = present or self._present
        self.log = log or utils.log
        self.notify = notify or utils.showNotification
        self.grace = grace
        self._lock = threading.RLock()
        self._pending = None
        self._deferred = False
        self._inactive_since = None
        self._progress = set()

    @staticmethod
    def _present(heading, message, priority):
        # poll() has already applied the playback gate and final recheck.
        # Keep the full result visible until acknowledged, as for manual
        # backup results. Backup cleanup/advancement precede this poll.
        xbmcgui.Dialog().ok(heading, message)

    def _ready(self):
        try:
            active = bool(self.playing())
        except Exception:
            active = True
        if active:
            self._deferred = True
            self._inactive_since = None
            return False
        if not self._deferred:
            return True
        now = self.clock()
        if self._inactive_since is None:
            self._inactive_since = now
        return now - self._inactive_since >= self.grace

    def ready(self):
        """Observe playback and require a fresh check at presentation time."""
        with self._lock:
            return self._ready() and self._ready()

    def transient(self, message):
        """Starting/next-run notices are dropped, never replayed later."""
        self.log(message, getattr(xbmc, 'LOGINFO', xbmc.LOGDEBUG))
        with self._lock:
            if self._pending is None and self.ready():
                self.notify(message)

    def result(self, heading, message, priority=SUCCESS):
        """Queue final outcomes and show or defer non-final warnings."""
        self.log(message, xbmc.LOGWARNING if priority > self.SUCCESS
                 else getattr(xbmc, 'LOGINFO', xbmc.LOGDEBUG))
        with self._lock:
            ready = self._ready()
            if self._pending is None or priority >= self._pending[2]:
                if priority == self.WARNING and ready and self._ready():
                    self.notify(message)
                    self._pending = None
                else:
                    self._pending = (heading, message, priority)

    def poll(self):
        with self._lock:
            if self.ready() and self._pending is not None:
                heading, message, priority = self._pending
                if priority == self.WARNING:
                    self.notify(message)
                else:
                    self.present(heading, message, priority)
                self._pending = None

    def track(self, progress):
        with self._lock:
            self._progress.add(progress)

    def untrack(self, progress):
        with self._lock:
            self._progress.discard(progress)

    def hide_progress(self):
        # Never hold the policy lock while taking a progress lock.
        with self._lock:
            # Observe events even without an open bar: a short video
            # between service ticks must also reset the idle grace.
            self._ready()
            progress = list(self._progress)
        for bar in progress:
            bar.suppress_if_video()

    @contextmanager
    def watch_progress(self):
        """Hide progress even during blocking copy/verify/upload calls.

        This bounded-lifetime watcher presents no results. Event.wait is
        interruptible on completion and does not spin or delay the worker.
        """
        stop = threading.Event()

        def watch():
            while not stop.wait(0.25):
                self.hide_progress()

        watcher = threading.Thread(target=watch, name='BackupProProgress')
        watcher.daemon = True
        watcher.start()
        try:
            yield
        finally:
            stop.set()
            watcher.join()


class PlaybackAwareProgress:
    """Optional scheduled progress, permanently hidden once suppressed."""

    def __init__(self, presentation, progress_mode):
        self.presentation = presentation
        self.progress_mode = progress_mode
        self._bar = None
        self._suppressed = False
        self._closed = False
        self._lock = threading.RLock()
        presentation.track(self)

    def suppress_if_video(self):
        with self._lock:
            if not self._closed and not self.presentation.ready():
                self._suppressed = True
                if self._bar is not None:
                    self._bar.close()
                    self._bar = None

    def create(self, heading, message):
        with self._lock:
            self.suppress_if_video()
            if not self._closed and not self._suppressed and self.progress_mode != 2:
                self._bar = BackupProgressBar(True, self.progress_mode)
                # Recheck after allocation and before making it visible.
                self.suppress_if_video()
                if self._bar is not None:
                    self._bar.create(heading, message)

    def updateProgress(self, percent, message=None):
        with self._lock:
            self.suppress_if_video()
            if self._bar is not None:
                self._bar.updateProgress(percent, message)

    def checkCancel(self):
        # Scheduled progress was always non-cancellable BG progress.
        self.suppress_if_video()
        return False

    def close(self):
        with self._lock:
            self._closed = True
            if self._bar is not None:
                self._bar.close()
                self._bar = None
        self.presentation.untrack(self)
