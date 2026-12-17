"""Locate the console worker in source and packaged applications."""

import sys
from pathlib import Path


def worker_command(module: str, *arguments: str) -> list[str]:
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        mode = {
            "seekfolio.documents": "--parser",
            "seekfolio.pdf_render": "--pdf-render",
            "seekfolio.office_preview": "--office-preview",
        }[module]
        return [str(executable.with_name("SeekFolioWorker.exe")), mode, *arguments]
    if executable.stem.lower() == "pythonw":
        executable = executable.with_name("python.exe")
    return [str(executable), "-m", module, *arguments]
