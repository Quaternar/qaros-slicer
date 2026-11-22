"""Presentation preset for the solids4Foam Flexible Dam Break dataset."""
from contextlib import contextmanager, ExitStack, nullcontext

from paraview import simple as pv
from vtkmodules.vtkRenderingCore import vtkActor, vtkCompositePolyDataMapper


REGIONS = ("/fluid/internalMesh", "/solid/internalMesh")
MAX_CACHE_KIB = 256 * 1024
PREVIEWS = {}


def native_layers(displays):
    return tuple(display.GetClientSideObject().GetActiveRepresentation() for display in displays)


class PreparedPreview:
    def __init__(self, slices, displays, frames, initial_time, volume=None):
        self.slices = slices
        self.displays = displays
        self.frames = frames
        self.time = initial_time
        self.desktop_time = initial_time
        self.volume = volume
        self.frame_interval = .4 if volume else .1
        self.slice_settings = self.current_slice_settings()
        self.preview_slice = None
        self.slice_at = None
        self.actors = []
        self.renderer = None
        for _ in displays:
            mapper = vtkCompositePolyDataMapper()
            actor = vtkActor()
            actor.SetMapper(mapper)
            actor.VisibilityOff()
            self.actors.append((actor, mapper))

    def current_slice_settings(self):
        from .slices import POSITIONS, VISIBILITIES

        return tuple(self.slices.GetPropertyValue(name) for name in POSITIONS + VISIBILITIES)

    def set_time(self, time):
        self.time = time

    def sync_time(self, time):
        self.time = self.desktop_time = time
        if self.volume:
            self.volume.sync_time(time)

    @property
    def active(self):
        return self.time != self.desktop_time and self.time in self.frames

    def attach(self, renderer):
        for actor, _ in self.actors:
            renderer.AddActor(actor)
        self.renderer = renderer
        if self.volume:
            self.volume.attach(renderer)

    def detach(self):
        if self.renderer is not None:
            if self.volume:
                self.volume.detach(self.renderer)
            for actor, _ in self.actors:
                self.renderer.RemoveActor(actor)
            self.renderer = None

    @contextmanager
    def frame(self):
        if not self.active:
            yield
            return
        frame = self.frames[self.time]
        settings = self.current_slice_settings()
        if settings != self.slice_settings:
            if self.slice_at != (self.time, settings):
                # This pipeline ends at the cut. Update only that filter when
                # the original planes have been moved since preparation.
                self.slices.UpdatePipeline(self.time)
                data = self.slices.GetClientSideObject().GetOutputDataObject(0)
                self.preview_slice = data.NewInstance()
                self.preview_slice.ShallowCopy(data)
                self.slice_at = (self.time, settings)
            frame = (self.preview_slice, *frame[1:])
        with ExitStack() as restore, self.volume.frame(self.time) if self.volume else nullcontext():
            for layer, data, (actor, mapper) in zip(native_layers(self.displays), frame, self.actors):
                if layer is None or not hasattr(layer, "GetActor"):
                    continue
                original = layer.GetActor()
                if not original.GetVisibility():
                    continue
                style = original.GetMapper()
                mapper.SetScalarVisibility(style.GetScalarVisibility())
                mapper.SetScalarMode(style.GetScalarMode())
                mapper.SetColorMode(style.GetColorMode())
                mapper.SetLookupTable(style.GetLookupTable())
                mapper.SetScalarRange(style.GetScalarRange())
                mapper.SetUseLookupTableScalarRange(style.GetUseLookupTableScalarRange())
                if style.GetArrayName():
                    mapper.SelectColorArray(style.GetArrayName())
                if mapper.GetInputDataObject(0, 0) != data:
                    mapper.SetInputDataObject(data)
                actor.SetProperty(original.GetProperty())
                actor.SetUserMatrix(original.GetMatrix())
                original.VisibilityOff()
                restore.callback(original.VisibilityOn)
                actor.VisibilityOn()
                restore.callback(actor.VisibilityOff)
            yield


