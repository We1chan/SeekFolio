"""Managed copies, read-only source scans and repeatable indexing."""

import hashlib
import json
import os
import re
import stat
import sys
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from uuid import uuid4

from seekfolio.config import (
    AppPaths,
    checkout_data_dir,
    installed_data_dir,
    legacy_installed_data_dir,
)
from seekfolio.documents import (
    ARCHIVE_EXTENSIONS,
    EXTENSIONS,
    IMAGE_EXTENSIONS,
    MAX_FILE_BYTES,
    OCR_COMPATIBLE_PARSER_VERSION,
    OCR_EXTENSIONS,
    OCR_PARSER_VERSION,
    SHEET_EXTENSIONS,
    SLIDE_EXTENSIONS,
    TEXT_EXTENSIONS,
    DocumentError,
    DocumentParser,
    file_extension,
)
from seekfolio.exclusions import PREFERENCE, PRESETS, exclusion_category
from seekfolio.file_metadata import file_metadata
from seekfolio.image_labels import IMAGE_LABEL_VERSION, image_model_installed
from seekfolio.storage import (
    OFFICE_PARSER_VERSION,
    RECHUNKED_EXTENSIONS,
    FileRecord,
    LocalStore,
    Passage,
    Source,
)
from seekfolio.text_index import keyword_terms, split_section

if TYPE_CHECKING:
    from seekfolio.organize import Organizer

DISCOVERY_BATCH = 256
_SKIPPED_DIRECTORIES = {
    "node_modules",
    "program files",
    "program files (x86)",
    "__pycache__",
    "$recycle.bin",
    "system volume information",
    "windowsapps",
}
_NOISE_DIRECTORIES = {
    "_build",
    "appcaches",
    "build",
    "cache",
    "caches",
    "site-packages",
    "temp",
    "tmp",
}
_NOISE_FILE = re.compile(r"^(?:cmakelists\.txt|(?:copying|license|licence)(?:\.[a-z0-9]+)?)$")
_EXCLUSIONS = "excluded_directories"
_SENSITIVE = re.compile(
    r"(?:^|[ ._-])(?:secrets?|credentials?|passwords?|passwd|private[ _-]?keys?|"
    r"(?:api[ _-]?keys?|access[ _-]?tokens?)|id_rsa|id_ed25519|kubeconfig)(?:$|[ ._-])",
    re.IGNORECASE,
)
_FORMAT_TAGS = {
    **dict.fromkeys(IMAGE_EXTENSIONS, "图片"),
    **dict.fromkeys(SLIDE_EXTENSIONS, "演示文稿"),
    ".ppt": "演示文稿",
    **dict.fromkeys(SHEET_EXTENSIONS, "表格"),
    **dict.fromkeys(ARCHIVE_EXTENSIONS, "压缩包"),
    ".exe": "程序",
}
_FILENAME_TAGS = ("课件", "作业", "实验", "笔记", "报告")
_HASH_READ_BYTES = 1024 * 1024


def _continue() -> bool:
    return False


class FileAccessError(ValueError):
    """The file or directory does not meet the library's access rules."""


@dataclass(frozen=True, slots=True)
class ImportReport:
    count: int
    skipped: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    sha256: str
    files: tuple[FileRecord, ...]


@dataclass(frozen=True, slots=True)
class DuplicateReport:
    groups: tuple[DuplicateGroup, ...]
    skipped: int


def suggested_tags(file: FileRecord) -> tuple[str, ...]:
    return (
        _FORMAT_TAGS.get(file.extension, "文档"),
        *(tag for tag in _FILENAME_TAGS if tag in file.name),
    )


def _key(path: Path) -> str:
    return os.path.normcase(str(path))


def _excluded_name(name: str) -> bool:
    return (
        name.startswith(".")
        or name.lower() in _SKIPPED_DIRECTORIES
        or Path(name).stem.lower() in {"config", "settings", "configuration"}
        or bool(_SENSITIVE.search(name))
    )


def _noise_path(parts: tuple[str, ...], directory: bool) -> bool:
    folders = parts if directory else parts[:-1]
    return any(
        part in _NOISE_DIRECTORIES
        or part.startswith("cmake-build-")
        or part.endswith((".dist-info", ".egg-info"))
        for part in folders
    ) or bool(parts and not directory and _NOISE_FILE.fullmatch(parts[-1]))


def _is_link(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_hidden(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM))


def _inspect(path: Path) -> os.stat_result:
    for parent in reversed(path.parents):
        if _is_link(parent.lstat()):
            raise FileAccessError("路径包含符号链接或重解析点。")
    info = path.lstat()
    if _is_link(info):
        raise FileAccessError("跳过符号链接或重解析点。")
    return info


