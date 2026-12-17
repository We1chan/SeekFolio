import hashlib
import os
import subprocess
import sys
from pathlib import Path

from seekfolio import documents, windows
from seekfolio.config import AppPaths
from seekfolio.library import Library
from seekfolio.runtime import worker_command
from seekfolio.search import Search
from seekfolio.storage import LocalStore


def _test_digests(monkeypatch, bge: bytes, image: bytes, labels: bytes) -> None:
    from seekfolio import embeddings, image_labels

    for module, prefix, data in (
        (embeddings, "MODEL", bge),
        (image_labels, "_MODEL", image),
        (image_labels, "_CONFIG", labels),
    ):
        monkeypatch.setattr(module, prefix + "_BYTES", len(data))
        monkeypatch.setattr(module, prefix + "_SHA256", hashlib.sha256(data).hexdigest())


def test_frozen_parser_uses_console_worker(tmp_path: Path, monkeypatch) -> None:
    executable = tmp_path / "SeekFolio.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))
    assert worker_command("seekfolio.office_preview", "document.docx") == [
        str(tmp_path / "SeekFolioWorker.exe"),
        "--office-preview",
        "document.docx",
    ]
    assert documents._parser_command("--batch") == [
        str(tmp_path / "SeekFolioWorker.exe"),
        "--parser",
        "--batch",
    ]


def test_frozen_login_startup_uses_desktop_executable(tmp_path: Path, monkeypatch) -> None:
    executable = tmp_path / "SeekFolio.exe"
    executable.touch()
    (tmp_path / "pythonw.exe").touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setattr(windows.AppPaths, "resolve", lambda: AppPaths(tmp_path / "library"))
    assert windows.startup_command() == subprocess.list2cmdline(
        [str(executable), "--tray", "--data-dir", str(tmp_path / "library")]
    )


def test_bundled_models_are_fallbacks_without_overwriting_local_models(
    tmp_path: Path, monkeypatch
) -> None:
    bundled = tmp_path / "application" / "_internal" / "seekfolio" / "resources" / "models"
    bundled.mkdir(parents=True)
    bge, image, labels = b"valid BGE", b"valid image model", b"valid classes"
    _test_digests(monkeypatch, bge, image, labels)
    (bundled / "bge-small-zh-v1.5.onnx").write_bytes(bge)
    (bundled / "mobilenetv3-small.onnx").write_bytes(image)
    (bundled / "mobilenetv3-small.json").write_bytes(labels)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled.parents[2]), raising=False)
    paths = AppPaths(tmp_path / "library")
    assert paths.model == bundled / "bge-small-zh-v1.5.onnx"
    assert paths.image_model == bundled / "mobilenetv3-small.onnx"
    local = paths.root / "models"
    paths.prepare()
    store = LocalStore(paths.database)
    store.initialize()
    search = Search(Library(paths, store))
    assert search.semantic.path == paths.model
    assert search.visual.model.parent == search.reranker.model.parent == local
    local.mkdir(parents=True, exist_ok=True)
    (local / "bge-small-zh-v1.5.onnx").write_bytes(bge)
    (local / "mobilenetv3-small.onnx").write_bytes(image)
    (local / "mobilenetv3-small.json").write_bytes(labels)
    assert paths.model == local / "bge-small-zh-v1.5.onnx"
    assert paths.image_model == local / "mobilenetv3-small.onnx"
    assert paths.model.read_bytes() == bge
    assert paths.image_model.read_bytes() == image


def test_partial_local_image_model_uses_complete_bundle_without_overwriting(
    tmp_path: Path, monkeypatch
) -> None:
    bundled = tmp_path / "app" / "_internal" / "seekfolio" / "resources" / "models"
    bundled.mkdir(parents=True)
    bge, image, labels = b"valid BGE", b"bundled model", b"bundled classes"
    _test_digests(monkeypatch, bge, image, labels)
    (bundled / "mobilenetv3-small.onnx").write_bytes(image)
    (bundled / "mobilenetv3-small.json").write_bytes(labels)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled.parents[2]), raising=False)
    paths = AppPaths(tmp_path / "old library")
    local = paths.root / "models" / "mobilenetv3-small.onnx"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"unfinished local model")
    assert paths.image_model == bundled / "mobilenetv3-small.onnx"
    assert local.read_bytes() == b"unfinished local model"
    assert not local.with_suffix(".json").exists()


