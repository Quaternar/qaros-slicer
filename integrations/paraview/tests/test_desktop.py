"""Run with ParaView pvpython --force-offscreen-rendering after building."""
import ctypes
import math
import os
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import patch

from paraview import servermanager, simple
from vtkmodules.vtkCommonCore import vtkFloatArray


package = Path(os.environ["QAROS_PARAVIEW_PLUGIN_DIR"])
prepare = runpy.run_path(str(package / "openfoam_startup.py"))["prepare"]
_, slices, _, stream, view = prepare(package / "demo" / "demo.foam", package)
assert simple.GetActiveSource() == stream
assert view.ViewTime == 1.0
assert servermanager.GetRepresentation(slices, view).ColorArrayName.GetArrayName() == "p"

from QarosParaViewLib.controls import SliceControls
from QarosParaViewLib.playback import Playback
from QarosParaViewLib.qarvtk_host_runtime import library
from QarosParaViewLib.qarvtk_pv_view import ParaViewHostView


host = ParaViewHostView(view)
assert host.data_up_axis == "+Z", host.data_up_axis
window = host.window


class StereoFixture:
    def __init__(self):
        self.colors = []
        self.depths = []

    def color(self, index, color, depth, width, height):
        assert color.GetHandle() and depth.GetHandle()
        assert (color.GetWidth(), color.GetHeight()) == (width, height)
        self.colors.append(index)

    def depth(self, index, color, depth, volume_color, volume_depth, width, height):
        depth_samples = vtkFloatArray()
        window.GetZbufferData(0, 0, width - 1, height - 1, depth_samples)
        assert depth_samples.GetRange()[0] < 0.999
        self.depths.append(index)


eyes = [dict(position=(1.0 + x, -4.0, 0.6),
             orientation=(math.sqrt(0.5), 0.0, 0.0, math.sqrt(0.5)),
             fov=(-0.4, 0.4, 0.4, -0.4), size=(160, 144)) for x in (-0.1, 0.1)]
before = host.camera.GetPosition(), host.camera.GetViewUp(), window.GetSize()
stereo = StereoFixture()
is_a = window.IsA
# pvpython uses a Win32 GL window. Exercise the shared framebuffer logic.
with patch.object(window, "IsA", side_effect=lambda name: name == "vtkGenericOpenGLRenderWindow" or is_a(name)):
    host.render(eyes, stereo)
assert stereo.colors == stereo.depths == [0, 1]
assert before == (host.camera.GetPosition(), host.camera.GetViewUp(), window.GetSize())

bridge = library(package / "Release" / "qarvtk-paraview-host-r7.dll")
for key in ("panel_input", "independent_receiver_cycles", "live_selection",
            "panel_drag_origin", "panel_contact_release"):
    assert bridge._qarvtk_info[key] == 1, (key, bridge._qarvtk_info)
assert bridge._qarvtk_info["stable_app_tag"] == "paraview.qaros.quaternar"
controls = ctypes.CDLL(str(package / "Release" / "qarvtk-paraview-controls.dll"))
controls.qarvtk_qt_version.restype = ctypes.c_char_p
assert controls.qarvtk_qt_version() == b"5.15.2"


class PanelFixture:
    def __init__(self):
        self.states = {}
        self.changes = {}
        self.time_action = (0, 0)

    def qarvtk_qt_controls_update(self, handle, index, low, high, step, value, enabled, *error):
        self.states[index] = (value, enabled)
        return 0

    def qarvtk_qt_controls_tick(self, handle, active, *error):
        self.active = active
        return 0

    def qarvtk_qt_controls_changed(self, handle, index, result):
        if index not in self.changes:
            return 0
        ctypes.cast(result, ctypes.POINTER(ctypes.c_double)).contents.value = self.changes.pop(index)
        return 1

    def qarvtk_qt_controls_status(self, handle, output, size):
        output.value = b"Panel fixture"

    def qaros_openfoam_time_update(self, handle, count, step, time, playing, live_seek):
        assert not live_seek
        state = (count, step, time, playing)
        self.time = state
        return 0

    def qaros_openfoam_time_action(self, handle, requested):
        command, step = self.time_action
        ctypes.cast(requested, ctypes.POINTER(ctypes.c_int)).contents.value = step
        self.time_action = (0, 0)
        return command


