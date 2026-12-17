"""Opt-in rendering of passive OOXML snapshots using desktop Office on Windows."""

import subprocess
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from defusedxml.ElementTree import fromstring

from seekfolio.documents import MAX_ARCHIVE_BYTES, MAX_FILE_BYTES
from seekfolio.library import FileAccessError
from seekfolio.runtime import worker_command

SUPPORTED = {".docx": "Word", ".xlsx": "Excel", ".pptx": "PowerPoint"}


def validate(data, ext):
    """Refuse external references, macros, embedded programs and active fields."""
    if ext not in SUPPORTED or len(data) > MAX_FILE_BYTES:
        raise FileAccessError("版式预览支持 DOCX、XLSX 和 PPTX。")
    try:
        with ZipFile(BytesIO(data)) as package:
            members = package.infolist()
            if len(members) > 5000 or sum(m.file_size for m in members) > MAX_ARCHIVE_BYTES:
                raise ValueError()
            for entry in members:
                name = entry.filename.lower()
                if any(
                    x in name
                    for x in (
                        "/embeddings/",
                        "/activex/",
                        "externallinks/",
                        "vbaproject",
                        "connections.xml",
                        "querytables/",
                    )
                ):
                    raise ValueError()
                if name.endswith((".rels", ".xml")):
                    if entry.file_size > 8 * 1024**2:
                        raise ValueError()
                    raw = package.read(entry)
                    if b"macroenabled" in raw.lower():
                        raise ValueError()
                    for node in fromstring(raw).iter():
                        if (
                            node.tag.rsplit("}", 1)[-1]
                            in {"fldSimple", "instrText", "f", "oleObject", "altChunk"}
                            or node.get("TargetMode", "").lower() == "external"
                        ):
                            raise ValueError()
    except (BadZipFile, ValueError, RuntimeError, KeyError, SyntaxError, OSError) as exc:
        raise FileAccessError("此文件含外链、公式、嵌入内容或格式异常，保留文字预览。") from exc


def convert(library, file):
    if sys.platform != "win32" or file.extension not in SUPPORTED or file.status != "ready":
        raise FileAccessError("请先选择已索引的 DOCX、XLSX 或 PPTX 文件。")
    data = library.verified_snapshot(file)
    if file.sha256 is None:
        raise FileAccessError("文件尚未就绪。")
    temp = library.paths.temporary
    temp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp) as work:
        source = Path(work) / ("snapshot" + file.extension)
        dest = Path(work) / "preview.pdf"
        source.write_bytes(data)
        try:
            result = subprocess.run(
                worker_command("seekfolio.office_preview", str(source)),
                timeout=45,
                creationflags=subprocess.CREATE_NO_WINDOW,
                capture_output=True,
            )
            if result.returncode == 2:
                raise FileAccessError("文件包含外链、公式、嵌入内容或格式异常，保留文字预览。")
            if result.returncode or not dest.is_file() or dest.stat().st_size > MAX_FILE_BYTES:
                raise OSError()
            if not library.content_current(file):
                raise FileAccessError("文件已变化，请重新检索。")
            return dest.read_bytes()
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FileAccessError("无法生成版式预览，请确认已安装桌面 Office。") from exc


def worker(source):
    from win32com.client import DispatchEx

    ext = source.suffix
    try:
        validate(source.read_bytes(), ext)
    except FileAccessError:
        return 2
    target = str(source.with_name("preview.pdf"))
    app = DispatchEx(SUPPORTED[ext] + ".Application")
    original = app.AutomationSecurity
    doc = None
    try:
        app.AutomationSecurity = 3
        if ext == ".docx":
            app.DisplayAlerts = 0
            doc = app.Documents.Open(
                str(source),
                ConfirmConversions=False,
                ReadOnly=True,
                AddToRecentFiles=False,
                Visible=False,
            )
            doc.ExportAsFixedFormat(target, 17)
        elif ext == ".xlsx":
            app.DisplayAlerts = False
            doc = app.Workbooks.Open(str(source), UpdateLinks=0, ReadOnly=True, AddToMru=False)
            doc.ExportAsFixedFormat(0, target)
        else:
            doc = app.Presentations.Open(str(source), ReadOnly=True, WithWindow=False)
            doc.SaveAs(target, 32)
    finally:
        try:
            if doc is not None:
                if ext == ".pptx":
                    doc.Close()
                else:
                    doc.Close(False)
        finally:
            app.AutomationSecurity = original
            # PowerPoint can share an existing interactive server. Leave its lifetime to COM.
            if ext != ".pptx":
                app.Quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(worker(Path(sys.argv[1])))
