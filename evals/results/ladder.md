# Tool-Calling Quality Ladder (`qwen3:8b`)

- Probes: 25 (`evals/probes/understand.jsonl`)
- Runs per level: 3 (values shown as mean and min–max spread)

| Level | Config | Model | Valid 1st Try | Correct Action | Intent F1 | Invented Rate | p50 ms | p95 ms |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **L0** | Native tool calling, plain prompt | `qwen3:8b` | 92.0% (88–96%) | 68.0% (64–72%) | 27.8% (25–33%) | 0.0% (0–0%) | 1815 (1798–1825) | 4813 (4051–5612) |
| **L1** | + JSON-schema constrained structured call | `qwen3:8b` | 84.0% (80–88%) | 62.7% (60–64%) | 19.4% (14–22%) | 0.0% (0–0%) | 1569 (1504–1688) | 3998 (3855–4261) |
| **L2** | + Hinglish glossary pre-processing | `qwen3:8b` | 74.7% (72–80%) | 69.3% (64–72%) | 35.6% (26–46%) | 2.7% (0–4%) | 2155 (2095–2246) | 4298 (4149–4404) |
| **L3** | + Few-shot examples (understand_v1.md) | `qwen3:8b` | 100.0% (100–100%) | 100.0% (100–100%) | 100.0% (100–100%) | 0.0% (0–0%) | 2025 (1960–2059) | 3443 (3327–3503) |
| **L4** | + Repair retry and invention check | `qwen3:8b` | 100.0% (100–100%) | 100.0% (100–100%) | 100.0% (100–100%) | 0.0% (0–0%) | 1992 (1972–2020) | 3460 (3321–3624) |
| **L5** | + Thinking mode on | `qwen3:8b` | 100.0% (100–100%) | 93.3% (92–96%) | 88.9% (83–92%) | 0.0% (0–0%) | 13485 (12392–14154) | 81025 (76040–87590) |

- Skipped `L6`: model `qwen3:8b-q8_0` not present in local Ollama
