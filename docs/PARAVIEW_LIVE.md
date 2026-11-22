# QAROS Live Renderer for ParaView — r7.1

Windows x64 ParaView 5.12.1 and QAROS **0.10.0-rc.4.16+793871a8**, host ABI 5.
Restart ParaView after updating the Python adapter and native bridge together.
Keep `QarosLivePlugin.py`, `QarosParaViewLib`, and `Release` in the same folder.

## Connect and select receivers

1. Tools → Manage Plugins → Load New → `QarosLivePlugin.py`, as a local plugin.
2. Open data in the built-in connection and select its 3D Render View.
3. Sources → QAROS Live Renderer → Apply.
4. Click **Connect to QAROS**. Approve **ParaView live renderer** in QAROS on
   its first connection. Leave SDK Folder empty for the installed QAROS.
5. Check receivers in **Stream to**, then click **Start streaming**.
   Up to eight exact receivers can be selected together.

After a QAROS upgrade from 0.9, approve ParaView again if prompted and pair
headsets with the 0.10 installation. Update the headset player in the
Visualizer's **Devices** tab before starting a headset stream.

Receiver checkboxes apply immediately during streaming, without Apply. Adding
or removing one receiver preserves the other receiver's transport. Unchecking
all pauses delivery; checking one resumes it. Other settings keep ParaView's
normal Apply behavior. ParaView can still highlight Apply after a checkbox
click even though the receiver change has already taken effect.

The Hub list refreshes every half second. Current Visualizer names are read
about once per second from its optional local MCP endpoint on a background
thread; SDK IDs remain the routing identity. If that endpoint is unavailable,
the list uses SDK names. New devices are unchecked. Selected disconnected
devices remain visible as **offline**, so they can be unchecked. A new device
with the same name never inherits an old selection.

**New Visualizer receiver** creates and starts one asynchronously through the
Visualizer's local MCP endpoint, including while streaming.

**Stop streaming** cancels workers and releases senders asynchronously. Wait
for cleanup before Start. Stop keeps the same Hub session, source peer and
workspace for the next Start. **Disconnect from QAROS** closes that session
after streaming stops. ParaView uses the stable app tag
`paraview.qaros.quaternar`, separate from Slicer. All control sources in one
ParaView process share one connection; one control owns the active stream.
Deleting its control or closing its view stops streaming on the GUI thread.

Saved states retain receiver choices and scene orientation, but never connect
or start streaming on load. Reconnect explicitly. Disconnect before changing
SDK Folder. The legacy Target property remains hidden for old states.

## Scene and resolution

The active Render View becomes one workspace, centred and proportionally
fitted to **65 cm** along its longest edge. Workspace Longest Edge Cm (5–500),
Size Multiplier (1/8–8) and Render Resolution Percent (25–100) apply on the next
Start. Stop before changing them. Lower render resolution changes image
quality; the plugin does not lower it automatically.

The remembered dominant signed CameraViewUp axis establishes the scene frame.
Orbit, zoom and roll do not change that frame across Stop/Start. Actual data
and display transforms remain live. Replacing the visible root data establishes
a new scene frame.

Opaque surfaces, Surface With Edges, Wireframe, Points and surface slices are
supported, along with a single compatible GPU Composite volume such as 3dTube.
This adapter uses the local Windows desktop
GUI, ParaView's VTK/Qt and GPU textures, without CPU image readback, pvserver
or MPI. Headset players must match the installed QAROS version.

## OpenFOAM cases

Load the same `QarosLivePlugin.py` and open a reconstructed `.foam` case in
ParaView. To expose the QAROS slice panel, show one **QAROS OpenFOAM Orthogonal
Slices** filter in the streamed Render View. **QAROS Live Renderer** starts the
stream for all scenes. The panel adds **Play/Pause**, **Stop** and a time slider
for cases with multiple time steps. In Visualizer Debug mode, press **H** to
enable the simulated hand for panel input.

`Start-OpenFOAM.ps1` loads this plugin, opens a case and prepares its view.
It also runs the small bundled example when called without a case path.

```powershell
.\Start-OpenFOAM.ps1
.\Start-OpenFOAM.ps1 'D:\openFOAM\cases\3d-tube\data\3dTube\3dTube.foam' -Preset Tube3D
.\Start-OpenFOAM.ps1 'D:\openFOAM\cases\flexible-dam-break\data\Stiffness_5e6_high\flexibleDamBreak.foam' -Preset FlexibleDamBreak
```