def test_corrupt_user_models_fall_back_without_modification(tmp_path: Path, monkeypatch) -> None:
    bge, image, labels = b"valid BGE", b"valid image", b"valid labels"
    _test_digests(monkeypatch, bge, image, labels)
    bundled = tmp_path / "app" / "_internal" / "seekfolio" / "resources" / "models"
    bundled.mkdir(parents=True)
    for name, data in (
        ("bge-small-zh-v1.5.onnx", bge),
        ("mobilenetv3-small.onnx", image),
        ("mobilenetv3-small.json", labels),
    ):
        (bundled / name).write_bytes(data)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled.parents[2]), raising=False)
    paths = AppPaths(tmp_path / "legacy library")
    local = paths.root / "models"
    local.mkdir(parents=True)
    for name, data in (
        ("bge-small-zh-v1.5.onnx", b"x" * len(bge)),
        ("mobilenetv3-small.onnx", b"x" * len(image)),
        ("mobilenetv3-small.json", labels),
    ):
        (local / name).write_bytes(data)
    assert paths.model == bundled / "bge-small-zh-v1.5.onnx"
    assert paths.image_model == bundled / "mobilenetv3-small.onnx"
    assert "内置" in paths.model_notice and "内置" in paths.image_model_notice
    assert (local / "bge-small-zh-v1.5.onnx").read_bytes() == b"x" * len(bge)
    assert (local / "mobilenetv3-small.onnx").read_bytes() == b"x" * len(image)
    from seekfolio.search import Search

    paths.prepare()
    store = LocalStore(paths.database)
    store.initialize()
    assert "内置" in Search(Library(paths, store)).semantic.status


def test_no_valid_bundled_or_user_model_is_reported_disabled(tmp_path: Path, monkeypatch) -> None:
    from seekfolio.search import Search

    bge, image, labels = b"valid BGE", b"valid image", b"valid labels"
    _test_digests(monkeypatch, bge, image, labels)
    bundled = tmp_path / "app" / "_internal" / "seekfolio" / "resources" / "models"
    bundled.mkdir(parents=True)
    (bundled / "bge-small-zh-v1.5.onnx").write_bytes(b"broken")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled.parents[2]), raising=False)
    paths = AppPaths(tmp_path / "library")
    paths.prepare()
    paths.local_model.parent.mkdir()
    paths.local_model.write_bytes(b"broken")
    store = LocalStore(paths.database)
    store.initialize()
    search = Search(Library(paths, store))
    assert "语义检索未启用" in search.semantic.status
    assert "校验" in search.semantic.status
    assert paths.local_model.read_bytes() == b"broken"


def test_no_valid_user_or_bundled_image_model_is_offline_disabled(tmp_path: Path, monkeypatch):
    bge, image, labels = b"valid BGE", b"valid image", b"valid labels"
    _test_digests(monkeypatch, bge, image, labels)
    bundled = tmp_path / "app" / "_internal" / "seekfolio" / "resources" / "models"
    bundled.mkdir(parents=True)
    (bundled / "mobilenetv3-small.onnx").write_bytes(b"broken bundled")
    (bundled / "mobilenetv3-small.json").write_bytes(labels)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled.parents[2]), raising=False)
    paths = AppPaths(tmp_path / "library")
    paths.prepare()
    paths.local_image_model.parent.mkdir()
    paths.local_image_model.write_bytes(b"broken local")
    paths.local_image_model.with_suffix(".json").write_bytes(labels)
    store = LocalStore(paths.database)
    store.initialize()
    parser = Library(paths, store)._document_parser()
    try:
        assert parser.image_model is None
        assert paths.image_model_valid is False
        assert "图片模型" in paths.image_model_notice
        assert paths.local_image_model.read_bytes() == b"broken local"
    finally:
        parser.close()


