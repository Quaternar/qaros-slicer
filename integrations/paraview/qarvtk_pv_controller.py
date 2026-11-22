"""GUI-thread transport ownership independent of a ParaView pipeline object."""
import atexit
import ctypes
import os
import re
from pathlib import Path
import threading
import time
import uuid
import weakref

from paraview import simple
from vtkmodules.vtkCommonCore import vtkWeakReference

from .controls import SliceControls
from .qarvtk_host_runtime import HostTransport, HubConnection, VisualizerReceiverCreator, MAX_SELECTED_TARGETS, default_sdk_path
from .qarvtk_pv_view import ParaViewHostView, require_local_session
from .qarvtk_pv_receivers import VisualizerReceiverCatalog


class WindowsGuiTimer:
    """A thread timer dispatched by ParaView's existing Windows/Qt message loop.

    No second Qt binding, worker-thread rendering, nested event loop, or view
    widget ownership. In particular, closing a view cannot lose Stop cleanup.
    """
    _callbacks = []  # Pending WM_TIMER messages can outlive KillTimer.

    def __init__(self, callback):
        if os.name != "nt":
            raise RuntimeError("ParaView Live transport requires the Windows x64 ParaView GUI")
        self.callback = callback
        self.owner = threading.get_ident()
        self.id = 0
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        prototype = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint,
                                      ctypes.c_size_t, ctypes.c_uint32)
        self.proc = prototype(self._dispatch)
        self.user32.SetTimer.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint, prototype]
        self.user32.SetTimer.restype = ctypes.c_size_t
        self.user32.KillTimer.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        self.user32.KillTimer.restype = ctypes.c_int
        self.id = self.user32.SetTimer(None, 0, 10, self.proc)
        if not self.id:
            raise ctypes.WinError(ctypes.get_last_error())
        self._callbacks.append(self.proc)

    def _dispatch(self, _window, _message, timer_id, _time):
        if self.id and timer_id == self.id and self.callback:
            # Never let an exception cross the native callback boundary.
            try:
                self.callback()
            except BaseException as error:
                print("QAROS Live timer error: " + str(error), flush=True)

    def close(self):
        if threading.get_ident() != self.owner:
            raise RuntimeError("Close the QAROS timer on its creating GUI thread")
        if self.id:
            self.user32.KillTimer(None, self.id)
            self.id = 0
        self.callback = None


_active = None  # Strong ownership until asynchronous native destruction completes.
_controls_signature = None
_connection = None  # Stop/Start never reenrolls the app or creates another Hub source.
_hub_timer = None
_next_poll = 0.
_hub_ticking = False
_creator = VisualizerReceiverCreator()
_creation_status = ""
_receiver_catalog = VisualizerReceiverCatalog()
_control_refs = []
_control_scan_at = -float("inf")


class _ControlHandle:
    """Temporary SM access without retaining a deleted source or its owner."""
    def __init__(self, native):
        self.SMProxy = native

    def GetClientSideObject(self):
        return self.SMProxy.GetClientSideObject()


def can_start(owner=None):
    return bool(_active is None and _connection and _connection.connected and
                (owner is None or owner._selection.selected_ids()))


def can_connect():
    return not (_connection and _connection.running) and _active is None


def can_disconnect():
    return bool(_connection and _connection.running and not _connection.stopping and _active is None)


def can_select(owner):
    return bool(_connection and _connection.connected and
                (_active is None or (_active.owner() is owner and not _active.transport.stopping)))


def snapshot():
    current = _connection.snapshot if _connection else dict(connected=False, status="Disconnected. Click Connect to QAROS.", peers=[])
    return _receiver_catalog.merge(current)


def controls(force=False):
    """Discover sources at most four times/second, not on each render/UI tick.

    GetSources wraps the entire application pipeline. Only the live controls
    are needed here; keep native weak references between discovery passes.
    Checkbox values themselves are still read on every GUI timer callback.
    """
    global _control_refs, _control_scan_at
    now = time.monotonic()
    if force or now - _control_scan_at >= .25:
        refs = []
        for proxy in simple.GetSources().values():
            if proxy.SMProxy.GetXMLName() == "QarosLiveRenderer":
                ref = vtkWeakReference()
                ref.Set(proxy.SMProxy)
                refs.append(ref)
        _control_refs, _control_scan_at = refs, now
    for ref in _control_refs:
        native = ref.Get()
        if native is not None:
            yield _ControlHandle(native)


def receiver_edits(owner):
    """Read pending checkbox edits by peer ID, independently of row labels."""
    def values(prop, unchecked):
        count = prop.GetNumberOfUncheckedElements() if unchecked else prop.GetNumberOfElements()
        get = prop.GetUncheckedElement if unchecked else prop.GetElement
        result = {}
        for index in range(0, count - 1, 2):
            match = re.search(r"\[([0-9a-f]{32})\]", get(index))
            if match:
                result[match.group(1)] = get(index + 1) != "0"
        return result
    for proxy in controls():
        if proxy.GetClientSideObject() is owner:
            prop = proxy.SMProxy.GetProperty("Receivers")
            checked, pending = values(prop, False), values(prop, True)
            return {key: enabled for key, enabled in pending.items() if enabled != checked.get(key, False)}
    return {}


