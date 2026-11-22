"""Run with paraview.exe --script to verify the packaged plugin in QAROS Visualizer."""
import json
import os
from pathlib import Path
import re
import runpy
import time
import traceback

from paraview import simple as pv


WORKSPACE = Path(os.environ["QAROS_OPENFOAM_WORKSPACE"])
PACKAGE = Path(os.environ["QAROS_PARAVIEW_PLUGIN_DIR"]).resolve()
ADVANCED_CASE = os.environ.get("QAROS_OPENFOAM_SMOKE_CASE")
PRESET = os.environ.get("QAROS_OPENFOAM_SMOKE_PRESET", "FlexibleDamBreak" if ADVANCED_CASE else "Default")
REPORT = WORKSPACE / ".build" / ({"Tube3D": "tube-unified-visualizer.json",
    "FlexibleDamBreak": "animation-visualizer.json"}.get(PRESET, "visualizer-smoke.json"))
LIVE_POSITIONS = (34.0, 50.0, 64.0)


class VisualizerSmoke:
    def __init__(self):
        prepare = runpy.run_path(str(PACKAGE / "openfoam_startup.py"))["prepare"]
        path = Path(ADVANCED_CASE) if ADVANCED_CASE else PACKAGE / "demo" / "demo.foam"
        self.reader, self.slices, _, self.stream, self.view = prepare(path, PACKAGE, PRESET)
        if ADVANCED_CASE:
            self.stream.RenderResolutionPercent = 50 if PRESET == "Tube3D" else 75
        from QarosParaViewLib import qarvtk_pv_controller

        self.live = qarvtk_pv_controller
        self.owner = self.stream.GetClientSideObject()
        self.start_phase("Connecting")
        self.previous_vis = set()
        self.requested_receiver = os.environ.get("QAROS_OPENFOAM_RECEIVER")
        self.panel_geometry_frame = 0
        self.receiver = None
        self.next_poll = 0.
        self.busy = False
        self.controller = None
        self.played = False
        self.sought = False
        self.paused = False
        self.start_time = self.view.ViewTime
        self.reader_calls = 0
        self.reader.GetClientSideObject().AddObserver("StartEvent", self.read_started)
        self.timer = self.live.WindowsGuiTimer(self.tick)
        self.stream.SMProxy.InvokeCommand("ConnectQAROS")

    def start_phase(self, phase):
        self.phase, self.phase_at = phase, time.monotonic()

    def read_started(self, *_):
        self.reader_calls += 1

    def record(self, error=""):
        transport = self.controller.transport if self.controller else None
        panel = transport.panels if transport else None
        payload = dict(
            phase=self.phase, error=error, connection=self.owner.GetConnectionStatus(),
            receiver_creation=self.live._creation_status,
            receiver_name=self.receiver["name"] if self.receiver else None,
            status=self.owner.GetStatus(),
            frame=transport.frame.serial if transport else 0,
            panel=transport.panel_status_text if transport else "",
            positions=self.positions(),
            view_time=self.view.ViewTime,
            playback=panel.time_state if panel else None,
            live_seek=panel.playback.live_seek if panel else None,
            update_ms=panel.playback.update_ms if panel else None,
            reader_calls_after_prepare=self.reader_calls,
            sought=self.sought, played=self.played, paused=self.paused,
            log_folder=str(transport.log_folder) if transport else "",
        )
        temporary = REPORT.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        try:
            temporary.replace(REPORT)
        except PermissionError:
            pass  # The Windows report reader can hold the destination briefly.

    @staticmethod
    def available_visualizers(snapshot):
        return {peer["id"]: peer for peer in snapshot["peers"]
                if peer["available"] and peer["category"] == "visualizer"}

    def positions(self):
        return [self.slices.GetPropertyValue(axis + "PositionPercent") for axis in "XYZ"]

    def tick(self):
        now = time.monotonic()
        if self.busy or now < self.next_poll:
            return
        self.busy = True
        self.next_poll = now + .5
        try:
            snapshot = self.live.snapshot()
            visualizers = self.available_visualizers(snapshot)
            if self.phase == "Connecting":
                if snapshot["connected"]:
                    self.previous_vis = set(visualizers)
                    if not self.requested_receiver:
                        self.stream.SMProxy.InvokeCommand("NewVisualizerReceiver")
                    self.start_phase("Waiting for Visualizer")
                elif not self.live._connection or not self.live._connection.running:
                    raise RuntimeError(self.owner.GetConnectionStatus())
            elif self.phase == "Waiting for Visualizer":
                added = ({key for key, peer in visualizers.items() if peer["name"] == self.requested_receiver}
                         if self.requested_receiver else set(visualizers) - self.previous_vis)
                if len(added) == 1:
                    key = next(iter(added))
                    self.receiver = visualizers[key]
                    self.stream.UpdatePropertyInformation()
                    prop = self.stream.GetProperty("Receivers")
                    names = [name for name in prop.Available if f"[{key}]" in name]
                    if names:
                        prop.SetData(names)
                        self.stream.SMProxy.InvokeCommand("StartStream")
                        self.controller = self.live._active
                        if self.controller is None:
                            raise RuntimeError(self.owner.GetStatus())
                        self.start_phase("Waiting for frames and panel")
            elif self.phase in ("Waiting for frames and panel", "Waiting for live scene change"):
                transport = self.controller.transport
                if transport.stopping or not transport.running:
                    raise RuntimeError(self.owner.GetStatus())
                sends = [int(value) for value in re.findall(r"; (\d+) frames", transport.status())]
                panel = transport.panel_status_text
                ready = transport.panels and re.search(r"Live .+; [1-9]\d* frames", panel)
                if self.phase == "Waiting for frames and panel" and ready and sends and sends[0] >= 15 and ADVANCED_CASE:
                    self.start_phase("Streaming")
                elif self.phase == "Waiting for frames and panel" and ready and sends and sends[0] >= 15:
                    self.panel_geometry_frame = transport.frame.serial
                    for axis, position in zip("XYZ", LIVE_POSITIONS):
                        self.slices.SetPropertyWithName(axis + "PositionPercent", position)
                    pv.Render(self.view)
                    self.start_phase("Waiting for live scene change")
                elif self.phase == "Waiting for live scene change" and transport.frame.serial >= self.panel_geometry_frame + 15:
                    self.start_phase("Streaming")
            elif self.phase == "Streaming":
                transport = self.controller.transport
                panel = transport.panel_status_text
                changed = all(abs(before - after) >= 1.0
                              for before, after in zip(LIVE_POSITIONS, self.positions()))
                if ADVANCED_CASE and transport.panels:
                    current = self.view.ViewTime
                    playing = transport.panels.playback.playing
                    if not self.played and not playing and 0 < current < 1 and current != self.start_time:
                        self.sought = True
                    if playing:
                        self.played = True
                    if self.played and not playing and 0 < current < 1:
                        self.paused = True
                    time_state = transport.panels.time_state
                    if (self.sought and self.played and self.paused and not playing
                            and current == 0 and time_state and time_state[2] == 0):
                        self.start_phase("Timeline verified")
                        self.timer.close()
                elif not ADVANCED_CASE and changed and "sliders_down=0" in panel and "pointer_pressed=0" in panel:
                    self.start_phase("Controls verified")
                    self.timer.close()
                elif not transport.running:
                    self.start_phase("Stopped")
                    self.timer.close()
            timeout = 135 if self.phase == "Connecting" else 45
            if self.phase not in ("Streaming", "Controls verified", "Timeline verified", "Stopped") and now - self.phase_at > timeout:
                raise TimeoutError(self.phase)
            self.record()
        except Exception:
            error = traceback.format_exc()
            self.start_phase("Error")
            self.record(error)
            self.timer.close()
            print(error, flush=True)
        finally:
            self.busy = False


try:
    REPORT.write_text(json.dumps(dict(phase="Preparing case")), encoding="utf-8")
    smoke = VisualizerSmoke()
except Exception:
    REPORT.write_text(json.dumps(dict(phase="Startup error", error=traceback.format_exc())), encoding="utf-8")
    raise
