"""Orthogonal cuts of the OpenFOAM reader's volume mesh."""
import math

from paraview.util.vtkAlgorithm import VTKPythonAlgorithmBase, smdomain, smproperty, smproxy
from vtkmodules.vtkCommonDataModel import vtkDataObject, vtkMultiBlockDataSet, vtkPlane
from vtkmodules.vtkCommonExecutionModel import vtkStreamingDemandDrivenPipeline as Pipeline
from vtkmodules.vtkFiltersCore import vtkPlaneCutter


AXES = "XYZ"
POSITIONS = tuple(f"{axis}PositionPercent" for axis in AXES)
VISIBILITIES = tuple(f"Show{axis}Slice" for axis in AXES)
PROXY_NAME = "QarosOpenFOAMOrthogonalSlices"


@smproxy.filter(name=PROXY_NAME, label="QAROS OpenFOAM Orthogonal Slices")
@smproperty.input(name="Input")
@smdomain.datatype(dataTypes=["vtkDataSet"], composite_data_supported=True)
class OpenFOAMOrthogonalSlices(VTKPythonAlgorithmBase):
    def __init__(self):
        super().__init__(nInputPorts=1, inputType="vtkDataObject", outputType="vtkMultiBlockDataSet")
        self.positions = [50.0] * 3
        self.enabled = [True] * 3
        self.cutters = []
        for index in range(3):
            plane = vtkPlane()
            plane.SetNormal(*(float(axis == index) for axis in range(3)))
            cutter = vtkPlaneCutter()
            cutter.SetPlane(plane)
            cutter.InterpolateAttributesOn()
            self.cutters.append(cutter)

    def _set_position(self, index, value):
        if not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError("Slice position must be between 0 and 100 percent")
        if value != self.positions[index]:
            self.positions[index] = value
            self.Modified()

    @smproperty.doublevector(name=POSITIONS[0], label="X position (%)", default_values=50)
    @smdomain.doublerange(min=0, max=100)
    def SetX(self, value):
        self._set_position(0, value)

    @smproperty.doublevector(name=POSITIONS[1], label="Y position (%)", default_values=50)
    @smdomain.doublerange(min=0, max=100)
    def SetY(self, value):
        self._set_position(1, value)

    @smproperty.doublevector(name=POSITIONS[2], label="Z position (%)", default_values=50)
    @smdomain.doublerange(min=0, max=100)
    def SetZ(self, value):
        self._set_position(2, value)

    def _show(self, index, value):
        if bool(value) != self.enabled[index]:
            self.enabled[index] = bool(value)
            self.Modified()

    @smproperty.intvector(name=VISIBILITIES[0], label="Show X slice", default_values=1)
    @smdomain.xml('<BooleanDomain name="bool"/>')
    def ShowX(self, value):
        self._show(0, value)

    @smproperty.intvector(name=VISIBILITIES[1], label="Show Y slice", default_values=1)
    @smdomain.xml('<BooleanDomain name="bool"/>')
    def ShowY(self, value):
        self._show(1, value)

    @smproperty.intvector(name=VISIBILITIES[2], label="Show Z slice", default_values=1)
    @smdomain.xml('<BooleanDomain name="bool"/>')
    def ShowZ(self, value):
        self._show(2, value)

    def RequestInformation(self, request, in_info, out_info):
        source = in_info[0].GetInformationObject(0)
        target = out_info.GetInformationObject(0)
        for key in (Pipeline.TIME_STEPS(), Pipeline.TIME_RANGE()):
            if source.Has(key):
                target.CopyEntry(source, key)
            else:
                target.Remove(key)
        return 1

    def RequestData(self, request, in_info, out_info):
        source = vtkDataObject.GetData(in_info[0])
        output = vtkMultiBlockDataSet.GetData(out_info)
        output.Initialize()
        output.SetNumberOfBlocks(3)
        for index, axis in enumerate(AXES):
            output.GetMetaData(index).Set(vtkMultiBlockDataSet.NAME(), axis)
        bounds = [0.0] * 6
        source.GetBounds(bounds)
        if not all(math.isfinite(value) for value in bounds) or any(
                bounds[index] > bounds[index + 1] for index in (0, 2, 4)):
            return 1
        time_key = vtkDataObject.DATA_TIME_STEP()
        if source.GetInformation().Has(time_key):
            output.GetInformation().CopyEntry(source.GetInformation(), time_key)
        else:
            output.GetInformation().Remove(time_key)
        center = [(bounds[2 * i] + bounds[2 * i + 1]) / 2 for i in range(3)]
        for index, cutter in enumerate(self.cutters):
            low, high = bounds[2 * index:2 * index + 2]
            if not self.enabled[index] or high <= low:
                continue
            origin = list(center)
            # Cut infinitesimally inside the mesh at the two slider endpoints.
            fraction = min(1.0 - 1e-7, max(1e-7, self.positions[index] / 100))
            origin[index] = low + fraction * (high - low)
            cutter.GetPlane().SetOrigin(*origin)
            cutter.SetInputDataObject(source)
            cutter.Update()
            result = cutter.GetOutputDataObject(0)
            copy = result.NewInstance()
            copy.ShallowCopy(result)
            output.SetBlock(index, copy)
        return 1
