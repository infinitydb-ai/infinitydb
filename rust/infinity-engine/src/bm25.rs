//! Deterministic tokenisation and BM25 scoring constants.
//!
//! No stemming and no language model: the same text always produces the same
//! terms, so the index is reproducible from the content alone.

use std::collections::BTreeMap;

pub const K1: f64 = 1.2;
pub const B: f64 = 0.75;

pub fn tokenize(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    for ch in text.chars() {
        if ch.is_alphanumeric() {
            for lower in ch.to_lowercase() {
                cur.push(lower);
            }
        } else if !cur.is_empty() {
            out.push(std::mem::take(&mut cur));
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

/// Term frequencies for one document.
pub fn term_frequencies(text: &str) -> BTreeMap<String, i64> {
    let mut map = BTreeMap::new();
    for term in tokenize(text) {
        *map.entry(term).or_insert(0) += 1;
    }
    map
}

/// BM25 term contribution.
pub fn contribution(tf: f64, doc_len: f64, avg_len: f64, idf: f64) -> f64 {
    let norm = K1 * (1.0 - B + B * doc_len / avg_len.max(1.0));
    idf * tf * (K1 + 1.0) / (tf + norm)
}

/// Robertson-Sparck Jones idf, always positive.
pub fn idf(n_docs: f64, df: f64) -> f64 {
    (1.0 + (n_docs - df + 0.5) / (df + 0.5)).ln().max(0.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tokenize_is_case_folded_and_punctuation_free() {
        assert_eq!(tokenize("Hello, WORLD! 42"), vec!["hello", "world", "42"]);
    }

    #[test]
    fn term_frequencies_count_repeats() {
        let tf = term_frequencies("the cat and the hat");
        assert_eq!(tf.get("the"), Some(&2));
        assert_eq!(tf.get("cat"), Some(&1));
    }

    #[test]
    fn rarer_terms_score_higher() {
        assert!(idf(100.0, 1.0) > idf(100.0, 50.0));
        assert!(idf(100.0, 100.0) >= 0.0);
    }

    #[test]
    fn contribution_grows_with_tf_and_shrinks_with_length() {
        let short = contribution(2.0, 10.0, 50.0, 2.0);
        let long = contribution(2.0, 200.0, 50.0, 2.0);
        let more = contribution(4.0, 10.0, 50.0, 2.0);
        assert!(short > long);
        assert!(more > short);
    }
}
