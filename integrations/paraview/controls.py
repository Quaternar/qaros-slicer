"""Bind the QAROS Qt panel to the visible ParaView slice filter."""
import ctypes as c
from pathlib import Path
from time import monotonic

from paraview import servermanager, simple

from .dam_break import PREVIEWS
from .playback import Playback
from .slices import AXES, POSITIONS, PROXY_NAME, VISIBILITIES


class SliceControls:
    def __init__(self, transport, view, proxy):
        self.transport = transport
        self.view = view
        self.proxy = proxy
        self.states = {}
        self.status = "Opening OpenFOAM slice controls"
        self.next_status = 0.0
        self.handle = None
        preview = PREVIEWS.get(proxy.SMProxy.GetGlobalID())
        if preview and preview.displays[0] != servermanager.GetRepresentation(proxy, view):
            preview = None
        self.playback = Playback(proxy, simple.GetAnimationScene(), preview)
        self.time_state = None
        self.time_tracking = None
        capabilities = ("panel_input", "panel_pipeline_audience", "panel_drag_origin",
                        "panel_motion_coalescing", "panel_contact_release")
        if any(transport.dll._qarvtk_info.get(key) != 1 for key in capabilities):
            raise RuntimeError("Install the matching ParaView bridge with Qt drag and release support")
        self.dll = c.PyDLL(str(Path(transport.dll._name).with_name("qarvtk-paraview-controls.dll")))
        self.dll.qarvtk_qt_version.restype = c.c_char_p
        if self.dll.qarvtk_qt_version() != b"5.15.2":
            raise RuntimeError("OpenFOAM slice controls require Qt 5.15.2")

        signatures = {
            "create": ([c.c_void_p] + [c.c_double] * 3 + [c.c_char_p, c.c_uint32], c.c_void_p),
            "update": ([c.c_void_p, c.c_uint32] + [c.c_double] * 4 +
                       [c.c_uint32, c.c_char_p, c.c_uint32], c.c_int),
            "tick": ([c.c_void_p, c.c_uint32, c.c_char_p, c.c_uint32], c.c_int),
            "changed": ([c.c_void_p, c.c_uint32, c.POINTER(c.c_double)], c.c_int),
            "add_slice": ([c.c_void_p, c.c_char_p, c.c_char_p, c.c_char_p, c.c_uint32], c.c_int),
            "status": ([c.c_void_p, c.c_char_p, c.c_uint32], None),
            "destroy": ([c.c_void_p], None),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.dll, f"qarvtk_qt_controls_{name}")
            function.argtypes, function.restype = arguments, result
        self.dll.qaros_openfoam_time_update.argtypes = [
            c.c_void_p, c.c_int, c.c_int, c.c_double, c.c_int, c.c_int,
        ]
        self.dll.qaros_openfoam_time_update.restype = c.c_int
        self.dll.qaros_openfoam_time_action.argtypes = [c.c_void_p, c.POINTER(c.c_int)]
        self.dll.qaros_openfoam_time_action.restype = c.c_int

        transport.host.window.MakeCurrent()
        error = c.create_string_buffer(2048)
        x, y, z = transport.host.workspace_position
        beside_model = x + 0.5 * transport.host.workspace_size[0] + 0.31
        top_edge = y + 0.135
        self.handle = self.dll.qarvtk_qt_controls_create(
            transport.handle, beside_model, top_edge, z + 0.05, error, len(error))
        if not self.handle:
            raise RuntimeError(error.value.decode("utf-8", "replace"))
        try:
            for index, (axis, color) in enumerate(zip(AXES, (b"#ff7777", b"#ffe066", b"#75df9b"))):
                result = self.dll.qarvtk_qt_controls_add_slice(
                    self.handle, axis.encode("ascii"), color, error, len(error))
                if result != index:
                    raise RuntimeError(error.value.decode("utf-8", "replace") or "Cannot add Qt slice slider")
            self.update_time(False)
            if preview:
                preview.attach(transport.host.renderer)
            transport.host.preview = preview
        except Exception:
            self.close()
            raise

    @classmethod
    def for_view(cls, transport, view):
        matches = []
        for proxy in simple.GetSources().values():
            if proxy.SMProxy.GetXMLName() == PROXY_NAME:
                representation = servermanager.GetRepresentation(proxy, view)
                if representation and representation.Visibility:
                    matches.append(proxy)
        if not matches:
            return None
        if len(matches) != 1:
            raise RuntimeError("Show exactly one QAROS OpenFOAM Orthogonal Slices filter before Start")
        return cls(transport, view, matches[0])

    def tick(self):
        representation = servermanager.GetRepresentation(self.proxy, self.view)
        active = bool(self.transport.receiver_ids and representation and representation.Visibility)
        error = c.create_string_buffer(2048)
        for index, name in enumerate(POSITIONS):
            current = float(self.proxy.GetPropertyValue(name))
            enabled = bool(self.proxy.GetPropertyValue(VISIBILITIES[index]))
            state = (current, enabled)
            if state != self.states.get(index):
                result = self.dll.qarvtk_qt_controls_update(
                    self.handle, index, 0.0, 100.0, 0.1, current, enabled, error, len(error))
                if result != 0:
                    raise RuntimeError(error.value.decode("utf-8", "replace"))
                self.states[index] = state
        self.transport.host.window.MakeCurrent()
        if self.dll.qarvtk_qt_controls_tick(self.handle, active, error, len(error)) < 0:
            raise RuntimeError(error.value.decode("utf-8", "replace"))

        changed = False
        for index, name in enumerate(POSITIONS):
            value = c.c_double()
            if (self.dll.qarvtk_qt_controls_changed(self.handle, index, c.byref(value))
                    and active and self.states[index][1]
                    and value.value != self.states[index][0]):
                self.proxy.SetPropertyWithName(name, value.value)
                self.transport.diagnostics.event(
                    f"SLICE_CONTROL {AXES[index]} position_percent={value.value:.3f}"
                    f" playing={int(self.playback.playing)}"
                )
                changed = True
        time_changed = self.update_time(active)
        # A time change has already updated the streamed view.
        preview = self.playback.preview
        if changed and not time_changed and not (preview and preview.active):
            simple.Render(self.view)
        now = monotonic()
        if now >= self.next_status:
            self.next_status = now + 0.25
            self.dll.qarvtk_qt_controls_status(self.handle, error, len(error))
            self.status = ("OpenFOAM slice controls: " + error.value.decode("utf-8", "replace")
                           if active else "OpenFOAM slice controls paused")

    def update_time(self, active):
        requested = c.c_int()
        command = self.dll.qaros_openfoam_time_action(self.handle, c.byref(requested))
        state, changed = self.playback.update(monotonic(), active, command, requested.value)
        live_seek = self.playback.live_seek
        if state != self.time_state or live_seek != self.time_tracking:
            if self.dll.qaros_openfoam_time_update(self.handle, *state, live_seek) != 0:
                raise RuntimeError("Cannot update the OpenFOAM timeline")
            self.time_state = state
            self.time_tracking = live_seek
        if command in (Playback.TOGGLE, Playback.STOP) or (changed and command == Playback.SEEK):
            self.transport.diagnostics.event(
                f"TIME_CONTROL action={command} time={state[2]:.9g} playing={int(state[3])}"
                f" update_ms={self.playback.update_ms:.2f}"
            )
        return changed

    def close(self):
        if self.handle:
            self.dll.qarvtk_qt_controls_destroy(self.handle)
            self.handle = None
            self.transport.host.preview = None
            if self.playback.preview:
                self.playback.preview.detach()
            try:
                self.playback.sync_desktop()
            except RuntimeError as error:
                self.transport.diagnostics.event("TIME_SYNC_AT_CLOSE " + str(error))
