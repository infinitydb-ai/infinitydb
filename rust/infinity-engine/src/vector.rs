//! SQ8 vector primitives.
//!
//! Vectors are L2-normalised before quantisation, so the scaled dot product of
//! two quantised vectors approximates cosine similarity. Each vector stores one
//! `i8` per dimension plus a single `f32` scale, which is 4x smaller than
//! `f32` and 8x smaller than `f64` for the same dimension.

pub fn normalize(v: &[f32]) -> Vec<f32> {
    let norm = v.iter().map(|x| x * x).sum::<f32>().sqrt();
    if norm == 0.0 || !norm.is_finite() {
        return v.to_vec();
    }
    v.iter().map(|x| x / norm).collect()
}

/// Quantise a vector to `[-127, 127]` with a symmetric per-vector scale.
pub fn quantize(v: &[f32]) -> (Vec<i8>, f32) {
    let max_abs = v.iter().fold(0.0_f32, |acc, x| acc.max(x.abs()));
    if max_abs == 0.0 || !max_abs.is_finite() {
        return (vec![0; v.len()], 0.0);
    }
    let scale = max_abs / 127.0;
    let q = v
        .iter()
        .map(|x| (x / scale).round().clamp(-127.0, 127.0) as i8)
        .collect();
    (q, scale)
}

/// Scaled dot product of two quantised vectors of the same dimension.
/// Returns `None` when dimensions differ.
pub fn approx_dot(a: &[i8], scale_a: f32, b: &[i8], scale_b: f32) -> Option<f32> {
    if a.len() != b.len() {
        return None;
    }
    let mut acc: i32 = 0;
    for i in 0..a.len() {
        acc += a[i] as i32 * b[i] as i32;
    }
    Some(acc as f32 * scale_a * scale_b)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quantise_round_trips_within_scale() {
        let v = normalize(&[3.0, 4.0, 0.0]);
        let (q, scale) = quantize(&v);
        let reconstructed: Vec<f32> = q.iter().map(|x| *x as f32 * scale).collect();
        for (a, b) in v.iter().zip(&reconstructed) {
            assert!((a - b).abs() < 0.02);
        }
    }

    #[test]
    fn zero_vector_is_all_zeros() {
        let (q, scale) = quantize(&[0.0, 0.0]);
        assert_eq!(q, vec![0, 0]);
        assert_eq!(scale, 0.0);
    }

    #[test]
    fn dot_of_normalised_vector_with_itself_is_close_to_one() {
        let v = normalize(&[1.0, 2.0, 3.0, 4.0]);
        let (q, scale) = quantize(&v);
        let d = approx_dot(&q, scale, &q, scale).unwrap();
        assert!((d - 1.0).abs() < 0.01, "dot={d}");
    }

    #[test]
    fn dimension_mismatch_is_none() {
        assert!(approx_dot(&[1, 2], 0.1, &[1, 2, 3], 0.1).is_none());
    }
}
