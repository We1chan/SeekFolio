"""Local tags, exact duplicate groups and journaled organization of managed copies."""

import hmac
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import groupby
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from seekfolio.documents import (
    ARCHIVE_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    IMAGE_EXTENSIONS,
    MAX_FILE_BYTES,
    PRESENTATION_EXTENSIONS,
    SHEET_EXTENSIONS,
    file_extension,
)
from seekfolio.library import (
    FileAccessError,
    Library,
    _continue,
    _excluded_name,
    _fingerprint,
    _hash_file,
    _key,
    _reason,
    _require_directory,
    _stored_fingerprint,
)
from seekfolio.managed_move import locked_rename
from seekfolio.storage import FileRecord, MoveItem, MovePlan, PlanSummary, move_digest

ARCHIVE_ROOT = "整理"
MAX_SNAPSHOT_DUPLICATE_GROUPS = 200
MAX_SNAPSHOT_DUPLICATE_CHECKS = 1_500
_GROUPS = (
    ("文档", DOCUMENT_EXTENSIONS),
    ("表格", SHEET_EXTENSIONS),
    ("演示文稿", PRESENTATION_EXTENSIONS),
    ("图片", IMAGE_EXTENSIONS),
    ("压缩包", ARCHIVE_EXTENSIONS),
    ("应用程序", (".exe",)),
)
_INVALID_NAME = re.compile(r'[<>:"|?*\x00-\x1f]')


def suggested_tag(file: FileRecord) -> str:
    return next((label for label, formats in _GROUPS if file.extension in formats), "其他")


def archived(file: FileRecord) -> bool:
    return Path(file.relative_path).parts[:2] == (ARCHIVE_ROOT, suggested_tag(file))


def _relative_path(value: str, *, allow_root: bool = False) -> Path:
    path = PureWindowsPath(value)
    if (
        path.anchor
        or (not path.parts and not allow_root)
        or any(
            part == ".."
            or part.endswith((" ", "."))
            or _INVALID_NAME.search(part)
            or PureWindowsPath(part).is_reserved()
            for part in path.parts
        )
    ):
        raise FileAccessError("请选择受管工作区内名称有效的相对路径。")
    return Path(*path.parts)


@dataclass(frozen=True, slots=True)
class OrganizationSnapshot:
    files: list[FileRecord]
    tags: dict[int, tuple[str, ...]]
    duplicates: list[tuple[FileRecord, ...]]
    history: list[PlanSummary]
    plan: MovePlan | None
    duplicates_truncated: bool = False


