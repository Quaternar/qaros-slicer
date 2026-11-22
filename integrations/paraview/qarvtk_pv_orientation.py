"""Remember a scene's vertical axis without coupling its heading to a camera."""
from contextlib import contextmanager
import json
import math

from paraview import servermanager, simple
from vtkmodules.vtkCommonCore import vtkWeakReference

_ANNOTATION = 'QAROS.SceneUp.v1'
_hooks = []
_windows = {}
_suspended = 0


def axis_from_up(up):
    if len(up) != 3 or not all(math.isfinite(x) for x in up) or max(abs(x) for x in up) < 1e-12:
        raise ValueError('The scene has no valid vertical direction')
    index = max(range(3), key=lambda i: abs(up[i]))
    return ('+' if up[index] >= 0 else '-') + 'XYZ'[index]


def _roots(view):
    """Stable source keys, across state reloads and downstream filter changes."""
    names = {s.SMProxy.GetGlobalIDAsString(): name for (name, _), s in simple.GetSources().items()}
    roots, seen = set(), set()

    def visit(source):
        key = source.SMProxy.GetGlobalIDAsString()
        if key in seen:
            return
        seen.add(key)
        inputs = source.GetProperty('Input')
        if inputs is not None and len(inputs):
            for parent in inputs:
                visit(parent)
            return
        kind = source.SMProxy.GetXMLName()
        if kind in ('QarosLiveRenderer', 'TextSource', 'AnnotateTimeFilter'):
            return
        files = source.GetProperty('FileName')
        roots.add(json.dumps([kind, names.get(key, kind), list(files) if files is not None else []], sort_keys=True))

    for display in view.Representations:
        inputs = display.GetProperty('Input')
        visible = display.GetProperty('Visibility')
        # Text, scalar bars and widgets do not establish a 3D scene frame.
        if inputs is not None and visible is not None and int(display.Visibility) and display.GetProperty('Scale') is not None:
            for source in inputs:
                visit(source)
    return roots


def remember_scene_up(view):
    """Capture once; reuse across camera orbits, Stop/Start and saved states."""
    if view is None or not view.IsA('vtkSMRenderViewProxy'):
        return None
    roots = _roots(view)
    if not roots:
        return None
    try:
        saved = json.loads(view.SMProxy.GetAnnotation(_ANNOTATION) or '{}')
    except (ValueError, TypeError):
        saved = {}
    if saved.get('axis') in ('+X', '-X', '+Y', '-Y', '+Z', '-Z') and roots.intersection(saved.get('roots', [])):
        # Additions/visibility changes keep the original frame. A completely
        # different set of root datasets establishes a new scene convention.
        return saved['axis']
    axis = axis_from_up(view.CameraViewUp)
    view.SMProxy.SetAnnotation(_ANNOTATION, json.dumps(dict(axis=axis, roots=sorted(roots))))
    return axis


@contextmanager
def suspend_capture():
    global _suspended
    _suspended += 1
    try:
        yield
    finally:
        _suspended -= 1


def _attach_views(*_):
    if _suspended:
        return []
    connection = servermanager.ActiveConnection
    if not connection:
        return []
    try:
        views = []
        for view in simple.GetViews():
            if not view.IsA('vtkSMRenderViewProxy'):
                continue
            native = view.GetClientSideObject()
            window = native.GetRenderWindow() if native else None
            if window is not None:
                key = window.GetAddressAsString('')
                previous = _windows.get(key)
                if previous is not None and previous.Get() is not None:
                    views.append(view)
                    continue
                tag = window.AddObserver('EndEvent', _capture_views)
                weak = vtkWeakReference()
                weak.Set(window)
                _windows[key] = weak
                views.append(view)
        return views
    except (AttributeError, RuntimeError):
        # Partially constructed proxies during a scene load are retried after
        # LoadStateEvent / the first complete render, never guessed from bounds.
        return []


def _capture_views(*_):
    if _suspended:
        return
    connection = servermanager.ActiveConnection
    if not connection:
        return
    manager = connection.Session.GetSessionProxyManager()
    if hasattr(manager, 'GetInLoadXMLState') and manager.GetInLoadXMLState():
        return
    for view in _attach_views():
        remember_scene_up(view)


def install_scene_tracking():
    if not any(kind == 'state' for kind, *_ in _hooks if isinstance(kind, str)):
        manager = servermanager.vtkSMProxyManager.GetProxyManager()
        tag = manager.AddObserver('LoadStateEvent', _capture_views)
        _hooks.append(('state', manager, tag))
        tag = manager.AddObserver('RegisterEvent', _attach_views)
        _hooks.append(('register', manager, tag))
    _capture_views()