def _require_directory(path: Path) -> None:
    if not stat.S_ISDIR(_inspect(path).st_mode):
        raise FileAccessError("路径不是目录。")


def _require_file(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise FileAccessError("仅接入普通文件。")


def _signature(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _fingerprint(info: os.stat_result) -> tuple[int, int, int, str]:
    return (*_signature(info), f"{info.st_dev}:{info.st_ino}")


def _stored_fingerprint(file: FileRecord) -> tuple[int | None, int | None, int | None, str | None]:
    return file.size, file.modified_ns, file.changed_ns, file.identity


@contextmanager
def _open_current(path: Path, info: os.stat_result) -> Iterator[BinaryIO]:
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        # On Windows, fstat and lstat can report different ctime values after a rename.
        if not os.path.samestat(info, opened) or _signature(info)[:2] != _signature(opened)[:2]:
            raise FileAccessError("文件在读取前发生变化，请刷新索引。")
        yield stream
        after_read = os.fstat(stream.fileno())
        if _signature(after_read) != _signature(opened) or (
            _fingerprint(_inspect(path)) != _fingerprint(info)
        ):
            raise FileAccessError("文件在读取时发生变化，请刷新索引。")


def _read(path: Path, info: os.stat_result) -> bytes:
    with _open_current(path, info) as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise FileAccessError("文件超过 32 MiB。")
    return data


def _hash_file(path: Path, info: os.stat_result, cancelled: Callable[[], bool]) -> str | None:
    digest = hashlib.sha256()
    remaining = info.st_size
    with _open_current(path, info) as stream:
        while remaining:
            if cancelled():
                return None
            block = stream.read(min(remaining, _HASH_READ_BYTES))
            if not block:
                raise FileAccessError("文件在读取时发生变化，请刷新索引。")
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


def _reason(error: OSError | ValueError) -> str:
    if isinstance(error, (DocumentError, FileAccessError)):
        return str(error)
    if isinstance(error, FileNotFoundError):
        return "找不到文件或目录。"
    if isinstance(error, PermissionError):
        return "没有权限读取或写入此路径。"
    return "无法读取或写入文件，请检查磁盘和文件状态。"


class Library:
    def __init__(self, paths: AppPaths, store: LocalStore) -> None:
        self.paths = paths
        self.store = store
        self.excluded_roots = (
            paths.root,
            AppPaths.resolve().root,
            installed_data_dir().resolve(),
            legacy_installed_data_dir().resolve(),
        )
        self.project_data = checkout_data_dir()
        if getattr(sys, "frozen", False):
            self.excluded_roots += (Path(sys.executable).parent.resolve(),)
        if os.name == "nt":
            self.excluded_roots += (Path(os.environ.get("SystemRoot", r"C:\Windows")),)
        self.excluded_directories = tuple(
            map(Path, json.loads(store.get_preference(_EXCLUSIONS) or "[]"))
        )

        saved = store.get_preference(PREFERENCE)
        self.exclusion_presets = frozenset(PRESETS if saved is None else json.loads(saved))

    def _document_parser(self) -> DocumentParser:
        image_model, _, model_valid = self.paths.image_model_selection()
        return DocumentParser(
            self.paths.temporary,
            image_model=(
                image_model
                if model_valid is not False and image_model_installed(image_model)
                else None
            ),
        )

    @cached_property
    def organizer(self) -> "Organizer":
        from seekfolio.organize import Organizer

        return Organizer(self)

    def excluded(
        self,
        path: Path,
        source_root: Path | None = None,
        *,
        directory: bool = False,
    ) -> bool:
        parts = path.parts[1:]
        if self.project_data is not None and path.is_relative_to(self.project_data):
            return True
        if any(path.is_relative_to(root) for root in self.excluded_roots) or any(
            _excluded_name(part) for part in parts
        ):
            return True
        if source_root is None:
            return False
        relative = tuple(part.casefold() for part in path.relative_to(source_root).parts)
        return (
            _noise_path(relative, directory)
            or (
                bool(self.exclusion_presets)
                and exclusion_category(relative, directory) in self.exclusion_presets
            )
            or any(path.is_relative_to(excluded) for excluded in self.excluded_directories)
        )

    def set_excluded_directories(
        self, directories: Iterable[Path], *, presets: Iterable[str] | None = None
    ) -> None:
        directories = tuple(sorted(set(directories)))
        sources = self.store.sources()
        for directory in directories:
            if directory in self.excluded_directories:
                continue
            if not directory.is_absolute() or not any(
                directory.is_relative_to(Path(source.path)) for source in sources
            ):
                raise FileAccessError("请选择已关联来源下的目录。")
            try:
                _require_directory(directory)
            except OSError as error:
                raise FileAccessError(_reason(error)) from error
        if presets is not None:
            selected = frozenset(presets)
            if not selected.issubset(PRESETS):
                raise FileAccessError("排除规则无效。")
            self.store.set_preference(PREFERENCE, json.dumps(sorted(selected)))
            self.exclusion_presets = selected
        self.store.set_preference(_EXCLUSIONS, json.dumps(list(map(str, directories))))
        self.excluded_directories = directories

    def prune_excluded(self, source: Source) -> None:
        root = Path(source.path)
        excluded = [
            file.id
            for file in self.store.source_files(source.id).values()
            if self.excluded(self.path_for(file), root)
        ]
        self.store.remove_linked_files(excluded)

    def _external(self, path: Path, root: Path | None = None) -> tuple[Path, os.stat_result]:
        info = _inspect(path)
        actual = path.resolve(strict=True)
        if root is not None and not actual.is_relative_to(root):
            raise FileAccessError("文件路径超出已关联目录。")
        if (_is_hidden(info) and actual.parent != actual) or self.excluded(
            actual, root, directory=stat.S_ISDIR(info.st_mode)
        ):
            raise FileAccessError("该路径属于排除目录、系统或应用数据，或包含隐藏文件和敏感配置。")
        return actual, info

    def path_for(self, file: FileRecord) -> Path:
        root = Path(file.source_path) if file.source_path is not None else self.paths.workspace
        relative = Path(file.relative_path)
        if relative.anchor or ".." in relative.parts or not relative.parts:
            raise FileAccessError("文件路径超出资料库。")
        return root / relative

    def _file_info(self, file: FileRecord, path: Path) -> os.stat_result:
        if file.source_path is None:
            info = _inspect(path)
            if not path.resolve(strict=True).is_relative_to(self.paths.workspace):
                raise FileAccessError("文件路径超出受管工作区。")
        else:
            _, info = self._external(path, Path(file.source_path))
        _require_file(info)
        return info

    def set_file_tags(self, file_id: int, tags: Iterable[str]) -> None:
        normalized = {}
        for value in tags:
            tag = unicodedata.normalize("NFC", value.strip())
            if not tag:
                continue
            if len(tag.splitlines()) > 1 or "\x00" in tag or "," in tag or "，" in tag:
                raise FileAccessError("标签须为单行文字，多个标签用逗号分隔。")
            normalized.setdefault(tag.casefold(), tag)
        if not self.store.save_tags(file_id, tuple(normalized.values())):
            raise FileAccessError("文件已从资料库移除，无法保存标签。")

    def find_duplicates(self, cancelled: Callable[[], bool] = _continue) -> DuplicateReport | None:
        by_size: dict[int, list[tuple[FileRecord, Path, os.stat_result]]] = defaultdict(list)
        seen_paths = set()
        skipped = 0
        for file in self.store.files():
            if cancelled():
                return None
            if file.import_from is not None or file.status == "missing":
                continue
            try:
                path = self.path_for(file)
                key = _key(path)
                if key in seen_paths:
                    continue
                info = self._file_info(file, path)
            except (OSError, FileAccessError):
                skipped += 1
                continue
            seen_paths.add(key)
            by_size[info.st_size].append((file, path, info))

        matches: dict[str, list[FileRecord]] = defaultdict(list)
        for candidates in by_size.values():
            if len(candidates) < 2:
                continue
            for file, path, info in candidates:
                if cancelled():
                    return None
                try:
                    fingerprint = _fingerprint(info)
                    if _fingerprint(self._file_info(file, path)) != fingerprint:
                        skipped += 1
                        continue
                    digest = file.sha256 if fingerprint == _stored_fingerprint(file) else None
                    if digest is None:
                        digest = _hash_file(path, info, cancelled)
                except (OSError, FileAccessError):
                    skipped += 1
                    continue
                if digest is None:
                    return None
                matches[digest].append(file)

        return DuplicateReport(
            tuple(
                DuplicateGroup(digest, tuple(files))
                for digest, files in matches.items()
                if len(files) > 1
            ),
            skipped,
        )

    def import_files(
        self, paths: Iterable[Path], cancelled: Callable[[], bool] = _continue
    ) -> ImportReport:
        count = 0
        skipped = []
        _require_directory(self.paths.workspace)
        with closing(self._document_parser()) as parser:
            for path in paths:
                if cancelled():
                    break
                try:
                    source, info = self._external(Path(os.path.abspath(path)))
                    _require_file(info)
                    if file_extension(source) not in EXTENSIONS:
                        raise FileAccessError("不支持此文件格式。")
                    if info.st_size > MAX_FILE_BYTES:
                        raise FileAccessError("导入副本限 32 MiB。可关联其目录后按文件名检索。")
                except (OSError, FileAccessError) as error:
                    skipped.append(f"{path.name} · {_reason(error)}")
                    continue

                relative = Path(uuid4().hex) / source.name
                file_id = self.store.register_file(
                    None, relative, _key(relative), import_from=source
                )
                if file := self.store.file(file_id):
                    self._index(file, parser, force=True, missing_allowed=True)
                count += 1
        return ImportReport(count, tuple(skipped))

    def _complete_copy(self, file: FileRecord, destination: Path) -> None:
        # The intent is committed first, so a completed copy can be resumed after a crash.
        if file.import_from is None:
            return
        _require_directory(self.paths.workspace)
        destination.parent.mkdir(exist_ok=True)
        _require_directory(destination.parent)
        try:
            self._file_info(file, destination)
        except FileNotFoundError:
            source, info = self._external(Path(file.import_from))
            _require_file(info)
            data = _read(source, info)
            staging = destination.with_name(".importing")
            staging.unlink(missing_ok=True)
            try:
                with staging.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                _require_directory(destination.parent)
                if os.path.lexists(destination):
                    raise FileAccessError("目标文件已存在，请刷新索引。")
                staging.rename(destination)
            finally:
                staging.unlink(missing_ok=True)
        self.store.complete_import(file.id)

    def register_directory(self, path: Path) -> int:
        root, info = self._external(Path(os.path.abspath(path)))
        if not stat.S_ISDIR(info.st_mode):
            raise FileAccessError("请选择要关联的资料目录。")
        if self.excluded(root, directory=True, source_root=root):
            raise FileAccessError("此目录已被设为不索引。")
        for existing in self.store.sources():
            existing_root = Path(existing.path)
            if root.is_relative_to(existing_root):
                return existing.id
        return self.store.register_source(root, _key(root))

    def link_directory(self, path: Path, cancelled: Callable[[], bool] = _continue) -> int:
        source_id = self.register_directory(path)
        source = next(source for source in self.store.sources() if source.id == source_id)
        self.scan(source, cancelled)
        return source_id

    def refresh(self, cancelled: Callable[[], bool] = _continue, *, verify: bool = True) -> None:
        sources = self.store.sources()
        for source in sources:
            if cancelled():
                return
            self.scan(source, cancelled, verify=verify, sources=sources)
        self.refresh_managed(cancelled, verify=verify)

    def refresh_managed(self, cancelled: Callable[[], bool], *, verify: bool = False) -> None:
        _require_directory(self.paths.workspace)
        unresolved = self.organizer.recover()
        with closing(self._document_parser()) as parser:
            for file in self.store.source_files(None).values():
                if cancelled():
                    return
                if file.id not in unresolved:
                    self._index(file, parser, missing_allowed=True, verify=verify)

    def _discover(
        self,
        root: Path,
        cancelled: Callable[[], bool],
        register: Callable[[dict[str, Path]], None],
        skip: set[Path],
    ) -> tuple[dict[str, Path], str]:
        pending = [root]
        found = {}
        batch = {}
        warning = ""
        while pending:
            directory = pending.pop()
            try:
                _require_directory(directory)
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if cancelled():
                            return found, "扫描已中止。"
                        path = Path(entry.path)
                        if path in skip:
                            continue
                        extension = file_extension(path)
                        directory_entry = entry.is_dir(follow_symlinks=False)
                        if (not directory_entry and extension not in EXTENSIONS) or self.excluded(
                            path, directory=directory_entry, source_root=root
                        ):
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            warning = "部分文件或子目录无法访问。"
                            continue
                        if _is_link(info) or _is_hidden(info):
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(path)
                        elif stat.S_ISREG(info.st_mode) and extension in EXTENSIONS:
                            relative = path.relative_to(root)
                            key = _key(relative)
                            found[key] = batch[key] = relative
                            if len(batch) == DISCOVERY_BATCH:
                                register(batch)
                                batch.clear()
            except (OSError, FileAccessError):
                warning = "部分文件或子目录无法访问。"
        if batch:
            register(batch)
        return found, warning

    def scan(
        self,
        source: Source,
        cancelled: Callable[[], bool],
        *,
        verify: bool = False,
        sources: list[Source] | None = None,
        catalog_only: bool = False,
    ) -> None:
        self.store.update_source(source.id, "scanning")
        root = Path(source.path)
        if self.excluded(root, directory=True, source_root=root):
            self.prune_excluded(source)
            self.store.update_source(source.id, "excluded", "此来源已被索引规则排除。")
            return
        try:
            actual, info = self._external(root)
            if actual != root or not stat.S_ISDIR(info.st_mode):
                raise FileAccessError("关联目录已变更，请重新关联。")
        except (OSError, FileAccessError) as error:
            self.store.update_source(source.id, "failed", _reason(error))
            return

        linked = sources if sources is not None else self.store.sources()
        skip = {
            Path(item.path)
            for item in linked
            if item.id != source.id and Path(item.path).is_relative_to(root)
        }
        found, warning = self._discover(
            root, cancelled, lambda batch: self.store.register_batch(source.id, batch), skip
        )
        if cancelled():
            self.store.update_source(source.id, "pending", "扫描已中止，可在下次启动继续。")
            return
        existing = self.store.source_files(source.id)
        excluded = {
            key
            for key, file in existing.items()
            if key not in found and self.excluded(self.path_for(file), source_root=root)
        }
        self.store.remove_linked_files([existing[key].id for key in excluded])
        if not catalog_only:
            self.store.update_source(
                source.id, "indexing", f"发现 {len(found)} 个文件，正在补建内容索引。"
            )
            with closing(self._document_parser()) as parser:
                for key in found:
                    if cancelled():
                        self.store.update_source(
                            source.id, "pending", "索引已中止，可在下次启动继续。"
                        )
                        return
                    file = existing.get(key)
                    if file is not None and not self._index(
                        file, parser, missing_allowed=not warning, verify=verify
                    ):
                        warning = "部分文件在扫描时无法访问。"
        if warning:
            self.store.update_source(source.id, "failed", warning + " 已保留未确认缺失的记录。")
            return
        if cancelled():
            return
        for key, file in existing.items():
            if key not in found and key not in excluded and file.status != "missing":
                self.store.unavailable(file.id, "missing", "完整扫描时未找到该文件。")
        self.store.update_source(
            source.id, "indexing" if catalog_only else "ready", f"已登记 {len(found)} 个文件。"
        )

    def update_paths(
        self, source: Source, changed: set[Path], cancelled: Callable[[], bool]
    ) -> None:
        root = Path(source.path)
        try:
            _require_directory(root)
        except (OSError, FileAccessError):
            self.store.update_source(source.id, "failed", "关联目录暂不可访问。")
            return
        with closing(self._document_parser()) as parser:
            for path in changed:
                if cancelled():
                    return
                if (
                    not path.is_relative_to(root)
                    or self.excluded(path, source_root=root)
                    or file_extension(path) not in EXTENSIONS
                ):
                    continue
                relative = path.relative_to(root)
                key = _key(relative)
                existing = self.store.file_at(source.id, key)
                try:
                    info = _inspect(path)
                except FileNotFoundError:
                    if existing and existing.status != "missing":
                        self.store.unavailable(existing.id, "missing", "文件已移除。")
                    continue
                except (OSError, FileAccessError):
                    continue
                if _is_hidden(info) or not stat.S_ISREG(info.st_mode):
                    continue
                if existing is None:
                    self.store.register_batch(source.id, {key: relative})
                    existing = self.store.file_at(source.id, key)
                if existing is not None:
                    self._index(existing, parser, missing_allowed=True, verify=True)

    def index_registered(
        self, source: Source, parser: DocumentParser | None = None, *, images: bool | None = None
    ) -> Generator[None, None, bool]:
        warning = False
        after = 0
        parser_context = closing(self._document_parser()) if parser is None else nullcontext(parser)
        with parser_context as parser:
            while batch := self.store.source_batch(source.id, after, images=images):
                for file in batch:
                    warning = not self._index(file, parser, missing_allowed=False) or warning
                    yield
                after = batch[-1].id
        if images is not None:
            return warning
        if source.status == "indexing":
            reason = (
                source.reason + " 部分文件在索引时移除，等待复查。" if warning else source.reason
            )
            self.store.update_source(source.id, "failed" if warning else "ready", reason)

        return warning

    def retry(self, file_id: int) -> None:
        file = self.store.file(file_id)
        if file is not None:
            if file.source_id is None and file_id in self.organizer.recover():
                raise FileAccessError("此文件在中断的整理计划中，请先核对其路径。")
            file = self.store.file(file_id) or file
            with closing(self._document_parser()) as parser:
                if file.extension == ".pdf" and file.ocr_pending_pages and file.sha256 is not None:
                    try:
                        path = self.path_for(file)
                        info = self._file_info(file, path)
                        if self._continue_pdf_ocr(file, parser, path, info):
                            return
                    except (OSError, FileAccessError):
                        pass
                self._index(file, parser, force=True, missing_allowed=file.source_id is None)

    @staticmethod
    def _format_pending_pages(pages: tuple[int, ...]) -> str:
        return ",".join(str(page) for page in pages)

    @staticmethod
    def _parse_pending_pages(value: str) -> tuple[int, ...]:
        if not value:
            return ()
        return tuple(int(item) for item in value.split(",") if item.isdigit())

    def _continue_pdf_ocr(
        self,
        file: FileRecord,
        parser: DocumentParser,
        path: Path,
        info: os.stat_result,
        data: bytes | None = None,
    ) -> bool:
        pending = self._parse_pending_pages(file.ocr_pending_pages)
        if (
            file.extension != ".pdf"
            or not pending
            or file.sha256 is None
            or file.status not in {"ready", "ocr"}
        ):
            return False
        try:
            if data is None:
                data = _read(path, info)
            if hashlib.sha256(data).hexdigest() != file.sha256:
                return False
            parsed = parser.ocr_pdf_pages(data, pending)
            sections = [(section, split_section(section)) for section in parsed.sections]
            sections = [(section, chunks) for section, chunks in sections if chunks]
            if _fingerprint(self._file_info(file, path)) != _fingerprint(info):
                return False
        except (DocumentError, FileAccessError, OSError):
            return False
        name_terms = " ".join(keyword_terms(file.name))
        next_pending = self._format_pending_pages(parsed.pending_ocr_pages)
        status = "ready" if (sections or file.status == "ready") else "ocr"
        reason = parsed.notice
        if status == "ocr" and not reason:
            reason = "PDF 未提取或识别到可索引文字。"
        self.store.append_ocr_sections(
            file.id, file.version, file.sha256, status, reason, name_terms, sections, next_pending
        )
        return True

    def _backfill_image_labels(
        self,
        file: FileRecord,
        parser: DocumentParser,
        path: Path,
        info: os.stat_result,
        data: bytes | None = None,
    ) -> None:
        if (
            file.extension not in IMAGE_EXTENSIONS
            or file.image_label_version == IMAGE_LABEL_VERSION
            or parser.image_model is None
            or file.sha256 is None
            or file.status not in {"ready", "cataloged"}
        ):
            return
        try:
            if data is None:
                data = _read(path, info)
                if hashlib.sha256(data).hexdigest() != file.sha256:
                    return
            labels = parser.label_image(data).image_labels
            if labels is None or _fingerprint(self._file_info(file, path)) != _fingerprint(info):
                return
        except (DocumentError, FileAccessError, OSError):
            return
        self.store.save_image_labels(
            file.id, file.version, file.sha256, IMAGE_LABEL_VERSION, labels
        )

    def _index(
        self,
        file: FileRecord,
        parser: DocumentParser,
        *,
        force: bool = False,
        missing_allowed: bool = False,
        verify: bool = False,
    ) -> bool:
        try:
            path = self.path_for(file)
            self._complete_copy(file, path)
            info = self._file_info(file, path)
        except (OSError, FileAccessError) as error:
            missing = (
                missing_allowed
                and file.import_from is None
                and isinstance(error, FileNotFoundError)
            )
            if (
                not missing_allowed
                and file.source_id is not None
                and isinstance(error, FileNotFoundError)
            ):
                return False
            self.store.unavailable(file.id, "missing" if missing else "failed", _reason(error))
            return True

        signature = _fingerprint(info)
        metadata = file.extension not in TEXT_EXTENSIONS or info.st_size > MAX_FILE_BYTES
        parser_version = 0
        if not metadata:
            if file.extension in OCR_EXTENSIONS:
                parser_version = OCR_PARSER_VERSION
            elif file.extension in RECHUNKED_EXTENSIONS:
                parser_version = OFFICE_PARSER_VERSION
        # Retry failures from the old OCR parser and keep its successful passages and labels.
        current_parser = file.parser_version == parser_version or (
            parser_version == OCR_PARSER_VERSION
            and file.parser_version == OCR_COMPATIBLE_PARSER_VERSION
            and file.status in {"ready", "cataloged", "ocr"}
        )
        if (
            not force
            and current_parser
            and (not verify or metadata)
            and file.status not in {"pending", "missing", "failed"}
            and signature == _stored_fingerprint(file)
        ):
            self._backfill_image_labels(file, parser, path, info)
            self._continue_pdf_ocr(file, parser, path, info)
            return True
        sha = None
        if not metadata:
            try:
                data = _read(path, info)
            except (OSError, FileAccessError) as error:
                self.store.unavailable(file.id, "failed", _reason(error))
                return True
            sha = hashlib.sha256(data).hexdigest()
        if (
            current_parser
            and sha is not None
            and sha == file.sha256
            and file.status != "pending"
            and not force
        ):
            if signature != _stored_fingerprint(file):
                self.store.update_file_stat(file.id, signature)
            self._backfill_image_labels(file, parser, path, info, data)
            self._continue_pdf_ocr(file, parser, path, info, data)
            return True

        # A new file has no passages to invalidate. Its first fingerprint and text can commit together.
        first_index = file.version == 0 and file.status == "pending" and file.sha256 is None
        version = (
            None
            if first_index
            else self.store.begin_index(file.id, sha, signature, parser_version=parser_version)
        )
        name_terms = " ".join(keyword_terms(file.name))
        status, reason = "ready", ""
        image_labels = None
        pending_ocr = ""
        try:
            if metadata:
                raw = file_metadata(path, file.extension)
                status = "cataloged"
                if file.extension in TEXT_EXTENSIONS:
                    reason = "超过 32 MiB，已登记文件名和路径。"
                elif not raw or not any(section.text.strip() for section in raw):
                    reason = "已登记文件名和路径。"
            else:
                parsed = parser.parse(data, file.extension)
                raw, reason = parsed.sections, parsed.notice
                image_labels = parsed.image_labels
                pending_ocr = self._format_pending_pages(parsed.pending_ocr_pages)
            sections = [(section, split_section(section)) for section in raw]
            sections = [(section, chunks) for section, chunks in sections if chunks]
            current = self._file_info(file, path)
            if signature != _fingerprint(current):
                raise FileAccessError("文件在索引时发生变化，请刷新索引。")
        except DocumentError as error:
            status, reason = ("cataloged" if metadata else "failed"), str(error)
            sections = []
            image_labels = None
            pending_ocr = ""
        except (OSError, FileAccessError) as error:
            self.store.unavailable(file.id, "failed", _reason(error))
            return True

        if not sections and not metadata and status == "ready":
            if file.extension == ".pdf":
                status, reason = "ocr", reason or "PDF 未提取或识别到可索引文字。"
            elif file.extension in IMAGE_EXTENSIONS:
                status, reason = "cataloged", reason or "未识别到图片文字。"
            else:
                status, reason = "empty", "未提取到可索引的文本。"
        if version is None:
            self.store.finish_first_index(
                file.id,
                sha,
                signature,
                parser_version,
                status,
                reason,
                name_terms,
                sections,
                ocr_pending_pages=pending_ocr,
            )
        else:
            self.store.finish_index(
                file.id,
                version,
                status,
                reason,
                name_terms,
                sections,
                ocr_pending_pages=pending_ocr,
            )
        if image_labels is not None and sha is not None:
            self.store.save_image_labels(
                file.id, 1 if version is None else version, sha, IMAGE_LABEL_VERSION, image_labels
            )
        return True

    def metadata_current(self, file: FileRecord) -> bool:
        try:
            fingerprint = _fingerprint(self._file_info(file, self.path_for(file)))
            if file.identity is None:
                return file.status == "ready" and fingerprint[:3] == _stored_fingerprint(file)[:3]
            return fingerprint == _stored_fingerprint(file)
        except (OSError, FileAccessError):
            return False

    def catalog_current(self, file: FileRecord) -> bool:
        if file.import_from is not None:
            return False
        try:
            self._file_info(file, self.path_for(file))
            return True
        except (OSError, FileAccessError):
            return False

    def content_current(self, file: FileRecord) -> bool:
        try:
            path = self.path_for(file)
            data = _read(path, self._file_info(file, path))
            return hashlib.sha256(data).hexdigest() == file.sha256
        except (OSError, FileAccessError):
            return False

    def verified_snapshot(self, file: FileRecord) -> bytes:
        path = self.path_for(file)
        data = _read(path, self._file_info(file, path))
        if file.sha256 is not None:
            if hashlib.sha256(data).hexdigest() != file.sha256:
                raise FileAccessError("原文已变化。请刷新索引并重新检索。")
        elif not self.metadata_current(file):
            raise FileAccessError("原文已变化。请刷新索引并重新检索。")
        return data

    def pdf_snapshot(self, file: FileRecord) -> bytes:
        path = self.path_for(file)
        data = _read(path, self._file_info(file, path))
        if hashlib.sha256(data).hexdigest() != file.sha256:
            raise FileAccessError("原文已变化。请刷新索引并重新检索。")
        return data

    def image_snapshot(self, file: FileRecord) -> bytes:
        if file.extension not in IMAGE_EXTENSIONS:
            raise FileAccessError("此文件不是支持预览的图片格式。")
        return self.verified_snapshot(file)

    def preview(self, chunk_id: int, version: int) -> Passage:
        passage = self.store.passage(chunk_id, version)
        error = "原文已变化或无法读取。请刷新索引并重新检索。"
        if passage is None or not self._preview_current(passage.file):
            raise FileAccessError(error)
        return self._confirmed_passage(passage, error)

    def preview_snapshot(self, chunk_id: int, version: int) -> tuple[Passage, bytes | None]:
        passage = self.store.passage(chunk_id, version)
        error = "原文已变化或无法读取。请刷新索引并重新检索。"
        if passage is None:
            raise FileAccessError(error)
        snapshot = self._snapshot_for_preview(passage.file)
        return self._confirmed_passage(passage, error), snapshot

    def preview_file(self, file_id: int) -> Passage:
        passage = self.store.first_passage(file_id)
        error = "没有可预览的原文。请检查文件状态并刷新索引。"
        if passage is None or not self._preview_current(passage.file):
            raise FileAccessError(error)
        return self._confirmed_passage(passage, error)

    def preview_source(self, chunk_id: int, version: int) -> tuple[Passage, bytes | None]:
        return self._preview_source(
            self.store.passage(chunk_id, version), "原文已变化或无法读取。请刷新索引并重新检索。"
        )

    def preview_file_source(self, file_id: int) -> tuple[Passage, bytes | None]:
        return self._preview_source(
            self.store.first_passage(file_id), "没有可预览的原文。请检查文件状态并刷新索引。"
        )

    def _preview_source(self, passage: Passage | None, error: str) -> tuple[Passage, bytes | None]:
        if passage is None:
            raise FileAccessError(error)
        file = passage.file
        if file.extension != ".pdf":
            if not self._preview_current(file):
                raise FileAccessError(error)
            return self._confirmed_passage(passage, error), None
        if file.status == "cataloged" and not self.metadata_current(file):
            raise FileAccessError(error)
        try:
            snapshot = self.pdf_snapshot(file)
        except (OSError, FileAccessError) as cause:
            raise FileAccessError(error) from cause
        return self._confirmed_passage(passage, error), snapshot

    def _confirmed_passage(self, passage: Passage, error: str) -> Passage:
        current = self.store.passage(passage.chunk_id, passage.file.version)
        if current is None or (
            current.chunk_id,
            current.file.id,
            current.file.version,
            current.file.sha256,
            current.location,
            current.section_text,
            current.start,
            current.end,
        ) != (
            passage.chunk_id,
            passage.file.id,
            passage.file.version,
            passage.file.sha256,
            passage.location,
            passage.section_text,
            passage.start,
            passage.end,
        ):
            raise FileAccessError(error)
        return current

    def preview_file_snapshot(
        self, file_id: int
    ) -> tuple[Passage | None, FileRecord, bytes | None]:
        file = self.store.file(file_id)
        if file is None:
            raise FileAccessError("没有可预览的原文。请检查文件状态并刷新索引。")
        passage = self.store.first_passage(file_id)
        if file.extension in IMAGE_EXTENSIONS:
            if file.status == "cataloged" and file.sha256 is None:
                if not self.metadata_current(file):
                    raise FileAccessError("文件已变化或无法读取。请刷新索引。")
                return passage, file, None
            snapshot = self.verified_snapshot(file)
            if passage is not None:
                passage = self._confirmed_passage(
                    passage, "原文已变化或无法读取。请刷新索引并重新检索。"
                )
            return passage, file, snapshot
        if passage is None:
            raise FileAccessError("没有可预览的原文。请检查文件状态并刷新索引。")
        snapshot = self._snapshot_for_preview(passage.file)
        passage = self._confirmed_passage(passage, "原文已变化或无法读取。请刷新索引并重新检索。")
        return passage, passage.file, snapshot

    def _snapshot_for_preview(self, file: FileRecord) -> bytes | None:
        if file.extension == ".pdf" or file.extension in IMAGE_EXTENSIONS:
            if file.status == "cataloged" and file.sha256 is None:
                if not self.metadata_current(file):
                    raise FileAccessError("原文已变化或无法读取。请刷新索引并重新检索。")
                return None
            return self.verified_snapshot(file)
        if not self._preview_current(file):
            raise FileAccessError("原文已变化或无法读取。请刷新索引并重新检索。")
        return None

    def _preview_current(self, file: FileRecord) -> bool:
        return (
            self.metadata_current(file)
            if file.status == "cataloged"
            else self.content_current(file)
        )