def publish_receivers(owner, pending=None):
    """Keep saved SM state in sync after filtering a Start or rejecting an edit."""
    for proxy in controls():
        if proxy.GetClientSideObject() is owner:
            info = proxy.SMProxy.GetProperty("ReceiversInfo")
            proxy.SMProxy.UpdatePropertyInformation(info)
            prop = proxy.SMProxy.GetProperty("Receivers")
            prop.Copy(info)
            # Updating names/domains must not apply or discard an edit that
            # the user has made in the Qt panel but has not Applied yet.
            prop.SetNumberOfUncheckedElements(info.GetNumberOfElements())
            for index in range(0, info.GetNumberOfElements(), 2):
                label = info.GetElement(index)
                key = owner._receiver_id(label)
                enabled = (pending or {}).get(key, key in owner._selection.checked)
                prop.SetUncheckedElement(index, label)
                prop.SetUncheckedElement(index + 1, "1" if enabled else "0")
            owner._publish_receivers = False
            break


def apply_receiver_edits():
    """Commit only live receiver checkboxes; other source settings still use Apply."""
    if _active and (_active._ticking or getattr(_active.transport, "_ticking", False)):
        return
    for proxy in controls():
        owner = proxy.GetClientSideObject()
        if not can_select(owner) or owner._syncing_receivers:
            continue
        pending = receiver_edits(owner)
        if not pending:
            continue
        previous = set(owner._selection.checked)
        try:
            desired = set(previous)
            for key, checked in pending.items():
                if checked:
                    desired.add(key)
                else:
                    desired.discard(key)
            if len(desired) > MAX_SELECTED_TARGETS:
                raise ValueError("Select at most eight receivers")
            owner._selection.checked.intersection_update(desired)
            for key in desired - previous:
                owner._selection.select(key, True)
            owner._selection.checked = desired
            if _active and _active.owner() is owner:
                transport = _active.transport
                transport.set_receivers(owner._selection.requested_ids(transport.receiver_ids))
            owner._error = ""
        except (ValueError, RuntimeError) as error:
            owner._selection.checked = previous
            owner._error = str(error)
            print("QAROS receiver selection: " + str(error), flush=True)
        owner._sync_checks()
        publish_receivers(owner)
        owner.update_receivers(snapshot())
        refresh_controls(force=True)


def _require_gui():
    if os.name != "nt":
        raise RuntimeError("ParaView Live transport requires the Windows x64 ParaView GUI")
    require_local_session()
    proxy = simple.GetActiveView()
    native = proxy.GetClientSideObject() if proxy else None
    interactor = native.GetInteractor() if native and hasattr(native, "GetInteractor") else None
    if not interactor or not interactor.IsA("QVTKInteractor"):
        raise RuntimeError("Use the ParaView desktop GUI with a 3D Render View active")
    return proxy


def _log_folder(prefix=""):
    return (Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) /
            "QAROS_VTK" / "paraview" / (prefix + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]))


def _dll_path():
    return Path(__file__).resolve().parents[1] / "Release" / "qarvtk-paraview-host-r7.dll"


def connect(settings):
    global _connection, _hub_timer, _next_poll
    if not can_connect():
        return
    _require_gui()
    timer = WindowsGuiTimer(hub_tick)
    try:
        connection = HubConnection(_dll_path(), default_sdk_path(settings["sdk"]), _log_folder("hub-"))
    except Exception:
        timer.close()
        raise
    _connection, _hub_timer, _next_poll = connection, timer, 0.
    hub_tick()


def disconnect():
    if _active:
        raise RuntimeError("Stop streaming and wait for cleanup before disconnecting from QAROS")
    if _connection:
        _connection.request_stop()
    refresh_controls(force=True)


def create_receiver():
    global _creation_status
    if _creator.start():
        _creation_status = "Creating a Visualizer receiver..."
    refresh_controls(force=True)


def hub_tick():
    global _hub_ticking, _next_poll, _hub_timer, _creation_status
    if _hub_ticking:
        return
    _hub_ticking = True
    try:
        result = _creator.poll()
        if result:
            _creation_status = result[1]
            _next_poll = 0.
        if _connection and time.monotonic() >= _next_poll:
            _next_poll = time.monotonic() + .5
            _receiver_catalog.tick()
            try:
                _connection.tick()
                current = snapshot()
            except Exception as error:
                _connection.request_stop()
                current = dict(connected=False, status=str(error), peers=[])
            if _connection.stopping and _active:
                _active.stop("QAROS connection ended")
            for proxy in controls():
                owner = proxy.GetClientSideObject()
                owner.update_receivers(current)
                if owner._publish_receivers:
                    publish_receivers(owner)
        if _connection and not _connection.running and _hub_timer and not _creator.running:
            _hub_timer.close()
            _hub_timer = None
        apply_receiver_edits()
        refresh_controls()
    finally:
        _hub_ticking = False


