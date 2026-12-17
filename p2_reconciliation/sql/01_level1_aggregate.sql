-- Level 1: general ledger against the risk extract by entity, product (GL account) and currency.
-- This is the control a finance team signs off: does the ledger agree with risk in total?
CREATE OR REPLACE TABLE recon.l1_recon AS
WITH risk AS (
    SELECT r.period_end, r.entity, m.gl_account, r.currency,
           COUNT(*) FILTER (WHERE ABS(r.exposure_ccy) > 0.005) AS risk_count,
           SUM(r.exposure_ccy) AS risk_ccy,
           SUM(r.exposure_eur) AS risk_eur
    FROM recon.risk_extract r
    JOIN recon.product_gl_map m USING (product_code)
    GROUP BY ALL
)
SELECT
    COALESCE(g.period_end, k.period_end)   AS period_end,
    COALESCE(g.entity, k.entity)           AS entity,
    COALESCE(g.gl_account, k.gl_account)   AS gl_account,
    COALESCE(g.currency, k.currency)       AS currency,
    COALESCE(g.posting_count, 0)           AS gl_count,
    COALESCE(k.risk_count, 0)              AS risk_count,
    COALESCE(g.balance_ccy, 0)             AS gl_ccy,
    COALESCE(k.risk_ccy, 0)                AS risk_ccy,
    COALESCE(g.balance_eur, 0)             AS gl_eur,
    COALESCE(k.risk_eur, 0)                AS risk_eur,
    COALESCE(g.balance_eur, 0) - COALESCE(k.risk_eur, 0)                 AS diff_eur,
    COALESCE(g.posting_count, 0) - COALESCE(k.risk_count, 0)             AS diff_count,
    ABS(COALESCE(g.balance_eur, 0) - COALESCE(k.risk_eur, 0))
        / NULLIF(GREATEST(ABS(COALESCE(g.balance_eur, 0)), ABS(COALESCE(k.risk_eur, 0))), 0) AS diff_pct,
    CASE WHEN ABS(COALESCE(g.balance_eur, 0) - COALESCE(k.risk_eur, 0)) <= getvariable('cell_tolerance_eur')
              AND COALESCE(g.posting_count, 0) = COALESCE(k.risk_count, 0)
         THEN 'MATCHED' ELSE 'BREAK' END                                 AS status
FROM recon.gl_balance g
FULL OUTER JOIN risk k
  ON k.period_end = g.period_end AND k.entity = g.entity
 AND k.gl_account = g.gl_account AND k.currency = g.currency;
