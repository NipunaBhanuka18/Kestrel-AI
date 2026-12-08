# Kestrel benchmark: `trace_github_pr001`

- **Manifest:** kestrel-regression-v1 v1.0.0 (sha256 `588c30ab4239b37a…`)
- **Kestrel commit:** `d803554745f17909f36746fecefcf780b0fa582f`
- **Model:** gemini-3.6-flash
- **Created:** 2026-12-08T14:35:21+00:00
- **Cases run:** 1 (selection: case_ids=['PR-001'])

## Metrics

| Metric | Value |
| --- | --- |
| Precision | 100.0% |
| Recall | 100.0% |
| F1 | 1.000 |
| False-positive rate | n/a |
| Inconclusive rate | 0.0% |
| Symbol localization accuracy | 100.0% (1/1 TP) |
| Median latency | 66.6 s |
| Total cost (est.) | $0.0412 |
| Mean cost per PR (est.) | $0.0412 |

## Confusion matrix

| | Predicted REGRESSION | Predicted CLEAN | INCONCLUSIVE |
| --- | --- | --- | --- |
| **Expected REGRESSION** | TP = 1 | FN = 0 | 0 |
| **Expected CLEAN** | FP = 0 | TN = 0 | 0 |

## Per-case results

| Case | PR | Category | Expected | Actual | Class | Hyp. | Tests | Exec. | Verified | Symbol hit | Latency (s) | Cost (USD) | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PR-001 | [jd/tenacity#679](https://github.com/jd/tenacity/pull/679) | null_boundary | REGRESSION | REGRESSION | **TP** | 2 | 2 | 2 | 2 | yes | 66.6 | 0.0412 |  |

## Definitions

- **Verdict:** REGRESSION if ≥ 1 sandbox-verified finding; CLEAN if none and at least one test executed decisively (passed or failed in product code); otherwise INCONCLUSIVE (pipeline error, timeout, SHA drift, or no decisive execution).
- **Precision** = TP / (TP + FP). **Recall** = TP / all REGRESSION cases (inconclusive regressions count as misses). **FPR** = FP / (FP + TN). **Inconclusive rate** = INCONCLUSIVE / total.
- **Symbol localization** = share of TPs where a verified finding targets the expected file and a related symbol (dotted-prefix or same trailing name).
- **Cost (estimate):** input tokens × $0.5/1M + output tokens × $3.0/1M + verifier wall time × $2.8e-05/s.