class Organizer:
    def __init__(self, library: Library) -> None:
        self.library = library
        self.store = library.store
        self.workspace = library.paths.workspace

    def snapshot(self, plan_id: str | None, cancelled: Callable[[], bool]) -> OrganizationSnapshot:
        files = self.store.source_files(None).values()
        managed = sorted(files, key=lambda file: (file.name.casefold(), file.id))
        duplicate_groups = []
        duplicates_truncated = False
        checked = 0
        for _, candidates in groupby(
            self.store.duplicate_candidates(), key=lambda file: file.sha256
        ):
            if cancelled():
                break
            if (
                len(duplicate_groups) >= MAX_SNAPSHOT_DUPLICATE_GROUPS
                or checked >= MAX_SNAPSHOT_DUPLICATE_CHECKS
            ):
                duplicates_truncated = True
                break
            copies = []
            for file in candidates:
                if cancelled():
                    break
                checked += 1
                if self.library.metadata_current(file):
                    copies.append(file)
                if checked >= MAX_SNAPSHOT_DUPLICATE_CHECKS:
                    duplicates_truncated = True
                    break
            if cancelled():
                break
            # Multiple overlapping catalog sources can describe the same physical path.
            locations = {_key(self.library.path_for(file)): file for file in copies}
            if len(locations) > 1:
                duplicate_groups.append(tuple(locations.values()))
        history = self.store.move_plans()
        plan = self.store.move_plan(plan_id or history[0].id) if history else None
        return OrganizationSnapshot(
            managed,
            self.store.tags(),
            duplicate_groups,
            history,
            plan,
            duplicates_truncated=duplicates_truncated,
        )

    def edit_tags(self, file_id: int, text: str) -> None:
        tags = {}
        for part in re.split("[,，\\n]", text):
            if tag := part.strip():
                if len(tag) > 32 or any(ord(char) < 32 for char in tag):
                    raise FileAccessError("每个标签最多 32 个字符，请用逗号分隔。")
                tags.setdefault(tag.casefold(), tag)
        if len(tags) > 12:
            raise FileAccessError("每个文件最多保存 12 个标签。")
        with self.store.organization_lock:
            file = self.store.file(file_id)
            if file is None or file.source_id is not None:
                raise FileAccessError("请选择受管副本。")
            self.store.save_tags(file_id, tuple(tags.values()))

    def preview(
        self,
        file_ids: Iterable[int],
        folder: str | None = None,
        *,
        recommendations: dict | None = None,
    ) -> MovePlan:
        target_dir = _relative_path(folder, allow_root=True) if folder is not None else None
        with self.store.organization_lock:
            if target_dir is not None:
                try:
                    _require_directory(self.workspace / target_dir)
                except FileNotFoundError:
                    pass
                except OSError as error:
                    raise FileAccessError(_reason(error)) from error
            paths = self.store.source_files(None)
            candidates = {file.id: file for file in paths.values()}
            reserved = set(paths)
            unresolved = {item.file_id for _, item in self.store.inflight_moves()}
            items = []
            for file_id in sorted(set(file_ids)):
                file = candidates.get(file_id)
                if (
                    file is None
                    or file_id in unresolved
                    or (
                        target_dir is None
                        and recommendations is None
                        and (archived(file) or not file.sha256)
                    )
                    or not file.identity
                    or file.import_from is not None
                    or file.status == "missing"
                    or not self.library.metadata_current(file)
                ):
                    if target_dir is not None:
                        raise FileAccessError("只能移动索引状态有效的受管文件。请刷新后重新选择。")
                    continue
                digest = file.sha256
                if target_dir is not None:
                    source = self.library.path_for(file)
                    try:
                        info = self.library._file_info(file, source)
                        if info.st_nlink != 1 or info.st_size > MAX_FILE_BYTES:
                            raise FileAccessError("文件存在硬链接或超出受管副本大小限制。")
                        if digest is None:
                            if _fingerprint(info) != _stored_fingerprint(file):
                                raise FileAccessError("文件状态已变更，请刷新索引后重新预览。")
                            digest = _hash_file(source, info, _continue)
                    except OSError as error:
                        raise FileAccessError(_reason(error)) from error
                if digest is None:
                    continue
                parent = (
                    Path(ARCHIVE_ROOT) / suggested_tag(file) if target_dir is None else target_dir
                )
                relative = parent / file.name
                if recommendations is not None:
                    if file_id not in recommendations:
                        continue
                    dest, version, sha = recommendations[file_id]
                    if version != file.version or sha != file.sha256:
                        raise FileAccessError("建议已过期，请重新预览。")
                    relative = _relative_path(str(dest))
                    if _key(relative) == _key(Path(file.relative_path)):
                        continue
                    if file_extension(relative) != file.extension or any(
                        _excluded_name(p) for p in relative.parts
                    ):
                        raise FileAccessError("建议名称或文件类型无效。")
                    parent = relative.parent
                    try:
                        _require_directory(self.workspace / parent)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise FileAccessError(_reason(exc)) from exc
                if _key(relative) in reserved or os.path.lexists(self.workspace / relative):
                    if target_dir is not None:
                        raise FileAccessError(
                            f"目标位置已有同名文件或目录。\n{self.workspace / relative}"
                        )
                    basename = relative.name
                    relative = parent / f"副本 {file.id}" / basename
                    number = 2
                    while _key(relative) in reserved or os.path.lexists(self.workspace / relative):
                        relative = parent / f"副本 {file.id}-{number}" / basename
                        number += 1
                reserved.add(_key(relative))
                items.append(
                    MoveItem(
                        len(items),
                        file.id,
                        file.relative_path,
                        str(relative),
                        file.version,
                        digest,
                        file.identity,
                    )
                )
            if not items:
                raise FileAccessError(
                    "选中的文件没有可整理项。可刷新索引或选择尚未归档的受管副本。"
                )
            ordered = tuple(items)
            plan = MovePlan(uuid4().hex, move_digest(ordered), ordered)
            self.store.save_move_plan(
                plan, datetime.now().astimezone().isoformat(timespec="seconds")
            )
            return plan

    def run(
        self, plan_id: str, digest: str, cancelled: Callable[[], bool], *, undo: bool = False
    ) -> MovePlan:
        with self.store.organization_lock:
            plan = self.store.move_plan(plan_id)
            if (
                plan is None
                or not hmac.compare_digest(plan.digest, digest)
                or not hmac.compare_digest(plan.digest, move_digest(plan.items))
            ):
                raise FileAccessError("整理计划已变更，请重新加载后核对。")
            if any(item.state in {"moving", "undoing"} for item in plan.items):
                raise FileAccessError("此计划有待核对的中断项，请先刷新计划。")
            eligible = {"moved", "undo_failed"} if undo else {"pending"}
            if not any(item.state in eligible for item in plan.items):
                raise FileAccessError("此计划没有可撤销项。" if undo else "此计划没有待执行项。")
            if undo and any(item.state == "pending" for item in plan.items):
                raise FileAccessError("请先完成计划中待执行的项目。")
            blocked = {item.file_id for _, item in self.store.inflight_moves()}
            for item in reversed(plan.items) if undo else plan.items:
                if cancelled():
                    break
                if item.state in eligible:
                    self._move(plan_id, item, undo, blocked)
            return self.store.move_plan(plan_id) or plan

    def _paths(self, item: MoveItem, undo: bool) -> tuple[Path, Path]:
        origin, destination = _relative_path(item.origin), _relative_path(item.destination)
        if (
            file_extension(origin) != file_extension(destination)
            or _key(origin) == _key(destination)
            or any(_excluded_name(part) for part in destination.parts)
        ):
            raise FileAccessError("计划中的文件名或目标位置无效。")
        return (destination, origin) if undo else (origin, destination)

    def _record(self, item: MoveItem, source: Path) -> FileRecord:
        file = self.store.file(item.file_id)
        if (
            file is None
            or file.source_id is not None
            or file.import_from is not None
            or file.relative_path != str(source)
            or file.version != item.version
            or (file.sha256 is not None and file.sha256 != item.sha256)
            or file.identity != item.identity
        ):
            raise FileAccessError("文件路径、内容或索引版本已变更，请核对资料库。")
        return file

    def _move(self, plan_id: str, item: MoveItem, undo: bool, blocked: set[int]) -> None:
        active, done, failed = (
            ("undoing", "undone", "undo_failed") if undo else ("moving", "moved", "failed")
        )
        renamed = False
        try:
            if item.file_id in blocked:
                raise FileAccessError("该文件在另一个中断计划中，请先核对其路径。")
            source, destination = self._paths(item, undo)
            file = self._record(item, source)
            target = self.workspace / destination
            if self.store.file_at(None, _key(destination)) or os.path.lexists(target):
                raise FileAccessError("目标位置已被占用，已保留现有文件。")
            info = self.library._file_info(file, self.workspace / source)
            fingerprint = _fingerprint(info)
            if fingerprint != _stored_fingerprint(file):
                raise FileAccessError("文件状态已变更，请刷新索引后重新预览。")
            with locked_rename(
                self.workspace / source, target, self.workspace, fingerprint, item.sha256
            ) as rename:
                self.store.record_move(plan_id, item, active)
                item = replace(item, state=active)
                rename()
                renamed = True
                fingerprint = _fingerprint(self.library._file_info(file, target))
                if fingerprint[3] != item.identity:
                    raise FileAccessError("移动后的文件身份需要核对。")
                self.store.record_move(
                    plan_id,
                    item,
                    done,
                    new_path=(destination, _key(destination)),
                    fingerprint=fingerprint,
                )
        except (OSError, FileAccessError) as error:
            code = getattr(error, "winerror", None)
            reason = {
                32: "文件或目录正在使用，请关闭后重试。",
                33: "文件或目录正在使用，请关闭后重试。",
                80: "目标位置已被占用，已保留现有文件。",
                183: "目标位置已被占用，已保留现有文件。",
            }.get(code, _reason(error))
            if renamed:
                blocked.add(item.file_id)
                self.store.record_move(plan_id, item, active, reason="文件已移动，等待核对索引。")
            else:
                self.store.record_move(plan_id, item, failed, reason=reason)

    def recover(self) -> set[int]:
        """Reconcile a committed intent after interruption. Never move files during recovery."""
        with self.store.organization_lock:
            unresolved = set()
            for plan_id, item in self.store.inflight_moves():
                if not self._recover_item(plan_id, item):
                    unresolved.add(item.file_id)
            return unresolved

    def _recover_item(self, plan_id: str, item: MoveItem) -> bool:
        undo = item.state == "undoing"
        try:
            plan = self.store.move_plan(plan_id)
            if plan is None or plan.digest != move_digest(plan.items):
                raise FileAccessError("计划摘要无法校验。")
            source, destination = self._paths(item, undo)
            file = self._record(item, source)
            original = self._matching_path(file, source, item.sha256)
            result = self._matching_path(file, destination, item.sha256)
            if result and not original:
                self.store.record_move(
                    plan_id,
                    item,
                    "undone" if undo else "moved",
                    reason="已核对中断前完成的移动。",
                    new_path=(destination, _key(destination)),
                    fingerprint=result,
                )
                return True
            if original and not result:
                self.store.record_move(
                    plan_id,
                    item,
                    "undo_failed" if undo else "failed",
                    reason="操作中断，文件仍在原位置。",
                )
                return True
        except (OSError, FileAccessError):
            pass
        self.store.record_move(
            plan_id,
            item,
            item.state,
            reason="无法确认文件位置，请核对原路径和目标路径后刷新。",
        )
        return False

    def _matching_path(
        self, file: FileRecord, relative: Path, sha256: str
    ) -> tuple[int, int, int, str] | None:
        path = self.workspace / relative
        try:
            info = self.library._file_info(file, path)
        except FileNotFoundError:
            return None
        fingerprint = _fingerprint(info)
        candidate = replace(file, relative_path=str(relative), sha256=sha256)
        if (
            info.st_nlink == 1
            and fingerprint[3] == file.identity
            and self.library.content_current(candidate)
        ):
            return fingerprint
        return None
