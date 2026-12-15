"""Cross-language regressions. Everything uses the temporary library fixture."""

from pathlib import Path

import numpy as np
import pytest

from seekfolio import _core, insights
from seekfolio.continuous import ContinuousIndex
from seekfolio.embeddings import FINGERPRINT, READ_FINGERPRINTS
from seekfolio.library import FileAccessError
from seekfolio.qa import Questions, RemoteSettings
from seekfolio.search import Search
from seekfolio.storage import SearchScope


def test_vector_cache_exact_with_spill(tmp_path):
    rng = np.random.default_rng(41)
    matrix = rng.standard_normal((53, 512)).astype("<f4")
    matrix /= np.linalg.norm(matrix, axis=1)[:, None]
    idx = _core.VectorIndex(tmp_path, 512 * 4 * 7)
    for start in range(0, 53, 7):
        part = matrix[start : start + 7]
        idx.append([(i // 3, i) for i in range(start, start + len(part))], part.tobytes())
    expected = matrix @ matrix[10]
    assert idx.resident_bytes == 512 * 4 * 7
    assert len(idx) == 53 and idx.overlaps([37])
    for i in range(2):
        rows = idx.rank(matrix[10].tolist(), -1, 19, lambda: False)
        assert [r[1] for r in rows] == list(np.argsort(-expected)[:19])
        assert [r[2] for r in rows] == pytest.approx(sorted(expected, reverse=True)[:19], abs=1e-6)
    filtered = idx.rank(matrix[10].tolist(), -1, 3, lambda: False, {0, 5})
    expected_ids = [i for i in np.argsort(-expected) if i // 3 in {0, 5}][:3]
    assert [r[1] for r in filtered] == expected_ids
    assert not idx.rank(matrix[10].tolist(), -1, 3, lambda: False, set())
    assert idx.rank(matrix[10].tolist(), -1, 19, lambda: True) == []
    with pytest.raises(ValueError):
        idx.append([(1, 1)], b"bad")
    with pytest.raises(ValueError):
        idx.rank([], 0, 2, lambda: False)
    del idx
    assert not list(tmp_path.iterdir())


def test_restored_while_closed_is_queued_and_reindexed(library, tmp_path):
    folder = tmp_path / "course"
    folder.mkdir()
    note = folder / "paper.md"
    note.write_text("old_marker", encoding="utf8")
    sid = library.register_directory(folder)
    store = library.store

    def scan():
        service = ContinuousIndex(library)
        service._update(store.sources(), True)
        for _ in range(10):
            if not service._jobs:
                break
            service._update(store.sources(), False)
        assert not service._jobs and store.sources()[0].status == "ready"
        return store.file_at(sid, "paper.md")

    one = scan()
    library.set_file_tags(one.id, ("草稿",))
    note.rename(tmp_path / "old_marker.md")
    assert scan().status == "missing"
    note.write_text("new_marker", encoding="utf8")
    restored = scan()
    assert restored.status == "ready" and restored.id == one.id and restored.version > one.version
    assert store.file_tags(one.id) == ("草稿",)
    assert Search(library).find("new_marker", "keyword").hits
    assert not Search(library).find("old_marker", "keyword").hits


def test_scoped_reads_and_filters(library, tmp_path):
    store = library.store
    for name in ("aa", "bb"):
        note = tmp_path / (name + ".md")
        note.write_text(name + " sharedneedle", encoding="utf8")
        library.import_files([note])
    a, b = store.files()
    library.set_file_tags(a.id, ("课堂",))
    for file in (a, b):
        passage = store.first_passage(file.id)
        store.set_embeddings(FINGERPRINT, [(bytes(2048), passage.chunk_id)])
    sc = SearchScope(
        file_ids=(a.id,), tag="课堂", modified_after=a.modified_ns, min_size=3, max_size=a.size
    )
    expected = [(a.id, store.first_passage(a.id).chunk_id, bytes(2048))]
    assert list(store.embeddings(READ_FINGERPRINTS, sc)) == expected
    assert (
        list(store.embeddings(READ_FINGERPRINTS, SearchScope(), chunk_ids=[expected[0][1]]))
        == expected
    )
    assert list(store.embeddings(READ_FINGERPRINTS, SearchScope(file_ids=()))) == []
    assert [h.file.id for h in Search(library).find("sharedneedle", "keyword", sc).hits] == [a.id]
    assert (
        not Search(library).find("aa", "filename", SearchScope(modified_before=a.modified_ns)).hits
    )
    assert not Search(library).find("aa", "filename", SearchScope(max_size=1)).hits


def test_failed_tasks_precede_missing_and_page_correctly(library):
    store = library.store
    with store._session() as db:
        db.executemany(
            "INSERT INTO files(name,relative_path,path_key,extension,status) VALUES(?,?,?,'.txt',?)",
            [(str(i), str(i), str(i), "missing" if i < 120 else "failed") for i in range(222)],
        )
    assert all(f.status == "failed" for f in store.files(limit=100, status="tasks"))
    assert [f.status for f in store.files(limit=3, status="tasks", offset=100)] == [
        "failed",
        "failed",
        "missing",
    ]
    assert len(store.files(status="failed")) == 102


def test_chinese_token_boundary_fallback_is_exact(library, tmp_path):
    note = tmp_path / "course.txt"
    note.write_text("训练集过拟合时可以使用正则化", encoding="utf8")
    library.import_files([note])
    assert Questions(Search(library)).ask("过拟合", "keyword").citations
    assert not Questions(Search(library)).ask("未拟合", "keyword").citations


def test_study_checks_scope_and_numbers(library, tmp_path, monkeypatch):
    for i in range(3):
        path = tmp_path / f"file-{i}.md"
        path.write_text(f"sharednotes 预算为 {i + 8} 万元。", encoding="utf8")
        library.import_files([path])
    ids = tuple(f.id for f in library.store.files()[:2])
    scope = SearchScope(file_ids=ids)
    qa = Questions(Search(library))
    local = qa.study("摘要", scope)
    assert {c.passage.file.id for c in local.citations} == set(ids)
    assert "[1]" in local.text and "[2]" in local.text
    assert not qa.study("摘要", SearchScope()).citations

    def bad(_, q, ev):
        c = ev[0].passage
        return {
            "answer": "共 713 万元 [1]",
            "citations": [{"chunk_id": c.chunk_id, "version": c.file.version}],
        }

    monkeypatch.setattr("seekfolio.qa._request_answer", bad)
    phases = []
    result = qa.study("摘要", scope, RemoteSettings.local(), on_evidence=phases.append)
    assert phases and not result.text and result.citations
    monkeypatch.setenv("SEEKFOLIO_LOCAL_LLM_URL", "https://example.org/chat")
    assert RemoteSettings.local() is None


def test_rename_undo_reindexes_without_changing_passages(library, tmp_path):
    note = tmp_path / "download123.txt"
    note.write_text("NewCourseTitle\n数据库 事务 日志恢复 关系代数\n", encoding="utf8")
    library.import_files([note])
    original = library.store.files()[0]
    search = Search(library)
    org = library.organizer
    ids = {original.id}
    old = library.store.first_passage(original.id)
    library.store.set_embeddings(FINGERPRINT, [(bytes(2048), old.chunk_id)])
    labels = insights.proposals(
        library, search.semantic, ids, rename=False, cancelled=lambda: False
    )
    assert "数据库原理" in str(labels[original.id][0])
    tips = insights.proposals(library, search.semantic, ids, rename=True, cancelled=lambda: False)
    plan = org.preview(ids, recommendations=tips)
    assert library.path_for(original).is_file()
    assert org.run(plan.id, plan.digest, lambda: False).items[0].state == "moved"
    renamed = library.store.file(original.id)
    assert renamed.name == "NewCourseTitle.txt"
    assert library.preview(old.chunk_id, old.file.version).file.id == original.id
    assert not list(library.store.embeddings(FINGERPRINT, SearchScope()))
    assert not search.find("download123", "keyword").hits
    assert org.run(plan.id, plan.digest, lambda: False, undo=True).items[0].state == "undone"
    assert search.find("download123", "keyword").hits[0].file.id == original.id
    for path in ("../bad.txt", "wrong.exe", "credentials.txt"):
        with pytest.raises(FileAccessError):
            org.preview(
                ids, recommendations={original.id: (Path(path), original.version, original.sha256)}
            )


def test_similarity(library, tmp_path):
    for i in range(2):
        note = tmp_path / f"version{i}.txt"
        note.write_text(
            "第五章课程资料 数据库系统事务隔离 一致性 日志文件重做和回滚 预写日志 " + str(i),
            encoding="utf8",
        )
        library.import_files([note])
    pairs = insights.similar(library, [x.id for x in library.store.files()], lambda: False)
    assert len(pairs) == 1 and pairs[0][2] >= 0.8
    assert ".txt" in insights.space_report(library.store)


def test_literal_find_returns_all_body_chunks_in_document_order(library, tmp_path):
    file = tmp_path / "filenameonly.md"
    file.write_text(
        "# Part one\nAlpha title\n\n" + "paragraph. " * 750 + "\n\n# Part two\nALPHA ending",
        encoding="utf8",
    )
    library.import_files([file])
    scope = SearchScope(file_ids=(library.store.files()[0].id,))
    search = Search(library)
    assert not search.find_in_file("filenameonly", scope, 5).hits
    result = search.find_in_file("alpha", scope, 5)
    assert result.within_file and len(result.hits) >= 2
    assert "Alpha title" in result.hits[0].passages[0].text
    assert "ALPHA ending" in result.hits[-1].passages[0].text


def test_office_active_content_rejected():
    from io import BytesIO
    from zipfile import ZipFile

    from seekfolio.office_preview import validate

    for member, content in [
        ("doc/embeddings/binary", "blocked"),
        ("word/document.xml", "<x><instrText/></x>"),
        ("_rels/.rels", '<Relationship TargetMode="External"/>'),
        ("xl/sheet.xml", "<c><f>1+1</f></c>"),
    ]:
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr(member, content)
        with pytest.raises(FileAccessError):
            validate(data.getvalue(), ".docx")


def test_real_clip_and_reranker_if_configured():
    import os
    from io import BytesIO

    from PIL import Image

    from seekfolio.neural import Encoder

    if not (path := os.getenv("SEEKFOLIO_TEST_EXTRA")):
        pytest.skip("Set SEEKFOLIO_TEST_EXTRA to the directory containing CLIP and BGE reranker")
    clip = Encoder(Path(path), "clip")
    vectors = []
    for color in ("red", "blue"):
        buf = BytesIO()
        Image.new("RGB", (224, 224), color).save(buf, "PNG")
        vectors.append(np.frombuffer(clip.image_vector(buf.getvalue()), dtype="<f4"))
    q = clip.infer(["红色"], "text_embeds")[0]
    assert vectors[0] @ q > vectors[1] @ q
    reranker = Encoder(Path(path), "reranker")
    scores = reranker.infer(
        [("数据库事务", "事务的原子性和隔离性"), ("数据库事务", "天气晴朗适合郊游")], "logits"
    )
    assert scores[0, 0] > scores[1, 0]
