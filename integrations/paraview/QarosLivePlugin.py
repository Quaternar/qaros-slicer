"""Tools > Manage Plugins > Load New; then Sources > QAROS Live Renderer."""
import math
import re
from pathlib import Path
import sys
import weakref

_folder = Path(__file__).resolve().parent
if str(_folder) not in sys.path:
    sys.path.insert(0, str(_folder))

from paraview.util.vtkAlgorithm import VTKPythonAlgorithmBase, smproxy, smproperty, smdomain
from QarosParaViewLib import qarvtk_pv_controller as live
from QarosParaViewLib.qarvtk_pv_orientation import install_scene_tracking
from QarosParaViewLib.qarvtk_host_runtime import DeviceSelection, MAX_SELECTED_TARGETS
from QarosParaViewLib.slices import OpenFOAMOrthogonalSlices
from vtkmodules.vtkCommonCore import vtkDataArraySelection


@smproxy.source(name="QarosLiveRenderer", label="QAROS Live Renderer")
class QarosLiveRenderer(VTKPythonAlgorithmBase):
    """Control source: streams the active Render View, not a pipeline export.

    The empty output creates no visible geometry. Loading a saved state never
    starts a connection. Connect, check receivers, then press Start.
    """
    def __init__(self):
        super().__init__(nInputPorts=0, nOutputPorts=1, outputType="vtkPolyData")
        self._settings = dict(sdk="", target="both", extent=.65, scale=1., resolution=1.)
        self._controller = None
        self._error = ""
        self._cleanup = None
        self._selection = DeviceSelection()
        self._receivers = vtkDataArraySelection()
        self._syncing_receivers = False
        self._rows = ()
        self._publish_receivers = False
        owner = weakref.ref(self)
        def selection_changed(*_):
            obj = owner()
            if obj is not None:
                obj._selection_changed()
        self._receivers.AddObserver("ModifiedEvent", selection_changed)
        self.update_receivers(live.snapshot())
        install_scene_tracking()

    @staticmethod
    def _receiver_id(label):
        match = re.search(r"\[([0-9a-f]{32})\]", label)
        return match.group(1) if match else None

    def _selection_changed(self):
        if self._syncing_receivers:
            return
        previous = set(self._selection.checked)
        try:
            checked = {self._receiver_id(self._receivers.GetArrayName(i))
                       for i in range(self._receivers.GetNumberOfArrays())
                       if self._receivers.GetArraySetting(i)} - {None}
            if len(checked) > MAX_SELECTED_TARGETS:
                raise ValueError("Select at most eight receivers")
            if live._active:
                if not live.can_select(self):
                    raise RuntimeError("Receiver selection is busy or owned by another QAROS control")
                available = {p["id"] for p in self._selection.peers if p["available"]}
                if checked - previous - available:
                    raise ValueError("Select a connected receiver")
            self._selection.checked = checked
            if live._active and live._active.owner() is self:
                transport = live._active.transport
                transport.set_receivers(self._selection.requested_ids(transport.receiver_ids))
            self._error = ""
            self.Modified()
        except (ValueError, RuntimeError) as error:
            self._selection.checked = previous
            self._error = str(error)
            self._publish_receivers = True
        self._sync_checks()
        live.refresh_controls(force=True)

    def _sync_checks(self):
        self._syncing_receivers = True
        try:
            for i in range(self._receivers.GetNumberOfArrays()):
                label = self._receivers.GetArrayName(i)
                self._receivers.SetArraySetting(label, int(self._receiver_id(label) in self._selection.checked))
        finally:
            self._syncing_receivers = False

    def update_receivers(self, snapshot):
        pending = live.receiver_edits(self)
        old_peers = {p["id"]: p for p in self._selection.peers}
        self._selection.update(snapshot)
        present = {p["id"] for p in self._selection.peers}
        for key in pending:
            if key not in present and key in old_peers:
                self._selection.peers.append(dict(old_peers[key], available=False, presence="Offline"))
        visible = [p for p in self._selection.peers
                   if p["available"] or p["id"] in self._selection.checked or p["id"] in pending]
        rows = tuple((p["id"], (p.get("name") or "Receiver") + " (" +
            (p.get("device") or p["category"]) + ") [" + p["id"] + "]" +
            (" — offline" if not p["available"] else "")) for p in visible)
        if rows != self._rows:
            self._syncing_receivers = True
            try:
                self._receivers.RemoveAllArrays()
                for key, label in rows:
                    self._receivers.AddArray(label, int(key in self._selection.checked))
                self._rows = rows
                live.publish_receivers(self, pending=pending)
            finally:
                self._syncing_receivers = False

    @smproperty.xml('''<Property name="ConnectQAROS" label="Connect to QAROS" command="ConnectQAROS"
        panel_widget="command_button"><Hints><PropertyWidgetDecorator type="GenericDecorator"
        mode="enabled_state" property="CanConnect" value="1"/></Hints></Property>''')
    def ConnectQAROS(self):
        try:
            live.connect(self._settings)
            self._error = ""
        except Exception as error:
            self._error = str(error)
        live.refresh_controls(force=True)
        print(self.GetConnectionStatus(), flush=True)

    @smproperty.xml('''<Property name="DisconnectQAROS" label="Disconnect from QAROS" command="DisconnectQAROS"
        panel_widget="command_button"><Hints><PropertyWidgetDecorator type="GenericDecorator"
        mode="enabled_state" property="CanDisconnect" value="1"/></Hints></Property>''')
    def DisconnectQAROS(self):
        try:
            live.disconnect()
        except Exception as error:
            self._error = str(error)
        live.refresh_controls(force=True)

    @smproperty.intvector(name="CanConnect", information_only="1", number_of_elements="1", default_values="1", panel_visibility="never")
    def GetCanConnect(self):
        return int(live.can_connect())

    @smproperty.intvector(name="CanDisconnect", information_only="1", number_of_elements="1", default_values="0", panel_visibility="never")
    def GetCanDisconnect(self):
        return int(live.can_disconnect())

    @smproperty.intvector(name="CanSelectReceivers", information_only="1", number_of_elements="1", default_values="0", panel_visibility="never")
    def GetCanSelectReceivers(self):
        return int(live.can_select(self))

    @smproperty.stringvector(name="ConnectionStatus", information_only="1")
    def GetConnectionStatus(self):
        return (self._error + "\n" if self._error else "") + live.snapshot().get("status", "Disconnected")

    @smproperty.xml('''<StringVectorProperty name="ReceiversInfo" command="GetReceivers"
        number_of_elements_per_command="2" information_only="1" si_class="vtkSIDataArraySelectionProperty"/>
        <StringVectorProperty name="Receivers" label="Stream to" information_property="ReceiversInfo"
        command="GetReceivers" number_of_elements_per_command="2" element_types="2 0"
        repeat_command="1" si_class="vtkSIDataArraySelectionProperty">
          <Documentation>Check up to eight receivers. Selection applies immediately, also during streaming.
          New devices appear automatically and are unchecked. Uncheck all to pause delivery.
          Stop keeps the same QAROS source connected for the next Start.</Documentation>
          <ArraySelectionDomain name="array_list"><RequiredProperties>
            <Property function="ArrayList" name="ReceiversInfo"/>
          </RequiredProperties></ArraySelectionDomain>
          <Hints><PropertyWidgetDecorator type="GenericDecorator" mode="enabled_state"
            property="CanSelectReceivers" value="1"/></Hints>
        </StringVectorProperty>''')
    def GetReceivers(self):
        return self._receivers

    @smproperty.stringvector(name="ReceiverStatus", information_only="1", panel_visibility="default")
    def GetReceiverStatus(self):
        visible = {key for key, label in self._rows}
        offline = [p for p in self._selection.peers if not p["available"] and p["id"] in visible]
        return ("Offline: " + "; ".join((p.get("name") or "Receiver") + " [" + p["id"][:8] + "]"
                for p in offline)) if offline else "Receiver selection applies immediately. No Apply is needed."

    @smproperty.intvector(name="CanCreateReceiver", information_only="1", number_of_elements="1", default_values="0", panel_visibility="never")
    def GetCanCreateReceiver(self):
        return int(bool(live._connection and live._connection.running and not live._connection.stopping and not live._creator.running))

    @smproperty.xml('''<Property name="NewVisualizerReceiver" label="New Visualizer receiver"
        command="NewVisualizerReceiver" panel_widget="command_button"><Hints>
        <PropertyWidgetDecorator type="GenericDecorator" mode="enabled_state"
        property="CanCreateReceiver" value="1"/></Hints></Property>''')
    def NewVisualizerReceiver(self):
        if self.GetCanCreateReceiver():
            live.create_receiver()

    @smproperty.stringvector(name="ReceiverCreationStatus", information_only="1")
    def GetReceiverCreationStatus(self):
        return live._creation_status

    def _set(self, key, value):
        if value == self._settings.get(key):
            return
        if self._controller and self._controller.transport.running:
            raise RuntimeError("Stop streaming before applying new connection or workspace settings")
        self._settings[key] = value
        self.Modified()

    @smproperty.stringvector(name="SDKFolder", default_values="")
    def SetSDKFolder(self, value):
        self._set("sdk", str(value or ""))

    @smproperty.intvector(name="Target", default_values=0, panel_visibility="never")
    @smdomain.xml('''<EnumerationDomain name="enum">
        <Entry text="Visualizer + headset" value="0"/>
        <Entry text="Visualizer only" value="1"/>
        <Entry text="Headset only" value="2"/>
        </EnumerationDomain>
        <Hints><PropertyWidgetDecorator type="GenericDecorator" mode="enabled_state"
            property="CanStartStream" value="1"/></Hints>''')
    def SetTarget(self, value):
        if value not in (0, 1, 2):
            raise ValueError("Invalid streaming target")
        self._set("target", ("both", "visualizer", "headset")[value])

    @smproperty.doublevector(name="WorkspaceLongestEdgeCm", default_values=65.)
    @smdomain.doublerange(min=5., max=500.)
    def SetWorkspaceLongestEdgeCm(self, value):
        if not math.isfinite(value) or not 5 <= value <= 500:
            raise ValueError("Workspace longest edge must be between 5 and 500 cm")
        self._set("extent", value / 100.)

    @smproperty.doublevector(name="SizeMultiplier", default_values=1.)
    @smdomain.doublerange(min=.125, max=8.)
    def SetSizeMultiplier(self, value):
        if not math.isfinite(value) or not .125 <= value <= 8.:
            raise ValueError("Size multiplier must be between 1/8x and 8x")
        self._set("scale", float(value))

    @smproperty.doublevector(name="RenderResolutionPercent", default_values=100.)
    @smdomain.doublerange(min=25., max=100.)
    def SetRenderResolutionPercent(self, value):
        if not math.isfinite(value) or not 25 <= value <= 100:
            raise ValueError("Render resolution must be between 25% and 100%")
        self._set("resolution", value / 100.)

    @smproperty.xml('''<Property name="StartStream" label="Start streaming"
        command="StartStream" panel_widget="command_button">
        <Hints><PropertyWidgetDecorator type="GenericDecorator" mode="enabled_state"
            property="CanStartStream" value="1"/></Hints>
        </Property>''')
    def StartStream(self):
        try:
            controller = live.start(self, self._settings)
            if self._cleanup:
                self._cleanup.detach()
            self._controller = controller
            self._cleanup = weakref.finalize(self, controller.stop, "QAROS Live controls were deleted")
            self._error = ""
        except Exception as error:
            self._error = str(error)
        live.refresh_controls(force=True)
        print(self.GetStatus(), flush=True)

    @smproperty.xml('''<Property name="StopStream" label="Stop streaming"
        command="StopStream" panel_widget="command_button">
        <Hints><PropertyWidgetDecorator type="GenericDecorator" mode="enabled_state"
            property="CanStopStream" value="1"/></Hints>
        </Property>''')
    def StopStream(self):
        if self._controller:
            self._controller.stop()
        live.refresh_controls(force=True)
        print(self.GetStatus(), flush=True)

    @smproperty.intvector(name="CanStartStream", information_only="1", number_of_elements="1",
                          default_values="0", panel_visibility="never")
    def GetCanStartStream(self):
        return int(live.can_start(self))

    @smproperty.intvector(name="CanStopStream", information_only="1", number_of_elements="1",
                          default_values="0", panel_visibility="never")
    def GetCanStopStream(self):
        return int(live.can_stop(self))

    @smproperty.xml('''<Property name="ShowStatus" label="Show status and log folder"
        command="ShowStatus" panel_widget="command_button"/>''')
    def ShowStatus(self):
        print(self.GetStatus(), flush=True)
        if self._controller:
            transport = self._controller.transport
            print(transport.resolution_status + "\nLogs: " + str(transport.log_folder), flush=True)

    @smproperty.stringvector(name="StreamStatus", information_only="1")
    def GetStatus(self):
        status = self._controller.transport.status() if self._controller else "Stopped"
        if self._controller and self._controller.transport.running:
            panel_status = self._controller.transport.panel_status_text
            if panel_status:
                status += "\n" + panel_status
        return (self._error + "\n" if self._error else "") + status

    def RequestData(self, request, in_info, out_info):
        from vtkmodules.vtkCommonDataModel import vtkPolyData
        vtkPolyData.GetData(out_info).Initialize()
        return 1


install_scene_tracking()
