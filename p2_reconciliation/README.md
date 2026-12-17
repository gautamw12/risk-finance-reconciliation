# Project 2: Risk-to-finance reconciliation and break management

Reconciles a finance sub-ledger and general ledger to the risk system's loan extract across 13 month-ends, classifies every break by root cause, tracks ageing and materiality, and measures how many deliberately planted errors the checks catch.

## Results

| Measure | Value |
|---|---|
| Records reconciled | 29,259,024 (14.68M risk, 14.58M ledger) |
| Planted error instances (contract-months) | 32,462 across 8 types and 15 sub-types |
| Detected | 99.12% |
| Assigned the correct root cause | 99.79% of those detected |
| False positives | 0 of 32,145 breaks reported |
| Ledger-level difference explained by contract-level breaks | all but EUR 1,890 of EUR 5.45bn; worst cell EUR 25 |
| Run time | 5 seconds for the reconciliation |

![Detection](../docs/img/p2_detection.png)

The 287 misses are all cases with nothing to find: 234 where the planted error had no effect above the EUR 1 tolerance (a stale balance on a loan whose balance did not change, or a stale FX rate on a small balance), and 53 where the contract had a zero balance that month. Together they carry EUR 86 of visible difference.

**Why detection is this high.** Both extracts share a contract identifier, so matching is exact. Real reconciliations often have to match on attributes, which is harder; that is the natural next extension.

## How it works

1. **Build both sides** (`build_extracts.py`). The risk extract and the finance sub-ledger are derived from the Project 1 loan book. Errors are then planted, mostly in the ledger, and the list is saved to a separate answer-key file.
2. **Level 1** (`sql/01`). General ledger against risk by entity, GL account and currency: 924 cells, of which 881 break.
3. **Level 2** (`sql/02`). Every contract matched on its identifier; matched means same entity, the GL account its product maps to, and amounts equal within tolerance in both transaction currency and EUR.
4. **Classify** (`sql/03`). Each break is tested against evidence: last month's risk balance, this and last month's FX rates, the product-to-GL mapping and the origination date.
5. **Break register** (`sql/04`). Ageing in months from first report, materiality, priority, breaks closed, and a check that Level 2 explains Level 1.

| Class | Rule |
|---|---|
| Missing in GL / in risk | Present on one side only (a zero-balance loan absent from the ledger is not a break) |
| Timing | Ledger equals last month's risk balance; or a loan originated this month is not booked yet |
| FX | Transaction-currency amounts agree but EUR differs; sub-typed by whether last month's rate or another currency's rate fits |
| Mapping | Amounts agree but the GL account or entity is wrong |
| Duplicate, sign, amount | Posted twice; equal and opposite; ten times, one tenth, or a difference divisible by 9 (transposition) |
| Unexplained | A difference that fits no pattern is left unexplained, not forced into a class |

A break keeps its age when its diagnosis changes: a late booking still missing a month later becomes "missing in GL" at one month old.

## Break management at the latest month-end

| Priority | Breaks | Amount misstated |
|---|---|---|
| 1 Escalate (high materiality, a month or more old) | 117 | EUR 94.1m |
| 2 Investigate now | 293 | EUR 76.3m |
| 3 Aged, clear down | 196 | EUR 0.6m |
| 4 Monitor | 1,522 | EUR 38.8m |

Materiality is high from EUR 250,000 and medium from EUR 10,000. 18,052 breaks were closed over the year, 46 days after first report on average.

## Tolerance is a trade-off

| Contract tolerance | Detection | False positives |
|---|---|---|
| EUR 0.25 | 99.5% | 107,527 |
| EUR 1 (policy) | 99.1% | 0 |
| EUR 10 | 97.1% | 0 |
| EUR 100 | 91.5% | 0 |
| EUR 1,000 | 71.5% | 0 |

The ledger carries rounding noise of up to 40 cents on about 2% of contracts. A tolerance below that buries the real breaks; a tolerance above EUR 1 starts losing them.

## Tests

Hand-built extracts check each classification rule, tolerance handling, ageing across reclassification, and materiality. Controls on the full run check that the reconciliation code never references the answer key, that Level 2 explains Level 1, and that detection, precision and classification stay above 99%.