def can_stop(owner):
    return bool(_active and _active.owner() is owner and
                _active.transport.running and not _active.transport.stopping)


def refresh_controls(force=False):
    """Publish lifecycle changes through ParaView's existing SM/Qt bindings."""
    global _controls_signature
    signature = (id(_active), bool(_active and _active.transport.running),
                 bool(_active and _active.transport.stopping),
                 repr(snapshot()), _creator.running, _creation_status)
    if not force and signature == _controls_signature:
        return
    # All calls run on the GUI thread. Information-property changes drive the
    # standard GenericDecorator; no additional Qt binding or widget lookup.
    for proxy in controls(force=force):
        native = proxy.SMProxy
        if native.GetXMLName() == "QarosLiveRenderer":
            for name in ("CanStartStream", "CanStopStream", "CanConnect", "CanDisconnect", "CanSelectReceivers",
                         "CanCreateReceiver", "ConnectionStatus", "ReceiverCreationStatus", "ReceiverStatus", "ReceiversInfo", "StreamStatus"):
                prop = native.GetProperty(name)
                if prop is not None:
                    native.UpdatePropertyInformation(prop)
    _controls_signature = signature


class LiveController:
    def __init__(self, owner, host, transport, timer_factory=WindowsGuiTimer):
        self.owner = weakref.ref(owner)
        self.host, self.transport = host, transport
        self.timer = None
        self._ticking = False
        self.thread = threading.get_ident()
        self._timer_factory = timer_factory

    def attach(self):
        self.timer = self._timer_factory(self.tick)

    def stop(self, reason="Stop requested"):
        self.transport.request_stop(reason)
        refresh_controls()

    def tick(self):
        global _active
        if threading.get_ident() != self.thread or self._ticking:
            return
        self._ticking = True
        try:
            if not self.transport.stopping:
                try:
                    if self.owner() is None:
                        raise RuntimeError("QAROS Live controls were deleted")
                    self.host.validate_source()
                except Exception as error:
                    self.stop(str(error))
            self.transport.tick()
        except Exception as error:
            owner = self.owner()
            if owner:
                owner._error = str(error)
            self.stop("Transport error: " + str(error))
        finally:
            if not self.transport.running:
                if self.timer:
                    self.timer.close()
                    self.timer = None
                if _active is self:
                    _active = None
            self._ticking = False
            refresh_controls()


def start(owner, settings):
    global _active
    if _active:
        raise RuntimeError("A live stream is active or still stopping. Wait for Stopped before Start.")
    if not can_start(owner):
        raise RuntimeError("Connect to QAROS and check at least one available receiver before Start")
    selected = owner._selection.selected_ids()
    proxy = _require_gui()
    if str(Path(default_sdk_path(settings["sdk"])).resolve()) != _connection.sdk_root:
        raise RuntimeError("Disconnect and reconnect to QAROS after changing SDK Folder")
    host = ParaViewHostView(proxy, workspace_extent_m=settings["extent"],
                           size_multiplier=settings["scale"], render_scale=settings["resolution"])
    # Create the timer before any native workers, so timer creation failure
    # cannot strand a live transport. Its callback is armed only after setup.
    timer = WindowsGuiTimer(lambda: None)
    try:
        transport = HostTransport(_dll_path(), _connection.sdk_root, "selected", _log_folder(), host,
                                  connection=_connection, selected_peers=selected)
    except Exception:
        timer.close()
        host.close()
        raise
    controller = LiveController(owner, host, transport)
    controller.timer = timer
    timer.callback = controller.tick
    _active = controller
    try:
        transport.panels = SliceControls.for_view(transport, proxy)
        if transport.panels:
            transport.panel_status_text = transport.panels.status
    except Exception as error:
        transport.panel_status_text = str(error)
        transport.diagnostics.event("PANEL_ERROR " + str(error))
    # Offline saved choices are not part of this Start. The checkboxes must
    # describe the actual requested audience while a stream is running.
    owner._selection.checked = set(selected)
    owner._sync_checks()
    publish_receivers(owner)
    return controller


def shutdown():
    # Normal Stop is asynchronous. At interpreter exit only, give cancellation
    # a bounded opportunity to finish; never terminate the shared QAROS runtime.
    if _active:
        controller = _active
        controller.stop("ParaView is closing")
        deadline = time.monotonic() + 5
        while controller.transport.running and time.monotonic() < deadline:
            controller.tick()
            time.sleep(.01)
        if controller.timer:
            controller.timer.close()
    if _connection:
        _connection.request_stop()
        deadline = time.monotonic() + 5
        while _connection.running and time.monotonic() < deadline:
            _connection.tick()
            time.sleep(.01)
    if _hub_timer:
        _hub_timer.close()


atexit.register(shutdown)
