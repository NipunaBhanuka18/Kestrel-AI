# Kestrel benchmark: `baseline_main`

- **Manifest:** kestrel-regression-v1 v1.0.0 (sha256 `588c30ab4239b37a…`)
- **Kestrel commit:** `d803554745f17909f36746fecefcf780b0fa582f`
- **Model:** gemini-3.6-flash
- **Created:** 2026-12-08T15:03:45+00:00
- **Cases run:** 8

## Metrics

| Metric | Value |
| --- | --- |
| Precision | 100.0% |
| Recall | 50.0% |
| F1 | 0.667 |
| False-positive rate | n/a |
| Inconclusive rate | 50.0% |
| Symbol localization accuracy | 75.0% (3/4 TP) |
| Median latency | 72.4 s |
| Total cost (est.) | $0.2497 |
| Mean cost per PR (est.) | $0.0312 |

## Confusion matrix

| | Predicted REGRESSION | Predicted CLEAN | INCONCLUSIVE |
| --- | --- | --- | --- |
| **Expected REGRESSION** | TP = 4 | FN = 0 | 4 |
| **Expected CLEAN** | FP = 0 | TN = 0 | 0 |

## Per-case results

| Case | PR | Category | Expected | Actual | Class | Hyp. | Tests | Exec. | Verified | Symbol hit | Latency (s) | Cost (USD) | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PR-001 | [jd/tenacity#679](https://github.com/jd/tenacity/pull/679) | null_boundary | REGRESSION | INCONCLUSIVE | **INCONCLUSIVE** | 0 | 0 | 0 | 0 | n/a | 133.1 | 0.0000 | pipeline_error: Gemini request failed (GoogleAPIError): 503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model  |
| PR-002 | [jd/tenacity#677](https://github.com/jd/tenacity/pull/677) | type_coercion | REGRESSION | INCONCLUSIVE | **INCONCLUSIVE** | 1 | 1 | 1 | 0 | n/a | 86.3 | 0.0489 | no_decisive_execution: every executed test timed out or was a broken harness |
| PR-003 | [Textualize/rich#1950](https://github.com/Textualize/rich/pull/1950) | logic_error | REGRESSION | REGRESSION | **TP** | 1 | 1 | 1 | 1 | no | 140.7 | 0.0826 |  |
| PR-004 | [Textualize/rich#3401](https://github.com/Textualize/rich/pull/3401) | state_invariant | REGRESSION | REGRESSION | **TP** | 1 | 1 | 1 | 1 | yes | 126.3 | 0.0514 |  |
| PR-005 | [pallets/click#2934](https://github.com/pallets/click/pull/2934) | exception_handling | REGRESSION | REGRESSION | **TP** | 1 | 1 | 1 | 1 | yes | 44.8 | 0.0303 |  |
| PR-006 | [pallets/click#1825](https://github.com/pallets/click/pull/1825) | logic_error | REGRESSION | INCONCLUSIVE | **INCONCLUSIVE** | 0 | 0 | 0 | 0 | n/a | 8.7 | 0.0000 | pipeline_error: Gemini request failed (GoogleAPIError): 503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model  |
| PR-007 | [pallets/click#2151](https://github.com/pallets/click/pull/2151) | null_boundary | REGRESSION | INCONCLUSIVE | **INCONCLUSIVE** | 0 | 0 | 0 | 0 | n/a | 12.5 | 0.0000 | pipeline_error: Gemini request failed (GoogleAPIError): 503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model  |
| PR-008 | [python-attrs/attrs#1401](https://github.com/python-attrs/attrs/pull/1401) | type_coercion | REGRESSION | REGRESSION | **TP** | 1 | 1 | 1 | 1 | yes | 58.5 | 0.0365 |  |

## Definitions

- **Verdict:** REGRESSION if ≥ 1 sandbox-verified finding; CLEAN if none and at least one test executed decisively (passed or failed in product code); otherwise INCONCLUSIVE (pipeline error, timeout, SHA drift, or no decisive execution).
- **Precision** = TP / (TP + FP). **Recall** = TP / all REGRESSION cases (inconclusive regressions count as misses). **FPR** = FP / (FP + TN). **Inconclusive rate** = INCONCLUSIVE / total.
- **Symbol localization** = share of TPs where a verified finding targets the expected file and a related symbol (dotted-prefix or same trailing name).
- **Cost (estimate):** input tokens × $0.5/1M + output tokens × $3.0/1M + verifier wall time × $2.8e-05/s.
