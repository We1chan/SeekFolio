//! SQL planning for the shared SQLite connection and fair queue rotation.
use pyo3::prelude::*;

#[pyfunction]
pub fn vector_source(scoped: bool, delta: bool) -> &'static str {
    if delta {
        // A delta names exact rowids. A fingerprint index scan here would cost O(library).
        "FROM chunks c NOT INDEXED CROSS JOIN sections s ON s.id=c.section_id
         CROSS JOIN files f ON f.id=s.file_id"
    } else if scoped {
        "FROM files f CROSS JOIN sections s INDEXED BY sections_file ON s.file_id=f.id
         CROSS JOIN chunks c INDEXED BY chunks_section ON c.section_id=s.id"
    } else {
        // Preserve rowid order without materializing every vector in an ORDER BY sorter.
        "FROM chunks c NOT INDEXED CROSS JOIN sections s ON s.id=c.section_id
         CROSS JOIN files f ON f.id=s.file_id"
    }
}

type Job = (i64, bool);
#[pyclass(module = "seekfolio._core")]
#[derive(Default)]
pub struct Scheduler {
    cursors: [Option<i64>; 2],
    tick: u64,
}

#[pymethods]
impl Scheduler {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn next_job(&mut self, jobs: Vec<Job>) -> Option<Job> {
        let prefer_image = self.tick % 5 == 4;
        self.tick = self.tick.wrapping_add(1);
        for lane in [prefer_image, !prefer_image] {
            let cursor = &mut self.cursors[lane as usize];
            let next = jobs
                .iter()
                .copied()
                .filter(|j| j.1 == lane)
                .min_by_key(|j| (cursor.is_some_and(|id| j.0 <= id), j.0));
            if let Some((id, _)) = next {
                *cursor = Some(id);
                return next;
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rotate_and_avoid_starvation() {
        let mut q = Scheduler::new();
        let jobs = vec![(4, true), (2, false), (7, false)];
        let results: Vec<_> = (0..6)
            .map(|_| q.next_job(jobs.clone()).unwrap().0)
            .collect();
        assert_eq!(results, vec![2, 7, 2, 7, 4, 2]);
        assert_eq!(q.next_job(vec![]), None);
    }
}
