"""Run with ParaView 5.12.1 pvpython after building the package."""
from pathlib import Path
import os

from paraview import servermanager, simple as pv
from vtkmodules.vtkCommonDataModel import vtkMultiBlockDataSet


package = Path(os.environ["QAROS_PARAVIEW_PLUGIN_DIR"])
plugins = {"__name__": __name__}
pv.LoadPlugin(str(package / "QarosLivePlugin.py"), remote=False, ns=plugins)
assert "QAROSLiveRenderer" in plugins
stream = plugins["QAROSLiveRenderer"]()
assert stream.SMProxy.GetXMLName() == "QarosLiveRenderer"
assert "QAROSOpenFOAMStream" not in plugins
reader = pv.OpenFOAMReader(FileName=str(package / "demo" / "demo.foam"), SkipZeroTime=0,
                           ListtimestepsaccordingtocontrolDict=0)
reader.SMProxy.InvokeCommand("Refresh")
reader.UpdatePipelineInformation()
assert list(reader.TimestepValues) == [0.0, 1.0], (list(reader.TimestepValues), reader.SkipZeroTime)
reader.MeshRegions = ["internalMesh"]
reader.UpdatePipeline(0.0)
assert reader.GetDataInformation().GetNumberOfCells() == 2
slices = plugins["QAROSOpenFOAMOrthogonalSlices"](Input=reader)
slices.SetPropertyWithName("XPositionPercent", 25.0)


def output_at(time):
    pv.GetAnimationScene().AnimationTime = time
    slices.UpdatePipeline(time)
    result = servermanager.Fetch(slices)
    assert result.GetNumberOfBlocks() == 3
    assert [result.GetMetaData(i).Get(vtkMultiBlockDataSet.NAME()) for i in range(3)] == list("XYZ")
    return result


def leaf(dataset):
    parts = dataset.NewIterator()
    parts.VisitOnlyLeavesOn()
    parts.SkipEmptyNodesOn()
    parts.InitTraversal()
    assert not parts.IsDoneWithTraversal()
    return parts.GetCurrentDataObject()


def check_cells(result, lower, upper):
    cells = leaf(result).GetCellData()
    assert cells.GetArray("p").GetRange() == (lower, upper)
    assert cells.GetArray("U").GetNumberOfComponents() == 3


first = output_at(0.0)
check_cells(first.GetBlock(0), 10., 10.)
check_cells(first.GetBlock(1), 10., 20.)
check_cells(first.GetBlock(2), 10., 20.)
assert abs(leaf(first.GetBlock(0)).GetBounds()[0] - 0.5) < 1e-6

slices.SetPropertyWithName("XPositionPercent", 75.0)
slices.SetPropertyWithName("ShowYSlice", 0)
later = output_at(1.0)
check_cells(later.GetBlock(0), 40., 40.)
assert abs(leaf(later.GetBlock(0)).GetBounds()[0] - 1.5) < 1e-6
assert later.GetBlock(1) is None
check_cells(later.GetBlock(2), 30., 40.)

slices.SetPropertyWithName("XPositionPercent", 100.0)
edge = output_at(1.0)
check_cells(edge.GetBlock(0), 40., 40.)
assert abs(leaf(edge.GetBlock(0)).GetBounds()[0] - 2.0) < 1e-5
print("OpenFOAM 5.12.1 plugin, all axes, cell fields, and time steps passed.", flush=True)

from QarosParaViewLib.dam_break import cache_time_steps
from QarosParaViewLib.playback import Playback

reader_calls = []
reader.GetClientSideObject().AddObserver("StartEvent", lambda *_: reader_calls.append(1))
cached = cache_time_steps(reader, [0.0, 1.0])
before = len(reader_calls)
for time in (0.0, 1.0, 0.0):
    cached.UpdatePipeline(time)
assert len(reader_calls) == before

cached_slices = plugins["QAROSOpenFOAMOrthogonalSlices"](Input=cached)
scene = pv.GetAnimationScene()
scene.AnimationTime = 1.0
player = Playback(cached_slices, scene)
assert player.update(10.0, True, Playback.SEEK, 0)[1] and player.live_seek
assert not player.update(10.01, True, Playback.SEEK, 1)[1]
assert player.update(10.1, True)[1] and scene.AnimationTime == 1.0
print("Cached steps avoid reader execution and apply the final scrub position.", flush=True)