`Tube3D` renders 21 saved pressure fields on a regular 3D grid and mirrors the
computed quarter of the fluid mesh across both symmetry planes. The three
cutting planes use the mesh of each time step and can move during playback.
The saved steps play at 0.4 seconds per step for inspection.
[3dTube data](https://zenodo.org/records/19210800)

`FlexibleDamBreak` caches all 201 steps and colours the water geometry by
speed. The time slider updates while dragging in both prepared presets.
[Flexible Dam Break data](https://zenodo.org/records/19556133)

## Rendering and synchronization

Every receiver has its own cancellable SDK begin/show cycle. Each can queue
one stereo frame. The bounded FIFO feeds the **original ParaView renderer,
render window, actors, mappers, shaders and materials** on the GUI thread.
Scene drawing remains serial in one ParaView instance.

```mermaid
flowchart LR
    A[Worker A: SDK begin] --> Q[Bounded fair GUI queue]
    B[Worker B: SDK begin] --> Q
    Q --> GUI[Original ParaView renderer: left and right eye]
    GUI --> COPY[GPU color/depth copies in the original GL command stream]
    COPY --> F[Insert and flush completion fence; release GUI slot]
    F --> WA[Worker A: own GPU fence wait, SDK show]
    F --> WB[Worker B: own GPU fence wait, SDK show]
    WA --> A
    WB --> B
```

Only the worker owning a frame waits for its completion. The next receiver can
draw while the previous worker waits for the GPU or SDK show. ParaView's desktop
event loop does not wait for SDK begin/show. Drawing still occupies the same
GUI thread and GPU as the desktop and QAROS mixers.

r6 removes the eight normal per-plane `glFinish` calls from each stereo frame.
Copies are ordered after the original drawing in the same GL command stream,
before borrowed source textures can be reused. One flushed completion fence
protects the four SDK planes; each receiver waits on its own shared completion
context before submitting or releasing those textures. Scene shaders and
materials are not exported, converted or replaced.

Cancellation retains SDK textures until the render scope has unwound and GPU
copies finish. A partial-copy failure is fenced before cleanup. Lost-context
failures retire the sender without submitting invalid textures. An exceptional
fence-allocation failure uses a conservative finish on that error path only.
Stop detaches the workspace audience before destroying senders. A receiver
negotiation times out after five seconds and retries after two seconds while
healthy receivers continue. The persistent workspace stays until Disconnect.

The default is full configured resolution and uncapped source cadence.
Set `QARVTK_HOST_GPU_COPY_MODE=conservative` to test the earlier synchronization
path or `QARVTK_HOST_SOURCE_FPS=0..120` to test a per-receiver frame-rate cap
(0 leaves it uncapped).

## Build the native bridge

Use Visual Studio 2022 with the Desktop development with C++ workload, CMake
3.20 or later and Qt 5.15.2 MSVC x64. Run these commands from the repository root.
Set `CMAKE_PREFIX_PATH` to the Qt installation on your machine.

```powershell
git submodule update --init external/qaros-qt
cmake -S integrations/paraview/native -B build-paraview -G 'Visual Studio 17 2022' -A x64 '-DQAROS_SDK_ROOT=C:/Program Files/Quaternar/QAROS' '-DCMAKE_PREFIX_PATH=C:/Qt/5.15.2/msvc2019_64'
cmake --build build-paraview --config Release
ctest --test-dir build-paraview -C Release --output-on-failure
python scripts/package_paraview_live.py --dll build-paraview/Release/qarvtk-paraview-host-r7.dll --controls build-paraview/Release/qarvtk-paraview-controls.dll
```

GPU tests require a Windows graphics session. The packager writes the ZIP and
checksum to `package/paraview`. Extract the ZIP and point the Python tests at
the extracted directory.

```powershell
$env:QAROS_PARAVIEW_PLUGIN_DIR = (Resolve-Path 'package/paraview/QAROS-ParaView-Live').Path
& 'D:/ParaView 5.12.1/bin/pvpython.exe' integrations/paraview/tests/test_paraview.py
& 'D:/ParaView 5.12.1/bin/pvpython.exe' --force-offscreen-rendering integrations/paraview/tests/test_desktop.py
```

The build checks the installed SDK header SHA-256
`231b63f8bd59e126ae199223e31c5efabf36eefbca36cd4ab5fb375991837a77`.
See [LICENSE](../integrations/paraview/LICENSE) and [the Khronos notice](../third_party/KHRONOS-LICENSE.txt).
