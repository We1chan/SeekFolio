"""Shared, parameterized scope for every retrieval path."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SearchScope:
    extension: str | None = None
    source: str | None = None
    file_ids: tuple[int, ...] | None = None
    content_only: bool = False
    source_id: int | None = None
    extensions: tuple[str, ...] = ()
    content_hash: str | None = None
    tag: str = ""
    min_size: int | None = None
    max_size: int | None = None
    modified_after: int | None = None
    modified_before: int | None = None

    def clause(self, *, catalog: bool = False) -> tuple[str, list[str | int]]:
        if catalog:
            conditions = ["f.status != 'missing'"]
        elif self.content_only:
            conditions = ["f.status = 'ready'"]
        else:
            conditions = ["f.status IN ('ready', 'cataloged')"]
        parameters: list[str | int] = []
        if self.extension is not None:
            conditions.append("f.extension = ?")
            parameters.append(self.extension)
        if self.extensions:
            conditions.append(f"f.extension IN ({','.join('?' for _ in self.extensions)})")
            parameters.extend(self.extensions)
        if self.source == "managed":
            conditions.append("f.source_id IS NULL")
        elif self.source == "linked":
            conditions.append("f.source_id IS NOT NULL")
        if self.source_id is not None:
            conditions.append("f.source_id = ?")
            parameters.append(self.source_id)
        if self.content_hash is not None:
            conditions.extend(("f.sha256 = ?", "f.size > 0"))
            parameters.append(self.content_hash)
        if self.file_ids is not None:
            if self.file_ids:
                conditions.append(f"f.id IN ({','.join('?' for _ in self.file_ids)})")
                parameters.extend(self.file_ids)
            else:
                conditions.append("0")
        if self.tag:
            conditions.append(
                "EXISTS (SELECT 1 FROM file_tags t, json_each(t.tags) j WHERE t.file_id=f.id AND j.value = ? COLLATE NOCASE)"
            )
            parameters.append(self.tag)
        for expr, value in (
            ("size >=", self.min_size),
            ("size <=", self.max_size),
            ("modified_ns >=", self.modified_after),
            ("modified_ns <", self.modified_before),
        ):
            if value is not None:
                conditions.append(f"f.{expr} ?")
                parameters.append(value)
        return " AND ".join(conditions), parameters
