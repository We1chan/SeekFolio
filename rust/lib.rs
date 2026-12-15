use pyo3::prelude::*;
mod catalog;
mod ranking;
mod vectors;

#[pymodule]
fn _core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<vectors::VectorIndex>()?;
    m.add_class::<catalog::Scheduler>()?;
    m.add_function(wrap_pyfunction!(catalog::vector_source, m)?)?;
    m.add_function(wrap_pyfunction!(ranking::fuse, m)?)?;
    m.add_function(wrap_pyfunction!(ranking::rerank, m)?)?;
    m.add_function(wrap_pyfunction!(ranking::similar, m)?)?;
    m.add("VERSION", env!("CARGO_PKG_VERSION"))
}
