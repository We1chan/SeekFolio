# PyInstaller specification for a shared-runtime GUI and console worker.
import hashlib
import os
from importlib.metadata import distributions
from pathlib import Path

import onnxruntime
from PyInstaller.utils.hooks import collect_data_files, copy_metadata

project = Path(SPECPATH).parent
assets = Path(os.environ["SEEKFOLIO_INSTALLER_ASSETS"])
expected = {
    "bge-small-zh-v1.5.onnx": "69a0b846f4f116b5e6aabf9546ea6754d02264f3211a13a1bd69b31b8040749a",
    "mobilenetv3-small.onnx": "d36eea8c3298d339c232581dff18beed6651eacd607d0a531b7bdb100f8dc713",
    "mobilenetv3-small.json": "697bd60337931e54bd8d58b6ef8b587de6d97c59241940810d4759e25e9885bc",
}
datas = []
for name, digest in expected.items():
    source = assets / name
    with source.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError(f"Model checksum mismatch: {name}")
    datas.append((str(source), "seekfolio/resources/models"))

datas += collect_data_files("rapidocr")
datas += collect_data_files("jieba")
datas += copy_metadata("rapidocr")
datas += [(str(project / "src/seekfolio/resources/bge-vocab.txt"), "seekfolio/resources")]
datas += [(str(project / "src/seekfolio/resources/BGE-LICENSE.txt"), "licenses/models")]
datas += [(str(project / "installer/THIRD_PARTY.md"), "licenses")]
datas += [(str(item), "licenses/standard") for item in (project / "installer/licenses").glob("*.txt")]
datas += [
    (str(Path(onnxruntime.__file__).parent / name), "licenses/onnxruntime")
    for name in ("LICENSE", "ThirdPartyNotices.txt")
]

# Include license files published with installed dependency distributions.
for dist in distributions():
    name = dist.metadata.get("Name", "unknown").replace("/", "_")
    for item in dist.files or ():
        parts = item.parts
        if not parts or not parts[0].endswith(".dist-info"):
            continue
        if len(parts) < 2 or not (
            parts[1].lower() == "licenses"
            or parts[-1].lower().startswith(("license", "copying", "notice"))
        ):
            continue
        source = Path(dist.locate_file(item))
        if source.is_file():
            destination = Path("licenses") / f"{name}-{dist.version}" / Path(*parts[1:-1])
            datas.append((str(source), str(destination)))

hidden = [
    "rapidocr.main",
    "win32api",
    "win32file",
    "win32job",
    "win32timezone",
    "pythoncom",
    "pywintypes",
]
excluded = ["pytest", "IPython", "matplotlib", "torch", "tensorflow", "paddle", "openvino"]
if os.environ.get("SEEKFOLIO_BUILD_TESTER") == "1":
    hidden.append("bundle_probe")
else:
    excluded.append("bundle_probe")

a = Analysis(
    [str(project / "installer/entry.py")],
    pathex=[str(project / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    excludes=excluded,
)
pyz = PYZ(a.pure)
gui = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name="SeekFolio", console=False,
    icon=os.environ.get("SEEKFOLIO_INSTALLER_ICON"),
)
worker = EXE(pyz, a.scripts, [], exclude_binaries=True, name="SeekFolioWorker", console=True)
executables = [gui, worker]
if os.environ.get("SEEKFOLIO_BUILD_TESTER") == "1":
    executables.append(
        EXE(pyz, a.scripts, [], exclude_binaries=True, name="SeekFolioTester", console=True)
    )
bundle = COLLECT(*executables, a.binaries, a.datas, strip=False, upx=False, name="SeekFolio")
