"""Track foreground tabs and clean up their controls and WebRTC sessions."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import threading
import time

PRESENCE_SECONDS = 10
MAX_TABS = 32


@dataclass
class Tab:
    sequence: int
    until: float
    active: bool
    video: str = ""
    opening_video: bool = False


class Viewers:
    def __init__(self, car, pairing, camera):
        self.car = car
        self.pairing = pairing
        self.camera = camera
        self.lock = threading.Lock()
        self.tabs = {}
        self.video_cleanup = []
        self.cleaner = ThreadPoolExecutor(max_workers=4, thread_name_prefix="video-close")
        self.done = threading.Event()
        self.changed = threading.Event()
        self.worker = threading.Thread(target=self.reap, name="viewer-expiry", daemon=True)

    def retire(self, key, tab, now):
        if tab.active:
            self.car.release_client(key)
            if tab.video:
                self.video_cleanup.append(tab.video)
            tab.video = ""
        tab.active = False
        tab.until = now + PRESENCE_SECONDS * 2

    def update(self, key, sequence, active):
        now = time.monotonic()
        with self.lock:
            tab = self.tabs.get(key)
            if tab is None:
                if len(self.tabs) >= MAX_TABS * 2:
                    return "too_many_tabs"
                tab = self.tabs[key] = Tab(-1, 0, False)
            if sequence <= tab.sequence:
                return None
            tab.sequence = sequence
            if active:
                if tab.active and tab.until <= now:
                    self.retire(key, tab, now)
                if not tab.active and sum(other.active for other in self.tabs.values()) >= MAX_TABS:
                    return "too_many_tabs"
                if not tab.active:
                    tab = self.tabs[key] = Tab(sequence, 0, True)
                tab.until = now + PRESENCE_SECONDS
                self.car.awake.set()
            else:
                self.retire(key, tab, now)
                if not any(other.active for other in self.tabs.values()):
                    self.car.awake.clear()
        self.changed.set()
        return None

    def current(self, key):
        tab = self.tabs.get(key)
        return tab if tab and tab.active and tab.until > time.monotonic() else None

    def command(self, key, epoch, sequence, action, direction):
        with self.lock:
            if self.current(key) is None:
                return "inactive"
            return self.car.command(key, epoch, sequence, action, direction)

    def reserve_video(self, key):
        with self.lock:
            tab = self.current(key)
            if tab is None or tab.opening_video:
                return None
            if tab.video:
                self.video_cleanup.append(tab.video)
                self.changed.set()
                tab.video = ""
            tab.opening_video = True
            return tab

    def finish_video(self, key, tab, path):
        with self.lock:
            tab.opening_video = False
            if path and self.current(key) is tab:
                tab.video = path
                return True
            if path:
                self.video_cleanup.append(path)
                self.changed.set()
            return False

    def close_video(self, key, path):
        with self.lock:
            tab = self.tabs.get(key)
            if tab is None or tab.video != path:
                return False
            self.video_cleanup.append(path)
            tab.video = ""
        self.changed.set()
        return True

    def reap(self):
        next_check = time.monotonic()
        while not self.done.is_set():
            self.changed.wait(0.25)
            self.changed.clear()
            now = time.monotonic()
            with self.lock:
                devices = None
                if now >= next_check and any(tab.active for tab in self.tabs.values()):
                    devices = self.pairing.active_devices()
                    next_check = now + 1
                for key, tab in list(self.tabs.items()):
                    if tab.active and (tab.until <= now or (devices is not None and key[0] not in devices)):
                        self.retire(key, tab, now)
                    elif not tab.active and tab.until <= now:
                        del self.tabs[key]
                if not any(tab.active for tab in self.tabs.values()):
                    self.car.awake.clear()
                closing, self.video_cleanup = self.video_cleanup, []
            for path in closing:
                self.cleaner.submit(self.camera.request, "DELETE", path)

    def close(self):
        self.done.set()
        self.changed.set()
        self.worker.join()
        self.cleaner.shutdown(wait=True, cancel_futures=True)
