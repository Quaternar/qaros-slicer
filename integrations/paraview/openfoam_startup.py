"""Open a case and prepare a view in the ParaView desktop."""
import os
from pathlib import Path

from paraview import simple as pv


def case_marker(path):
    path = path.resolve(strict=True)
    directory = path if path.is_dir() else path.parent
    if not (directory / "constant").is_dir():
        raise ValueError(f"Expected the root of a reconstructed OpenFOAM case: {directory}")
    if path.is_dir():
        path = directory / f"{directory.name}.foam"
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            pass
    elif path.suffix.lower() != ".foam":
        raise ValueError(f"Expected a .foam file: {path}")
    return path


def prepare(path, plugin_dir, preset="Default"):
    path = case_marker(path)
    plugin = {"__name__": __name__}
    pv.LoadPlugin(str(plugin_dir / "QarosLivePlugin.py"), remote=False, ns=plugin)
    reader = pv.OpenFOAMReader(registrationName=path.stem, FileName=str(path),
                               SkipZeroTime=0, ListtimestepsaccordingtocontrolDict=0)
    reader.SMProxy.InvokeCommand("Refresh")
    reader.UpdatePipelineInformation()
    regions = list(reader.MeshRegions.Available)
    internal = [name for name in regions if name.rsplit("/", 1)[-1] == "internalMesh"]
    if not internal:
        pv.Delete(reader)
        raise ValueError(f"No internal mesh in {path}. Check the case and its mesh selection.")
    dam_break = preset == "FlexibleDamBreak"
    tube = preset == "Tube3D"
    preset_view = dam_break or tube
    if preset_view:
        from QarosParaViewLib import dam_break as cached_scene
    if dam_break:
        if not set(cached_scene.REGIONS).issubset(internal):
            pv.Delete(reader)
            raise ValueError("The dam-break preset needs the fluid and solid OpenFOAM regions")
        reader.MeshRegions = list(cached_scene.REGIONS)
        reader.CellArrays = ["U", "alpha.water"]
    elif tube:
        if "/fluid/internalMesh" not in internal:
            pv.Delete(reader)
            raise ValueError("Tube3D needs the 3dTube fluid region")
        reader.MeshRegions = ["/fluid/internalMesh"]
        reader.CellArrays = ["p"]
    else:
        reader.MeshRegions = internal
    times = list(reader.TimestepValues)
    animation = pv.GetAnimationScene()
    animation.UpdateAnimationUsingDataTimeSteps()
    desired_time = .32 if dam_break else .006 if tube else None
    data_time = (min(times, key=lambda time: abs(time - desired_time)) if preset_view
                 else times[-1]) if times else None
    if data_time is not None:
        animation.AnimationTime = data_time
    reader.UpdatePipeline(data_time)
    if not reader.GetDataInformation().GetNumberOfCells():
        pv.Delete(reader)
        raise ValueError(f"ParaView did not read any internal cells from {path}.")

    source = cached_scene.cache_time_steps(reader, times) if dam_break else reader
    view = pv.GetActiveViewOrCreate("RenderView")
    slices_type = plugin["QAROSOpenFOAMOrthogonalSlices"]
    volume = None
    if dam_break:
        slices, displays = cached_scene.build_view(source, slices_type, view, data_time)
    elif tube:
        from QarosParaViewLib import tube as tube_scene

        slices, displays, volume = tube_scene.build_view(source, slices_type, view, data_time, times)
        source = volume.fluid
    else:
        slices = slices_type(registrationName="OpenFOAM X/Y/Z slices", Input=reader)
        slices.UpdatePipeline(data_time)
        display = pv.Show(slices, view)
        fields = slices.CellData.keys()
        selected = next((name for name in ("p", "p_rgh", "U") if name in fields), None)
        if selected:
            pv.ColorBy(display, ("CELLS", selected))
            display.RescaleTransferFunctionToDataRange(False, True)
            display.SetScalarBarVisibility(view, True)

    outline = pv.Outline(registrationName="OpenFOAM domain bounds", Input=source)
    outline_display = pv.Show(outline, view)
    outline_display.DiffuseColor = (0.72, 0.74, 0.78)
    if preset_view:
        cached_scene.prepare_preview(source, slices, (*displays, outline_display), view, times, data_time, volume)
    view.CameraViewUp = (0, 1, 0) if preset_view else (0, 0, 1)
    bounds = source.GetDataInformation().GetBounds()
    center = tuple((bounds[index] + bounds[index + 1]) / 2 for index in (0, 2, 4))
    span = max(bounds[index + 1] - bounds[index] for index in (0, 2, 4))
    view.CenterOfRotation = center
    view.CameraFocalPoint = center
    if dam_break:
        view.CameraPosition = (center[0] + 0.12 * span, center[1] + 0.04 * span, center[2] + 2.7 * span)
    else:
        view.CameraPosition = (center[0] + span * 2, center[1] - span * 3, center[2] + span * 2)
    pv.ResetCamera(view)
    pv.Render(view)
    stream = plugin["QAROSLiveRenderer"](registrationName="QAROS Live Renderer")
    stream.UpdatePipeline()
    pv.SetActiveSource(stream)
    pv.SetActiveView(view)
    return reader, slices, outline, stream, view


if "QAROS_OPENFOAM_CASE" in os.environ:
    prepare(Path(os.environ["QAROS_OPENFOAM_CASE"]), Path(os.environ["QAROS_OPENFOAM_PLUGIN_DIR"]),
            os.environ.get("QAROS_OPENFOAM_PRESET", "Default"))
