#!/usr/bin/env python3
"""Package the Windows ParaView Live plugin and its OpenFOAM presets."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "integrations" / "paraview"
BUILD = "paraview-live-r7.1"
SDK_SHA = "231b63f8bd59e126ae199223e31c5efabf36eefbca36cd4ab5fb375991837a77"
APP_TAG = "paraview.qaros.quaternar"


def read_dll(path, markers):
    native = Path(path).read_bytes()
    if len(native) < 64 or native[:2] != b"MZ":
        raise ValueError(f"Expected a Windows x64 DLL: {path}")
    offset = struct.unpack_from("<I", native, 0x3c)[0]
    if native[offset:offset + 6] != b"PE\0\0\x64\x86":
        raise ValueError(f"Expected a Windows x64 DLL: {path}")
    for marker in markers:
        if marker.encode() not in native:
            raise ValueError(f"{path} is missing {marker}")
    return native


def package(dll, controls, output):
    installation = (ROOT / "docs/PARAVIEW_LIVE.md").read_text(encoding="utf-8")
    installation = installation.replace("../integrations/paraview/LICENSE", "LICENSE")
    installation = installation.replace("../third_party/KHRONOS-LICENSE.txt", "KHRONOS-LICENSE.txt")
    payload = {
        "Release/qarvtk-paraview-host-r7.dll": read_dll(dll, (
            f'"header_sha256":"{SDK_SHA}"', '"host_abi":5', '"panel_input":1',
            f'"stable_app_tag":"{APP_TAG}"', "Host build: paraview-r7.1 (ABI 5)")),
        "Release/qarvtk-paraview-controls.dll": read_dll(controls, (
            "qaros_openfoam_time_update", "qaros_openfoam_time_action", "qarvtk-paraview-host-r7.dll")),
        "QarosParaViewLib/__init__.py": b'"""Private ParaView live renderer support."""\n',
        "INSTALLATION.md": installation.encode("utf-8"),
        "KHRONOS-LICENSE.txt": (ROOT / "third_party/KHRONOS-LICENSE.txt").read_bytes(),
    }
    for name in ("QarosLivePlugin.py", "openfoam_startup.py", "Start-OpenFOAM.ps1",
                 "LICENSE", "LICENSE-qaros-vtk.txt", "LICENSE-qaros-qt.txt"):
        payload[name] = (SOURCE / name).read_bytes()
    modules = (ROOT / "integrations/slicer/qarvtk_host_diagnostics.py",
               *SOURCE.glob("qarvtk_host_*.py"), *SOURCE.glob("qarvtk_pv_*.py"),
               *(SOURCE / f"{name}.py" for name in ("controls", "dam_break", "playback", "slices", "tube")))
    for module in modules:
        payload[f"QarosParaViewLib/{module.name}"] = module.read_bytes()
    for path in (SOURCE / "demo").rglob("*"):
        if path.is_file():
            payload[path.relative_to(SOURCE).as_posix()] = path.read_bytes()

    info = dict(build=BUILD, paraview="5.12.1", host_abi=5, sdk_version="0.10.0-rc.4.16+793871a8",
                sdk_header_sha256=SDK_SHA, app_tag=APP_TAG, max_receivers=8, runtime_included=False,
                features=["openfoam_orthogonal_slices", "openfoam_timeline", "gpu_composite_volume",
                          "Tube3D", "FlexibleDamBreak"],
                files={name: hashlib.sha256(data).hexdigest() for name, data in sorted(payload.items())})
    payload["PARAVIEW_LIVE_INFO.json"] = (json.dumps(info, indent=2) + "\n").encode()
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / "QAROS-ParaView-Live.zip"
    with ZipFile(archive, "w", ZIP_DEFLATED) as stream:
        for name, data in sorted(payload.items()):
            entry = ZipInfo("QAROS-ParaView-Live/" + name, (2026, 11, 22, 0, 0, 0))
            entry.compress_type = ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            stream.writestr(entry, data)
    with ZipFile(archive) as stream:
        if stream.testzip():
            raise ValueError("ZIP CRC failure")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_text(digest + "  " + archive.name + "\n", encoding="ascii")
    print(f"{archive}: {digest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dll", type=Path, required=True)
    parser.add_argument("--controls", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "package" / "paraview")
    args = parser.parse_args()
    package(args.dll, args.controls, args.output)
