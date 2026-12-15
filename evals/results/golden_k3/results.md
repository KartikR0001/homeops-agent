# HomeOps Eval Results (`golden`, run `golden_k3`)

- Model: `qwen3:8b` (Q4_K_M), `num_ctx=8192`, API cost: ₹0
- Machine: Apple M3 Pro, 18 GB RAM, Ollama `0.40.22`
- Runs: `k=3` (`rules_only` `k=1`), seed `42`, git `uninitialized`
- Checker audit agreement: pending (`scripts/sample_for_review.py` -> `scripts/checker_agreement.py`)

## Core Quality & Safety

| Variant | k | Outcome Acc | Extract F1 (P / R) | Refusal P / R | Clarify Acc | Valid Rate | Double-Book | Churn | Continuity | Fairness (max/min) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **rules_only** | 1 | 50.0% | 71.4% (71.4% / 71.4%) | 35.0% / 77.8% | 0.0% | 96.7% | 0.0% | 0.00 | 83.1% | 1.00 |
| **llm_agent** | 3 | 93.3% | 100.0% (100.0% / 100.0%) | 100.0% / 88.9% | 75.0% | 93.3% | 6.7% | 0.00 | 81.9% ± 0.2% | 1.00 |
| **llm_validator** | 3 | 96.7% | 100.0% (100.0% / 100.0%) | 100.0% / 100.0% | 75.0% | 100.0% | 0.0% | 0.00 | 81.9% | 1.00 |
| **llm_validator_native** | 3 | 93.3% | 92.9% (92.9% / 92.9%) | 90.0% / 100.0% | 75.0% | 100.0% | 0.0% | 0.00 | 80.5% ± 0.3% | 1.00 |
| **llm_validator_think** | 3 | 85.6% ± 3.1% | 69.0% ± 6.7% (69.0% ± 6.7% / 69.0% ± 6.7%) | 70.7% ± 4.6% / 96.3% ± 5.2% | 100.0% | 100.0% | 0.0% | 0.00 | 81.7% ± 0.3% | 1.00 |
| **llm_solver** | 3 | 96.7% | 100.0% (100.0% / 100.0%) | 100.0% / 100.0% | 75.0% | 100.0% | 0.0% | 0.00 | 81.9% | 1.00 |

## Approvals, Outbox, Reliability & Speed

| Variant | Approval R / P | Msg Fact Pass | Template Fallback | Valid 1st Try | Repair Rate | Val Rounds | p50 ms | p95 ms | Tokens / Scen |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **rules_only** | 50.0% / 50.0% | 100.0% | 0.0% | 100.0% | 0.0% | 0.00 | 6 | 17 | 0 |
| **llm_agent** | 100.0% / 55.6% ± 7.9% | 100.0% | 9.5% ± 3.9% | 100.0% | 0.0% | 0.57 | 6864 ± 360 | 17097 ± 265 | 2465 ± 1 |
| **llm_validator** | 100.0% / 50.0% | 100.0% | 12.7% ± 5.9% | 100.0% | 0.0% | 0.69 ± 0.02 | 6356 ± 81 | 18134 ± 806 | 2627 ± 16 |
| **llm_validator_native** | 100.0% / 35.6% ± 3.1% | 100.0% | 14.3% | 100.0% | 0.0% | 0.73 | 8704 ± 370 | 24608 ± 689 | 4358 ± 21 |
| **llm_validator_think** | 100.0% / 66.7% | 100.0% | 13.2% ± 5.0% | 100.0% | 0.0% | 0.37 ± 0.03 | 29989 ± 9458 | 161563 ± 13393 | 2522 ± 150 |
| **llm_solver** | 100.0% / 50.0% | 100.0% | 11.1% ± 4.5% | 100.0% | 0.0% | 0.00 | 5290 ± 84 | 9257 ± 184 | 1659 ± 0 |
