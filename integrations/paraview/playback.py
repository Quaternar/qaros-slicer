"""Step through the selected OpenFOAM data on the ParaView GUI thread."""
from bisect import bisect_left
from math import isfinite
from time import perf_counter


class Playback:
    SEEK, TOGGLE, STOP = range(1, 4)
    FRAME_INTERVAL = 0.1
    SEEK_INTERVAL = 1.0 / 15
    DESKTOP_SETTLE = 0.2

    def __init__(self, source, scene, preview=None):
        self.cache = None
        while source.GetProperty("Input") is not None:
            if source.SMProxy.GetXMLName() == "TemporalCache":
                self.cache = source
            upstream = source.GetPropertyValue("Input")
            if not hasattr(upstream, "GetProperty"):
                break
            source = upstream
        self.source = source
        self.scene = scene
        self.preview = preview
        self.frame_interval = preview.frame_interval if preview else self.FRAME_INTERVAL
        self.playing = False
        self.next_frame = 0.0
        self.next_seek = 0.0
        self.pending_seek = None
        self.time_stamp = None
        self.times = ()
        self.desktop_sync_at = None
        self.desktop_time = None
        self.update_ms = 0.0

    @property
    def live_seek(self):
        return bool(len(self.times) > 1 and (self.preview or
                    (self.cache and len(self.times) <= self.cache.CacheSize)))

    def update(self, now, active, command=0, requested=0):
        prop = self.source.GetProperty("TimestepValues")
        stamp = prop.SMProperty.GetMTime() if prop is not None else -1
        if stamp != self.time_stamp:
            self.time_stamp = stamp
            self.times = (tuple(self.preview.frames) if self.preview else
                          tuple(sorted({float(value) for value in prop if isfinite(value)}))
                          if prop is not None else ())
        times = self.times
        preview = self.preview
        desktop_time = float(self.scene.AnimationTime)
        if self.desktop_time != desktop_time:
            self.desktop_sync_at = None
            self.playing = False
            self.pending_seek = None
            self.desktop_time = desktop_time
            if preview:
                preview.sync_time(desktop_time)
        if not active:
            self.playing = False
            self.pending_seek = None
        current = preview.time if preview else desktop_time
        if len(times) < 2:
            self.playing = False
            return (0, 0, current, False), False

        upper = min(bisect_left(times, current), len(times) - 1)
        lower = max(upper - 1, 0)
        step = lower if abs(current - times[lower]) < abs(times[upper] - current) else upper
        target = None
        if active and command == self.SEEK:
            self.pending_seek = requested
            self.playing = False
        elif active and command == self.STOP:
            target = 0
            self.playing = False
            self.pending_seek = None
        elif active and command == self.TOGGLE:
            self.playing = not self.playing
            if self.playing:
                if self.pending_seek is not None:
                    step = min(max(self.pending_seek, 0), len(times) - 1)
                self.pending_seek = None
                target = 0 if step == len(times) - 1 else step
                self.next_frame = now + self.frame_interval
        elif self.playing and now >= self.next_frame:
            due = 1 + int((now - self.next_frame) / self.frame_interval)
            target = min(step + due, len(times) - 1)
            self.next_frame += due * self.frame_interval
            if target == len(times) - 1:
                self.playing = False

        if self.pending_seek is not None and (not self.live_seek or now >= self.next_seek):
            target = min(max(self.pending_seek, 0), len(times) - 1)
            self.pending_seek = None
            self.next_seek = now + self.SEEK_INTERVAL

        changed = target is not None and times[target] != current
        if target is not None:
            step = target
            current = times[step]
        if changed:
            started = perf_counter()
            if preview:
                preview.set_time(current)
                self.desktop_sync_at = now + self.DESKTOP_SETTLE
            else:
                self.scene.AnimationTime = current
                self.desktop_time = current
            self.update_ms = (perf_counter() - started) * 1000
        if not self.playing and self.desktop_sync_at is not None and now >= self.desktop_sync_at:
            self.sync_desktop()
        return (len(times), step, current, self.playing), changed

    def sync_desktop(self):
        if self.desktop_sync_at is not None:
            self.desktop_sync_at = None
            self.desktop_time = self.preview.time
            self.preview.sync_time(self.desktop_time)
            self.scene.AnimationTime = self.desktop_time