def test_model_cache_detects_same_size_rewrite_with_restored_modified_time(
    tmp_path: Path, monkeypatch
) -> None:
    # Some filesystems expose the same change timestamp for both writes.
    monkeypatch.setattr("seekfolio.config._change_time", lambda _: 1)
    bge, image, labels = b"valid BGE", b"valid image", b"valid labels"
    _test_digests(monkeypatch, bge, image, labels)
    bundled = tmp_path / "app" / "_internal" / "seekfolio" / "resources" / "models"
    bundled.mkdir(parents=True)
    (bundled / "bge-small-zh-v1.5.onnx").write_bytes(bge)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled.parents[2]), raising=False)
    paths = AppPaths(tmp_path / "library")
    paths.local_model.parent.mkdir(parents=True)
    paths.local_model.write_bytes(bge)
    original = paths.local_model.stat()
    assert paths.model == paths.local_model
    paths.local_model.write_bytes(b"x" * len(bge))
    os.utime(paths.local_model, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert paths.model == bundled / "bge-small-zh-v1.5.onnx"
    assert "内置" in paths.model_notice
    assert paths.local_model.read_bytes() == b"x" * len(bge)


def test_model_change_during_hash_never_selects_the_changed_file(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("seekfolio.config._change_time", lambda _: 1)
    bge, image, labels = b"valid BGE", b"valid image", b"valid labels"
    _test_digests(monkeypatch, bge, image, labels)
    bundled = tmp_path / "app" / "_internal" / "seekfolio" / "resources" / "models"
    bundled.mkdir(parents=True)
    (bundled / "bge-small-zh-v1.5.onnx").write_bytes(bge)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled.parents[2]), raising=False)
    paths = AppPaths(tmp_path / "library")
    paths.local_model.parent.mkdir(parents=True)
    paths.local_model.write_bytes(bge)
    original = hashlib.file_digest
    changed = False

    def change_after_read(stream, *args):
        nonlocal changed
        result = original(stream, *args)
        if Path(stream.name) == paths.local_model and not changed:
            changed = True
            timestamp = paths.local_model.stat()
            paths.local_model.write_bytes(b"x" * len(bge))
            os.utime(paths.local_model, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
        return result

    monkeypatch.setattr(hashlib, "file_digest", change_after_read)
    assert paths.model == bundled / "bge-small-zh-v1.5.onnx"
    assert changed
    assert paths.local_model.read_bytes() == b"x" * len(bge)


def test_install_command_writes_to_custom_library_not_packaged_models(tmp_path: Path, monkeypatch):
    from seekfolio import __main__ as entry

    bundled = tmp_path / "app" / "_internal" / "seekfolio" / "resources" / "models"
    bundled.mkdir(parents=True)
    model = bundled / "bge-small-zh-v1.5.onnx"
    model.write_bytes(b"packaged model")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundled.parents[2]), raising=False)
    installed = []
    monkeypatch.setattr(entry, "install_model", installed.append)
    library_root = tmp_path / "custom library"
    assert entry.main(["--install-model", "--data-dir", str(library_root)]) == 0
    assert installed == [library_root.resolve() / "models" / "bge-small-zh-v1.5.onnx"]
    extra = []
    monkeypatch.setattr("seekfolio.neural.install", lambda path, code: extra.append((path, code)))
    assert entry.main(["--install-extra", "clip", "--data-dir", str(library_root)]) == 0
    assert extra == [(library_root.resolve() / "models", "clip")]
    assert model.read_bytes() == b"packaged model"


def test_frozen_application_directory_is_excluded(tmp_path: Path, monkeypatch):
    app_dir = tmp_path / "installed application"
    app_dir.mkdir()
    executable = app_dir / "SeekFolio.exe"
    executable.touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))
    paths = AppPaths(tmp_path / "library")
    paths.prepare()
    store = LocalStore(paths.database)
    store.initialize()
    library = Library(paths, store)
    assert library.excluded(app_dir / "README.txt")
