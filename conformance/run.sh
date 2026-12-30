#!/usr/bin/env bash
# Run the deletion conformance suite: receipt vectors + adversarial paths.
set -euo pipefail
cd "$(dirname "$0")/.."

python conformance/make_vectors.py --check
python -m pytest -q -p no:cacheprovider -rxX \
  tests/test_receipt_conformance.py \
  tests/test_conformance_vectors.py \
  tests/test_erase_adversarial.py \
  tests/test_erasure_durability.py \
  tests/test_attestation.py \
  tests/test_challenge_server.py
