"""Build a self-contained per-user Windows MSI from the locked wheel and CPython 3.12."""

import msilib as msi
import os
import shutil
import subprocess
import sys
import tempfile
from msilib import schema, sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.2.1"  # MSI numeric build for 0.2.0.dev1
OUT = ROOT / "dist" / "SeekFolio-0.2.0.dev1-x64.msi"


def command(*args):
    subprocess.run(args, cwd=ROOT, check=True)


def prepare(tmp):
    package = tmp / "package"
    runtime = package / "runtime"
    runtime.mkdir(parents=True)
    home = Path(sys.base_prefix)
    for name in (
        "python.exe",
        "pythonw.exe",
        "python3.dll",
        "python312.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "LICENSE.txt",
    ):
        shutil.copyfile(home / name, runtime / name)
    for directory in ("DLLs", "Lib"):
        shutil.copytree(
            home / directory,
            runtime / directory,
            ignore=shutil.ignore_patterns(
                "site-packages", "__pycache__", "*.pyc", "test", "idlelib", "ensurepip"
            ),
        )
    site = runtime / "Lib" / "site-packages"
    command(
        "uv",
        "export",
        "--locked",
        "--no-dev",
        "--no-emit-project",
        "--quiet",
        "--format",
        "requirements-txt",
        "--output-file",
        tmp / "requirements.txt",
    )
    command(
        "uv",
        "pip",
        "install",
        "--target",
        site,
        "--require-hashes",
        "--no-deps",
        "-r",
        tmp / "requirements.txt",
    )
    command("uv", "build", "--wheel", "--no-sources", "--out-dir", tmp / "wheels")
    (wheel,) = (tmp / "wheels").glob("*.whl")
    command("uv", "pip", "install", "--target", site, "--no-deps", wheel)
    command(
        "rustc",
        "--edition=2024",
        "-O",
        ROOT / "packaging/launcher.rs",
        "-o",
        package / "SeekFolio.exe",
    )
    command(
        runtime / "python.exe",
        "-I",
        "-B",
        "-c",
        "import seekfolio._core,seekfolio.ui.window,rapidocr,win32file",
    )
    command(
        runtime / "python.exe",
        "-I",
        "-B",
        "-m",
        "seekfolio",
        "--check",
        "--data-dir",
        tmp / "smoke",
    )
    return package


def build(package, output):
    db = msi.init_database(
        str(output),
        schema,
        "SeekFolio",
        "{0E7396D5-7042-41D8-BE82-22577DC891FD}",
        VERSION,
        "SeekFolio",
    )
    for table in ("InstallExecuteSequence", "AdminExecuteSequence", "AdvtExecuteSequence"):
        msi.add_data(db, table, getattr(sequence, table))
    msi.add_data(db, "Property", [("ARPCOMMENTS", "SeekFolio 0.2.0.dev1"), ("ARPNOMODIFY", "1")])
    msi.add_data(
        db,
        "Directory",
        [
            ("TARGETDIR", None, "SourceDir"),
            ("LocalAppDataFolder", "TARGETDIR", "."),
            ("ProgramMenuFolder", "TARGETDIR", "."),
            ("Programs", "LocalAppDataFolder", "Programs"),
            ("APP", "Programs", "SEEKFO~1|SeekFolio"),
        ],
    )
    msi.Feature(db, "Desktop", "SeekFolio", "Windows desktop application", 1)
    cab = msi.CAB("payload.cab")
    dirs = {package: "APP"}
    count = 0
    for folder, subdirs, files in os.walk(package):
        subdirs[:] = sorted(
            d
            for d in subdirs
            if d
            not in {
                "__pycache__",
                "tests",
                "Scripts",
                "bin",
                "qml",
                "typesystems",
                "glue",
                "include",
            }
            or d == "bin"
            and Path(folder).name != "site-packages"
        )
        current = Path(folder)
        directory = dirs[current]
        for sub in subdirs:
            key = f"D{len(dirs)}"
            dirs[current / sub] = key
            msi.add_data(db, "Directory", [(key, directory, f"{key}|{sub}")])
        files = sorted(
            f
            for f in files
            if not f.endswith((".pyc", ".pyo", ".pdb", ".obj", ".lib", ".exp", ".pyi"))
            and f != "direct_url.json"
        )
        if not files:
            continue
        component = "C" + directory
        msi.add_data(
            db, "Component", [(component, msi.gen_uuid(), directory, 256, None, f"F{count + 1}")]
        )
        msi.add_data(db, "FeatureComponents", [("Desktop", component)])
        for name in files:
            path = current / name
            count += 1
            fid = f"F{count}"
            cab.append(str(path), name, fid)
            msi.add_data(
                db,
                "File",
                [(fid, component, f"{fid}|{name}", path.stat().st_size, None, None, 512, count)],
            )
            if name == "SeekFolio.exe" and directory == "APP":
                msi.add_data(
                    db,
                    "Shortcut",
                    [
                        (
                            "StartMenu",
                            "ProgramMenuFolder",
                            "SEEKFO~1|SeekFolio",
                            component,
                            f"[#{fid}]",
                            None,
                            "SeekFolio",
                            None,
                            None,
                            None,
                            1,
                            "APP",
                        )
                    ],
                )
    print(f"Compressing {count} files", flush=True)
    cab.commit(db)
    db.Commit()


def main():
    OUT.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT / "data" / "tmp", prefix="sfmsi-") as work:
        tmp = Path(work)
        package = prepare(tmp)
        build(package, tmp / OUT.name)
        (tmp / OUT.name).replace(OUT)
    print(OUT)


if __name__ == "__main__":
    main()
