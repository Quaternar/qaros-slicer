"""Volume and orthogonal cuts of the solids4Foam 3dTube fluid region."""
from contextlib import contextmanager

import numpy as np
from paraview import simple as pv
from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
from vtkmodules.vtkCommonDataModel import vtkImageData, vtkPiecewiseFunction
from vtkmodules.vtkFiltersCore import vtkResampleToImage
from vtkmodules.vtkRenderingCore import vtkColorTransferFunction, vtkVolume, vtkVolumeProperty
from vtkmodules.vtkRenderingVolumeOpenGL2 import vtkOpenGLGPUVolumeRayCastMapper

from .dam_break import cache_time_steps


class PressureVolume:
    def __init__(self, fluid, bounds):
        self.fluid = fluid
        self.images = {}
        self.minimum, self.maximum = float("inf"), -float("inf")
        self.resample = vtkResampleToImage()
        spans = [bounds[i + 1] - bounds[i] for i in (0, 2, 4)]
        if min(spans) <= 0:
            raise ValueError("3dTube needs a nonempty three-dimensional fluid mesh")
        self.resample.SetSamplingDimensions(*(max(24, round(96 * span / max(spans))) for span in spans))
        self.resample.SetUseInputBounds(False)
        margin = max(spans) * .025
        self.resample.SetSamplingBounds(*(v + (-margin if i % 2 == 0 else margin)
                                          for i, v in enumerate(bounds)))
        self.property = vtkVolumeProperty()
        self.property.SetInterpolationTypeToLinear()
        self.property.SetScalarOpacityUnitDistance(min(spans) * .39)
        self.desktop = self.make_actor()
        self.live = self.make_actor()
        self.live.VisibilityOff()

    def make_actor(self):
        mapper = vtkOpenGLGPUVolumeRayCastMapper()
        mapper.SetBlendModeToComposite()
        mapper.SetAutoAdjustSampleDistances(False)
        volume = vtkVolume()
        volume.SetMapper(mapper)
        volume.SetProperty(self.property)
        return volume

    def prepare_frame(self, time):
        self.fluid.UpdatePipeline(time)
        mesh = self.fluid.GetClientSideObject().GetOutputDataObject(0)
        self.resample.SetInputDataObject(mesh)
        self.resample.Update()
        sampled = self.resample.GetOutput()
        fields = sampled.GetPointData()
        pressure = fields.GetArray("p")
        mask = fields.GetArray("vtkValidPointMask")
        if pressure is None or mask is None:
            raise ValueError("Cannot sample 3dTube pressure on the 3D grid")
        values = vtk_to_numpy(pressure).astype(np.float32, copy=True)
        valid = vtk_to_numpy(mask).astype(bool) & np.isfinite(values)
        if not valid.any():
            raise ValueError(f"3dTube has no valid pressure samples at t={time:g}")
        self.minimum = min(self.minimum, float(values[valid].min()))
        self.maximum = max(self.maximum, float(values[valid].max()))
        values[~valid] = np.nan
        data = numpy_to_vtk(values, deep=True)
        data.SetName("p")
        image = vtkImageData()
        image.CopyStructure(sampled)
        image.GetPointData().SetScalars(data)
        self.images[time] = image
        return image.GetActualMemorySize()

    def show_desktop(self, renderer, time):
        color = vtkColorTransferFunction()
        opacity = vtkPiecewiseFunction()
        width = max(self.maximum - self.minimum, 1.e-6)
        outside = self.minimum - width * .15
        opacity.AddPoint(outside, 0.)
        opacity.AddPoint(self.minimum - width * .02, 0.)
        for image in self.images.values():
            scalars = image.GetPointData().GetScalars()
            values = vtk_to_numpy(scalars)
            values[~np.isfinite(values)] = outside
            scalars.Modified()
        for fraction, rgb, alpha in (
                (0., (.05, .24, .65), .035),
                (.18, (.06, .48, .82), .075),
                (.45, (.12, .86, .86), .16),
                (.73, (.94, .64, .22), .32),
                (1., (1., .89, .49), .55)):
            scalar = self.minimum + fraction * width
            color.AddRGBPoint(scalar, *rgb)
            opacity.AddPoint(scalar, alpha)
        self.property.SetColor(color)
        self.property.SetScalarOpacity(opacity)
        lut = pv.GetColorTransferFunction("p")
        lut.AutomaticRescaleRangeMode = "Never"
        lut.RGBPoints = [value for index in range(color.GetSize())
                         for value in self.color_point(color, index)]
        for volume in (self.desktop, self.live):
            volume.GetMapper().SetSampleDistance(min(self.images[time].GetSpacing()) * 1.4)
        self.sync_time(time)
        renderer.AddVolume(self.desktop)

    @staticmethod
    def color_point(color, index):
        point = [0.] * 6
        color.GetNodeValue(index, point)
        return point[:4]

    def sync_time(self, time):
        image = self.images.get(time)
        self.desktop.SetVisibility(image is not None)
        if image is not None:
            self.desktop.GetMapper().SetInputData(image)

    def attach(self, renderer):
        renderer.AddVolume(self.live)

    def detach(self, renderer):
        renderer.RemoveVolume(self.live)

    @contextmanager
    def frame(self, time):
        mapper = self.live.GetMapper()
        image = self.images[time]
        if mapper.GetInput() != image:
            mapper.SetInputData(image)
        self.desktop.VisibilityOff()
        self.live.VisibilityOn()
        try:
            yield
        finally:
            self.live.VisibilityOff()
            self.desktop.VisibilityOn()


def build_view(source, slices_type, view, time, times):
    quadrant = pv.ExtractBlock(registrationName="Solved fluid quadrant", Input=source)
    quadrant.Selectors = ["//fluid/internalMesh"]
    half = pv.Reflect(registrationName="Reflect across X symmetry plane", Input=quadrant,
                      Plane="X", Center=0., CopyInput=1)
    tube = pv.Reflect(registrationName="Reflect across Y symmetry plane", Input=half,
                      Plane="Y", Center=0., CopyInput=1)
    orientation = pv.Transform(registrationName="Orient the tube for QAROS", Input=tube)
    orientation.Transform.Rotate = [0., 90., 0.]
    fluid = cache_time_steps(orientation, times)
    fluid.UpdatePipeline(time)
    if "p" not in fluid.CellData.keys():
        raise ValueError("The 3dTube preset needs the pressure field p in the fluid region")

    slices = slices_type(registrationName="OpenFOAM X/Y/Z slices", Input=fluid)
    slices.SetPropertyWithName("XPositionPercent", 57)
    slices.UpdatePipeline(time)
    display = pv.Show(slices, view)
    pv.ColorBy(display, ("CELLS", "p"))
    display.Ambient = 1.
    display.Diffuse = 0.
    display.SetScalarBarVisibility(view, True)
    pv.GetScalarBar(pv.GetColorTransferFunction("p"), view).Title = "Kinematic pressure (m²/s²)"
    volume = PressureVolume(fluid, fluid.GetDataInformation().GetBounds())
    return slices, (display,), volume
