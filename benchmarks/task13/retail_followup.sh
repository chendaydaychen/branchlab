#!/usr/bin/env bash
# Run from the node3 checkout after the fixed-arrival matrix releases its instance.
set -euo pipefail
out="$R/14p"
python -u -m benchmarks.task13.repair_crossover --carrier-ablation --trials 1 --out "$out/carrier.jsonl"
python -u -m benchmarks.task13.tau_native_stream --steady --writer-jitter --trial 0 \
    --upstream "$R/14l/tau" --interval 10000 --modes T-2PL T-OCC focused --out "$out/jitter-0.jsonl"
python -m benchmarks.task13.retail_followup_report "$R/14n" "$out" --out "$out/summary.json"
cd "$out"
sha256sum carrier.jsonl jitter-*.jsonl summary.json > SHA256SUMS
