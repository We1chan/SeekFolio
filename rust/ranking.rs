//! Fuse ranked streams at the content level. Never pair a chunk with another copy.
use pyo3::prelude::*;
use std::collections::{HashMap, HashSet};

type Row = (String, i64, i64, f64);
type Ranked = (i64, Vec<i64>, f64, bool, bool);
struct Document {
    file: i64,
    chunks: Vec<i64>,
    score: f64,
    catalog: bool,
    keyword: bool,
    semantic: bool,
    cosine: f64,
}

/// Catalog first, BM25 next, labels last. Semantic scores come from normalized BGE.
#[pyfunction]
pub fn fuse(
    py: Python<'_>,
    lexical: Vec<Row>,
    semantic: Vec<Row>,
    strict: bool,
    depth: usize,
    minimum: f64,
) -> Vec<Ranked> {
    py.detach(move || merge(lexical, semantic, strict, depth, minimum))
}
fn merge(
    lexical: Vec<Row>,
    semantic: Vec<Row>,
    strict: bool,
    depth: usize,
    minimum: f64,
) -> Vec<Ranked> {
    let mut docs: HashMap<String, Document> = HashMap::new();
    for (is_keyword, stream) in [(true, lexical), (false, semantic)] {
        let mut rank = 0;
        for (key, file, chunk, sim) in stream {
            let doc = docs.entry(key).or_insert_with(|| Document {
                file,
                chunks: vec![],
                score: 0.,
                catalog: false,
                keyword: false,
                semantic: false,
                cosine: -1.,
            });
            if is_keyword && !doc.keyword {
                rank += 1;
                doc.score += (if strict { 1. } else { 0.78 }) / (50 + rank) as f64;
                doc.keyword = true;
            }
            if !is_keyword && !doc.semantic {
                rank += 1;
                let strength = 0.65 + 0.70 * ((sim - 0.48) / 0.32).clamp(0., 1.);
                doc.score += strength / (50 + rank) as f64;
                doc.cosine = sim;
                doc.semantic = true;
            }
            if chunk == 0 {
                doc.catalog = true;
            } else if doc.chunks.len() < depth && !doc.chunks.contains(&chunk) {
                if doc.chunks.is_empty() {
                    doc.file = file;
                }
                if doc.file == file {
                    doc.chunks.push(chunk);
                }
            }
        }
    }
    let mut rows: Vec<_> = docs
        .into_values()
        .map(|d| {
            (
                d.file,
                d.chunks,
                d.score,
                d.catalog,
                !d.keyword && d.cosine < minimum,
            )
        })
        .collect();
    rows.sort_unstable_by(|a, b| b.2.total_cmp(&a.2).then(a.0.cmp(&b.0)));
    rows
}

type Excerpt = (i64, f64, bool, String, String);
/// Lexical second pass. Keep borderline pure semantic results only with corroborating text.
#[pyfunction]
pub fn rerank(py: Python<'_>, query: String, terms: Vec<String>, rows: Vec<Excerpt>) -> Vec<i64> {
    py.detach(move || {
        let terms: Vec<_> = terms.iter().filter(|x| x.chars().count() >= 2).collect();
        let phrase = query.chars().count() >= 2;
        let mut ranked = vec![];
        for (id, base, borderline, name, body) in rows {
            let hits = terms
                .iter()
                .filter(|s| name.contains(s.as_str()) || body.contains(s.as_str()))
                .count();
            let coverage = hits as f64 / terms.len().max(1) as f64;
            if borderline && coverage < 0.34 {
                continue;
            }
            let exact = if phrase && name.contains(&query) {
                0.003
            } else if phrase && body.contains(&query) {
                0.0018
            } else {
                0.
            };
            ranked.push((id, base + exact + 0.0022 * coverage));
        }
        ranked.sort_unstable_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
        ranked.into_iter().map(|(id, _)| id).collect()
    })
}

/// Normalized character shingles ignore formatting and whitespace in document revisions.
fn shingles(text: &str) -> HashSet<u64> {
    let mut hashes = HashSet::new();
    let mut window = [0_u64; 5];
    let mut len = 0;
    for c in text
        .chars()
        .flat_map(char::to_lowercase)
        .filter(|c| c.is_alphanumeric())
    {
        window.rotate_left(1);
        window[4] = c as u64;
        len += 1;
        if len >= 5 {
            hashes.insert(
                window
                    .iter()
                    .fold(0_u64, |h, x| h.wrapping_mul(1000003).wrapping_add(*x)),
            );
        }
    }
    hashes
}

/// Exact Jaccard for candidates sharing shingles. The caller bounds the document sample.
#[pyfunction]
pub fn similar(py: Python<'_>, docs: Vec<(i64, String)>, minimum: f64) -> Vec<(i64, i64, f64)> {
    py.detach(move || {
        let mut index: HashMap<u64, Vec<usize>> = HashMap::new();
        let mut sizes = Vec::new();
        let mut matches = vec![];
        for (i, (id, text)) in docs.iter().enumerate() {
            let words = shingles(text);
            sizes.push(words.len());
            if words.len() < 8 {
                continue;
            }
            let mut counts = HashMap::new();
            for word in words {
                let list = index.entry(word).or_default();
                for &j in list.iter() {
                    *counts.entry(j).or_insert(0_usize) += 1;
                }
                list.push(i);
            }
            for (j, count) in counts {
                let score = count as f64 / (sizes[i] + sizes[j] - count) as f64;
                if score >= minimum {
                    matches.push((docs[j].0, *id, score));
                }
            }
        }
        matches.sort_unstable_by(|a, b| b.2.total_cmp(&a.2).then((a.0, a.1).cmp(&(b.0, b.1))));
        matches
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn fusion_keeps_passages_with_their_owner() {
        let k = vec![("copy".into(), 1, 0, 0.), ("copy".into(), 2, 7, 0.)];
        let s = vec![
            ("copy".into(), 1, 4, 0.8),
            ("copy".into(), 2, 7, 0.75),
            ("copy".into(), 2, 8, 0.7),
        ];
        let items = merge(k, s, true, 3, 0.53);
        assert_eq!(items.len(), 1);
        assert_eq!((items[0].0, &items[0].1), (2, &vec![7, 8]));
    }
    #[test]
    fn revisions_ignore_whitespace() {
        assert_eq!(
            shingles("中文 Text document"),
            shingles("中文text \ndocument!")
        );
    }
}