def prepare_preview(source, slices, displays, view, times, initial_time, volume=None):
    if source.SMProxy.GetXMLName() != "TemporalCache":
        if volume:
            raise ValueError("3dTube requires a prepared time cache for volume playback")
        return
    print(f"Preparing Visualizer geometry for {len(times)} time steps", flush=True)
    layers = native_layers(displays)
    native_view = view.GetClientSideObject()
    frames = {}
    cached_kib = 0
    try:
        for time in times:
            native_view.SetViewTime(time)
            native_view.Update()
            frame = []
            for layer in layers:
                data = layer.GetRenderedDataObject(0)
                snapshot = data.NewInstance()
                snapshot.DeepCopy(data)
                cached_kib += snapshot.GetActualMemorySize()
                frame.append(snapshot)
            if volume:
                cached_kib += volume.prepare_frame(time)
            if cached_kib > MAX_CACHE_KIB:
                if volume:
                    raise ValueError("3dTube prepared frames exceed the 256 MiB budget")
                print("Visualizer geometry exceeded 256 MiB; computing it on demand", flush=True)
                return
            frames[time] = tuple(frame)
    finally:
        native_view.SetViewTime(initial_time)
        native_view.Update()
    if volume:
        volume.show_desktop(native_view.GetRenderer(), initial_time)
    PREVIEWS[slices.SMProxy.GetGlobalID()] = PreparedPreview(slices, displays, frames, initial_time, volume)
    print(f"Prepared {len(frames)} Visualizer frames ({cached_kib / 1024:.1f} MiB)", flush=True)


def cache_time_steps(reader, times):
    """Prepare this small, solved case before connecting to the receiver."""
    if len(times) < 2:
        return reader

    cache = pv.TemporalCacheSource(registrationName="Cached OpenFOAM time steps",
                                   Input=reader, CacheSize=len(times))
    algorithm = cache.GetClientSideObject()
    cached_kib = 0
    print(f"Preparing {len(times)} OpenFOAM time steps for playback", flush=True)
    for time in times:
        cache.UpdatePipeline(time)
        # The reader's first update can report large, temporary allocation
        # capacities. Count the snapshots retained by the cache instead.
        cached_kib += algorithm.GetOutputDataObject(0).GetActualMemorySize()
        if cached_kib > MAX_CACHE_KIB:
            pv.Delete(cache)
            print("OpenFOAM time cache exceeded 256 MiB; reading steps on demand", flush=True)
            return reader
    print(f"Cached {len(times)} OpenFOAM time steps ({cached_kib / 1024:.1f} MiB)", flush=True)
    return cache


def build_view(source, slices_type, view, time):
    fluid = pv.ExtractBlock(registrationName="Fluid", Input=source)
    fluid.Selectors = ["//fluid/internalMesh"]
    fluid.UpdatePipeline(time)
    if "alpha.water" not in fluid.CellData.keys() or "U" not in fluid.CellData.keys():
        raise ValueError("The dam-break preset needs alpha.water and U in the fluid region")

    slices = slices_type(registrationName="OpenFOAM X/Y/Z slices", Input=fluid)
    slices.SetPropertyWithName("ShowXSlice", 0)
    slices.SetPropertyWithName("ShowYSlice", 0)
    slices.UpdatePipeline(time)
    slice_display = pv.Show(slices, view)
    pv.ColorBy(slice_display, ("CELLS", "alpha.water"))
    phase = pv.GetColorTransferFunction("alpha.water")
    phase.RGBPoints = [0.0, 0.075, 0.10, 0.15, 1.0, 0.06, 0.25, 0.54]
    phase.AutomaticRescaleRangeMode = "Never"
    slice_display.Ambient = 1.0
    slice_display.Diffuse = 0.0

    water = pv.Threshold(registrationName="Water volume fraction ≥ 0.5", Input=fluid)
    water.Scalars = ("CELLS", "alpha.water")
    water.LowerThreshold = 0.5
    water.UpperThreshold = 1.1
    water.UpdatePipeline(time)
    water_display = pv.Show(water, view)
    pv.ColorBy(water_display, ("CELLS", "U", "Magnitude"))
    speed = pv.GetColorTransferFunction("U")
    speed.RGBPoints = [
        0.0, 0.05, 0.30, 0.82,
        0.8, 0.02, 0.64, 0.92,
        1.8, 0.35, 0.92, 0.86,
        3.2, 0.99, 0.82, 0.34,
    ]
    speed.AutomaticRescaleRangeMode = "Never"
    water_display.Ambient = 0.6
    water_display.Diffuse = 0.4
    water_display.SetScalarBarVisibility(view, True)
    legend = pv.GetScalarBar(speed, view)
    legend.Title = "Water speed (m/s)"
    legend.ComponentTitle = ""

    barrier = pv.ExtractBlock(registrationName="Elastic barrier", Input=source)
    barrier.Selectors = ["//solid/internalMesh"]
    barrier.UpdatePipeline(time)
    if barrier.GetDataInformation().GetNumberOfCells() == 0:
        raise ValueError("No solid region was found in the dam-break case")
    barrier_display = pv.Show(barrier, view)
    barrier_display.DiffuseColor = (0.95, 0.47, 0.18)
    barrier_display.Ambient = 0.55
    return slices, (slice_display, water_display, barrier_display)