binding = SliceControls.__new__(SliceControls)
binding.view, binding.proxy = view, slices
binding.states, binding.handle, binding.dll = {}, 1, PanelFixture()
binding.next_status = 0.0
binding.playback = Playback(slices, simple.GetAnimationScene())
binding.time_state = None
binding.time_tracking = None
binding.transport = SimpleNamespace(receiver_ids=["test"], host=host,
                                    diagnostics=SimpleNamespace(event=lambda message: None))
binding.tick()
assert binding.dll.active
assert binding.dll.states == {0: (50., True), 1: (50., True), 2: (50., True)}
assert binding.dll.time == (2, 1, 1.0, False)
renders = []
observer = window.AddObserver("StartEvent", lambda *_: renders.append(1))
binding.dll.time_action = (Playback.SEEK, 0)
binding.tick()
assert view.ViewTime == 0.0
assert len(renders) == 1, f"Expected one desktop render for the seek, got {len(renders)}"
window.RemoveObserver(observer)
binding.dll.time_action = (Playback.TOGGLE, 0)
binding.tick()
assert binding.dll.time == (2, 0, 0.0, True)
binding.playback.next_frame = 0.0
binding.tick()
assert binding.dll.time == (2, 1, 1.0, False)
binding.dll.time_action = (Playback.STOP, 0)
binding.tick()
assert view.ViewTime == 0.0
binding.dll.changes = {0: 25., 1: 40., 2: 65.}
binding.tick()
assert [slices.GetPropertyValue(f"{axis}PositionPercent") for axis in "XYZ"] == [25., 40., 65.]
slices.SetPropertyWithName("ZPositionPercent", 80.)
binding.tick()
assert binding.dll.states[2] == (80., True)
simple.Hide(slices, view)
binding.dll.changes = {2: 50.}
binding.tick()
assert not binding.dll.active and slices.GetPropertyValue("ZPositionPercent") == 80.
host.close()
print("Startup scene, stereo color/depth, bridge DLLs and bidirectional control binding passed.", flush=True)

from QarosParaViewLib.dam_break import PREVIEWS, cache_time_steps, native_layers, prepare_preview

reader = slices.Input
cached = cache_time_steps(reader, [0.0, 1.0])
slices.Input = cached
display = simple.Show(slices, view)
simple.Render(view)
prepare_preview(cached, slices, (display,), view, [0.0, 1.0], 0.0)
preview = PREVIEWS[slices.SMProxy.GetGlobalID()]
scene = simple.GetAnimationScene()
preview_player = Playback(slices, scene, preview)
assert preview_player.update(1.0, True, Playback.SEEK, 1)[1]
assert preview.active and scene.AnimationTime == 0.0
original = native_layers((display,))[0].GetActor()
mapper = preview.actors[0][1]
renderer = view.GetClientSideObject().GetRenderer()
preview.attach(renderer)
with preview.frame():
    assert not original.GetVisibility()
    assert mapper.GetInputDataObject(0, 0) == preview.frames[1.0][0]
    assert mapper.GetInputDataObject(0, 0).GetNumberOfCells() > 0
assert original.GetVisibility() and not preview.actors[0][0].GetVisibility()
slices.SetPropertyWithName("ZPositionPercent", 60.)
with preview.frame():
    assert mapper.GetInputDataObject(0, 0) == preview.preview_slice
preview_player.update(1.25, True)
assert scene.AnimationTime == 1.0 and not preview.active
preview.detach()
assert not renderer.HasViewProp(preview.actors[0][0])
print("Cached Visualizer geometry, live slice edits, and desktop time synchronization passed.", flush=True)
