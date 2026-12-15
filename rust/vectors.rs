//! Exact cosine top-k. A bounded set of immutable blocks stays in RAM.
//! Overflow lives in a private delete-on-close file, never in the SQLite sort buffer.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashSet};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::PathBuf;

const DIM: usize = 512;
type Hit = (i64, i64, f32);

struct Block {
    ids: Vec<(i64, i64)>,
    matrix: Storage,
}

enum Storage {
    Hot(Vec<f32>),
    Cold(u64),
}

#[derive(Debug, PartialEq)]
struct Candidate(i64, i64, f32);

impl Eq for Candidate {}
impl Ord for Candidate {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .2
            .total_cmp(&self.2)
            .then(self.1.cmp(&other.1))
            .then(self.0.cmp(&other.0))
    }
}
impl PartialOrd for Candidate {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

#[pyclass(module = "seekfolio._core")]
pub struct VectorIndex {
    blocks: Vec<Block>,
    chunks: HashSet<i64>,
    file: Option<File>,
    dir: PathBuf,
    capacity: usize,
    #[pyo3(get)]
    resident_bytes: usize,
}

fn score(
    heap: &mut BinaryHeap<Candidate>,
    ids: &[(i64, i64)],
    values: &[f32],
    target: &[f32],
    min: f32,
    k: usize,
    allowed: Option<&HashSet<i64>>,
) {
    for (&(file, chunk), v) in ids.iter().zip(values.as_chunks::<DIM>().0) {
        if allowed.is_some_and(|set| !set.contains(&file)) {
            continue;
        }
        // Independent accumulators allow auto-vectorisation on x64.
        let mut parts = [0.0_f32; 8];
        for (left, right) in v.as_chunks::<8>().0.iter().zip(target.as_chunks::<8>().0) {
            for j in 0..8 {
                parts[j] += left[j] * right[j];
            }
        }
        let sim: f32 = parts.iter().sum();
        if sim >= min && sim.is_finite() {
            let item = Candidate(file, chunk, sim);
            if heap.len() < k {
                heap.push(item);
            } else if let Some(mut last) = heap.peek_mut()
                && item < *last
            {
                *last = item;
            }
        }
    }
}

#[pymethods]
impl VectorIndex {
    #[new]
    fn new(dir: PathBuf, capacity: usize) -> Self {
        Self {
            blocks: vec![],
            chunks: HashSet::new(),
            file: None,
            dir,
            capacity,
            resident_bytes: 0,
        }
    }

    fn __len__(&self) -> usize {
        self.chunks.len()
    }

    fn overlaps(&self, ids: Vec<i64>) -> bool {
        ids.iter().any(|id| self.chunks.contains(id))
    }

    fn append(&mut self, py: Python<'_>, ids: Vec<(i64, i64)>, blob: &[u8]) -> PyResult<()> {
        if ids.is_empty() || ids.len() * DIM * 4 != blob.len() {
            return Err(PyValueError::new_err("Invalid BGE block shape"));
        }
        py.detach(|| -> PyResult<()> {
            let matrix = if self.resident_bytes + blob.len() <= self.capacity {
                let mut data = vec![0_f32; ids.len() * DIM];
                bytemuck::cast_slice_mut(&mut data).copy_from_slice(blob);
                self.resident_bytes += blob.len();
                Storage::Hot(data)
            } else {
                if self.file.is_none() {
                    std::fs::create_dir_all(&self.dir)?;
                    self.file = Some(tempfile::tempfile_in(&self.dir)?);
                }
                let f = self.file.as_mut().unwrap();
                let pos = f.seek(SeekFrom::End(0))?;
                f.write_all(blob)?;
                Storage::Cold(pos)
            };
            self.chunks.extend(ids.iter().map(|r| r.1));
            self.blocks.push(Block { ids, matrix });
            Ok(())
        })
    }

    #[pyo3(signature=(target,min,k,cancelled,allowed=None))]
    fn rank(
        &mut self,
        py: Python<'_>,
        target: Vec<f32>,
        min: f32,
        k: usize,
        cancelled: Py<PyAny>,
        allowed: Option<HashSet<i64>>,
    ) -> PyResult<Vec<Hit>> {
        if target.len() != DIM || !target.iter().all(|f| f.is_finite()) {
            return Err(PyValueError::new_err("Invalid BGE query vector"));
        }
        let mut heap = BinaryHeap::new();
        let mut scratch = vec![];
        for block in &self.blocks {
            if cancelled.call0(py)?.is_truthy(py)? {
                return Ok(vec![]);
            }
            let file = &mut self.file;
            py.detach(|| -> std::io::Result<()> {
                let values = match &block.matrix {
                    Storage::Hot(v) => v.as_slice(),
                    Storage::Cold(pos) => {
                        let f = file.as_mut().unwrap();
                        f.seek(SeekFrom::Start(*pos))?;
                        scratch.resize(block.ids.len() * DIM, 0_f32);
                        f.read_exact(bytemuck::cast_slice_mut(&mut scratch))?;
                        &scratch
                    }
                };
                score(
                    &mut heap,
                    &block.ids,
                    values,
                    &target,
                    min,
                    k,
                    allowed.as_ref(),
                );
                Ok(())
            })?;
        }
        Ok(heap
            .into_sorted_vec()
            .into_iter()
            .map(|r| (r.0, r.1, r.2))
            .collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn topk_is_stable_across_blocks() {
        let mut heap = BinaryHeap::new();
        let target = vec![1.; DIM];
        for id in [3, 2, 1] {
            score(&mut heap, &[(9, id)], &target, &target, 0.5, 2, None);
        }
        assert_eq!(
            heap.into_sorted_vec(),
            vec![Candidate(9, 1, 512.), Candidate(9, 2, 512.)]
        );
    }
}
