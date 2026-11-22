"""Live, local ParaView RenderView adapter. Uses only ParaView's own VTK."""
from contextlib import contextmanager, nullcontext
import math

from paraview import servermanager, simple
from paraview.modules.vtkRemotingCore import vtkProcessModule

from .qarvtk_host_view import HostView, _items
from .qarvtk_pv_orientation import remember_scene_up, suspend_capture


DATA_UP_AXES = ('+Y', '+Z', '-Z', '-Y', '+X', '-X')
_SQRT_HALF = math.sqrt(.5)
_DATA_ORIENTATIONS = {
    '+Y': (0., 0., 0., 1.),
    '+Z': (-_SQRT_HALF, 0., 0., _SQRT_HALF),
    '-Z': (_SQRT_HALF, 0., 0., _SQRT_HALF),
    '-Y': (1., 0., 0., 0.),
    '+X': (0., 0., _SQRT_HALF, _SQRT_HALF),
    '-X': (0., 0., -_SQRT_HALF, _SQRT_HALF),
}


def require_local_session():
    pm = vtkProcessModule.GetProcessModule()
    # vtkProcessModule's active session is only pushed during an SM command.
    # GUI timer callbacks run outside that scope; use the registered connection.
    connection = servermanager.ActiveConnection
    session = connection.Session if connection else None
    if (not pm or pm.GetProcessType() != vtkProcessModule.PROCESS_CLIENT or
            pm.GetNumberOfLocalPartitions() != 1 or not session or
            session.IsA("vtkSMSessionClient")):
        raise RuntimeError("QAROS Live requires ParaView's local built-in connection, without pvserver/MPI")
    return session


class RenderViewAdapter:
    def __init__(self, proxy):
        self.session = require_local_session()
        if proxy is None or not proxy.IsA("vtkSMRenderViewProxy"):
            raise ValueError("Select a 3D Render View containing the simulation before Start")
        self.proxy = proxy
        self.native = proxy.GetClientSideObject()
        if not self.native or not self.native.IsA("vtkPVRenderView"):
            raise ValueError("This view does not expose a local ParaView renderer")

    def renderWindow(self):
        return self.native.GetRenderWindow()

    def renderer(self):
        return self.native.GetRenderer()

    def isVisible(self):
        return any(v.SMProxy == self.proxy.SMProxy for v in simple.GetViews())

    def validate(self):
        if require_local_session() != self.session or not self.isVisible():
            raise RuntimeError("The source ParaView view was closed or its session changed")
        if self.proxy.GetClientSideObject() != self.native:
            raise RuntimeError("The source ParaView renderer changed; restart streaming")


class ParaViewHostView(HostView):
    """One workspace for the visible scene, with opaque surfaces and an optional GPU volume."""
    def __init__(self, proxy, workspace_extent_m=.65, size_multiplier=1., render_scale=1., data_up_axis=None):
        adapter = RenderViewAdapter(proxy)
        # Resolve the current pipeline, display transforms and full-resolution
        # mapper before freezing bounds. Never reset the user's desktop camera.
        simple.Render(proxy)
        data_up_axis = data_up_axis or remember_scene_up(proxy)
        if data_up_axis not in _DATA_ORIENTATIONS:
            raise ValueError('The visible scene has no valid vertical axis')
        self.data_up_axis = data_up_axis
        self.preview = None
        # Only the scene's remembered signed up axis maps to QAROS +Y.
        # Keep native geometry/eye poses untouched; the SDK applies this once
        # through app_pose. Current desktop heading/roll is not reapplied.
        super().__init__(adapter, fit=True, match_view=False,
                         data_orientation=_DATA_ORIENTATIONS[data_up_axis],
                         workspace_extent_m=workspace_extent_m,
                         size_multiplier=size_multiplier, render_scale=render_scale,
                         name="ParaView simulation")

    def validate_source(self):
        self.view.validate()
        super().validate_source()

    def volumes(self):
        if any(a.GetVisibility() and a.HasTranslucentPolygonalGeometry()
               for a in _items(self.renderer.GetActors())):
            raise ValueError("ParaView Live preview requires opaque geometry (Opacity = 1 and opaque colour maps)")
        return super().volumes()

    @contextmanager
    def _frame_state(self):
        # ParaView may leave props in LOD after interaction. Force full geometry
        # only inside the eye scope and restore every prop even after copy errors.
        props = _items(self.renderer.GetViewProps())
        lod = [(p, p.GetEnableLOD()) for p in props if hasattr(p, "GetEnableLOD")]
        # The orientation widget and background layers belong to the desktop.
        layers = [(r, r.GetDraw()) for r in _items(self.window.GetRenderers()) if r != self.renderer]
        with suspend_capture(), super()._frame_state():
            try:
                for prop, _ in lod:
                    prop.SetEnableLOD(False)
                for renderer, _ in layers:
                    renderer.SetDraw(False)
                with self.preview.frame() if self.preview else nullcontext():
                    yield
            finally:
                for prop, enabled in lod:
                    prop.SetEnableLOD(enabled)
                for renderer, draw in layers:
                    renderer.SetDraw(draw)

    def diagnostic_state(self):
        result = super().diagnostic_state()
        result.update(host="ParaView", workspace_extent_m=self.workspace_extent_m,
                      scale_mode="fit_at_start", orientation_mode="remembered_scene_up",
                      data_up_axis=self.data_up_axis,
                      app_scale=self.app_scale)
        return result
