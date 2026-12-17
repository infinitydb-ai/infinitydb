//! Reciprocal rank fusion and token budgeting for result assembly.

use std::collections::BTreeMap;

pub const RRF_K: f64 = 60.0;

/// Fuse ranked id lists by reciprocal rank: `weight / (k + rank)`.
/// Rank is 1-based. A record in both lists sums both contributions.
pub fn rrf(lists: &[(&[i64], f64)]) -> BTreeMap<i64, f64> {
    let mut scores: BTreeMap<i64, f64> = BTreeMap::new();
    for (ids, weight) in lists {
        for (i, id) in ids.iter().enumerate() {
            let rank = (i + 1) as f64;
            *scores.entry(*id).or_insert(0.0) += weight / (RRF_K + rank);
        }
    }
    scores
}

/// Conservative character-based token estimate: ceil(chars / 4), one per word
/// boundary not modelled. The same estimate the Python engine uses for budgets.
pub fn estimate_tokens(text: &str) -> usize {
    ((text.chars().count() + 3) / 4).max(1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn appears_in_both_lists_and_wins() {
        let a = [1_i64, 2, 3];
        let b = [3_i64, 2, 1];
        let fused = rrf(&[(&a, 1.0), (&b, 1.0)]);
        assert_eq!(fused.len(), 3);
        let edge = 1.0 / (RRF_K + 1.0) + 1.0 / (RRF_K + 3.0);
        let middle = 2.0 / (RRF_K + 2.0);
        assert!((fused[&1] - edge).abs() < 1e-9);
        assert!((fused[&3] - edge).abs() < 1e-9);
        assert!((fused[&2] - middle).abs() < 1e-9);
        assert!(fused[&1] > fused[&2]);
    }

    #[test]
    fn rank_one_beats_rank_two() {
        let a = [10_i64, 20];
        let fused = rrf(&[(&a, 1.0)]);
        assert!(fused[&10] > fused[&20]);
    }

    #[test]
    fn token_estimate_is_at_least_one() {
        assert_eq!(estimate_tokens(""), 1);
        assert_eq!(estimate_tokens("abcdefgh"), 2);
    }
}
