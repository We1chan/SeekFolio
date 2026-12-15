"""Optional local HNSW comparison, using only aggregate statistics from existing vectors."""

import json
import statistics
import tempfile
from contextlib import closing
from itertools import islice
from time import perf_counter

import numpy as np
from usearch.index import Index

from samples.evaluate_library import ReadOnlyStore
from seekfolio.config import AppPaths
from seekfolio.embeddings import DIMENSIONS, READ_FINGERPRINTS, VectorIndex
from seekfolio.storage import SearchScope


def main():
    paths = AppPaths.resolve()
    store = ReadOnlyStore(paths.database)
    with closing(store.embeddings(READ_FINGERPRINTS, SearchScope())) as source:
        data = np.frombuffer(b"".join(v for _, _, v in islice(source, 15032)), dtype="<f4").reshape(
            -1, DIMENSIONS
        )
    assert len(data) >= 1032
    mat, queries = data[:-32], data[-32:]
    ids = np.arange(len(mat), dtype=np.uint64)
    hnsw = Index(ndim=DIMENSIONS, metric="cos", dtype="f32", connectivity=16, expansion_search=64)
    start = perf_counter()
    hnsw.add(ids, mat, threads=4)
    build = perf_counter() - start
    with tempfile.TemporaryDirectory() as tmp:
        t = perf_counter()
        exact = VectorIndex(tmp, mat.nbytes)
        exact.append([(i, i) for i in range(len(mat))], mat.tobytes())
        exact_build = perf_counter() - t
        rust, ann, recall = [], [], []
        for query in queries:
            start = perf_counter()
            top = exact.rank(query.tolist(), -1.0, 10, lambda: False)
            rust.append((perf_counter() - start) * 1000)
            start = perf_counter()
            approx = hnsw.search(query, 10)
            ann.append((perf_counter() - start) * 1000)
            # Compare against the exact threshold to account for tied duplicate passages.
            similarities = mat[approx.keys] @ query
            recall.append(float(np.mean(similarities >= top[-1][2] - 1e-5)))
        print(
            json.dumps(
                dict(
                    rows=len(mat),
                    queries=len(queries),
                    hnsw_build_s=build,
                    exact_build_s=exact_build,
                    hnsw_ms=statistics.median(ann),
                    rust_ms=statistics.median(rust),
                    threshold_recall_at_10=statistics.mean(recall),
                    matrix_bytes=mat.nbytes,
                    graph_serialized_bytes=hnsw.serialized_length,
                )
            )
        )


if __name__ == "__main__":
    main()
