-- Level 2: match every contract in the sub-ledger to the risk extract and keep the ones that disagree.
-- A contract is matched when it appears once on each side, in the same entity, on the GL account
-- its product maps to, with amounts equal within tolerance in both transaction currency and EUR.
CREATE OR REPLACE TABLE recon.contract_diff AS
WITH fin AS (
    SELECT period_end, contract_id,
           COUNT(*)          AS posting_count,
           MIN(entity)       AS fin_entity,
           MIN(gl_account)   AS fin_gl_account,
           MIN(currency)     AS fin_currency,
           SUM(balance_ccy)  AS fin_ccy,
           SUM(balance_eur)  AS fin_eur
    FROM recon.fin_subledger
    GROUP BY period_end, contract_id
),
risk AS (
    SELECT r.period_end, r.contract_id, r.entity AS risk_entity, r.product_code, m.gl_account AS expected_gl_account,
           r.currency AS risk_currency, r.origination_date, r.exposure_ccy AS risk_ccy, r.exposure_eur AS risk_eur
    FROM recon.risk_extract r
    JOIN recon.product_gl_map m USING (product_code)
)
SELECT
    COALESCE(f.period_end, r.period_end)   AS period_end,
    COALESCE(f.contract_id, r.contract_id) AS contract_id,
    (f.contract_id IS NOT NULL)            AS in_gl,
    (r.contract_id IS NOT NULL)            AS in_risk,
    f.posting_count, f.fin_entity, f.fin_gl_account, f.fin_currency, f.fin_ccy, f.fin_eur,
    r.risk_entity, r.product_code, r.expected_gl_account, r.risk_currency, r.origination_date, r.risk_ccy, r.risk_eur
FROM fin f
FULL OUTER JOIN risk r ON r.period_end = f.period_end AND r.contract_id = f.contract_id
WHERE NOT (
        -- matched
        f.contract_id IS NOT NULL AND r.contract_id IS NOT NULL
    AND f.posting_count = 1
    AND f.fin_entity = r.risk_entity
    AND f.fin_gl_account = r.expected_gl_account
    AND ABS(f.fin_ccy - r.risk_ccy) <= getvariable('tolerance_ccy')
    AND ABS(f.fin_eur - r.risk_eur) <= getvariable('tolerance_eur')
)
-- a zero-balance contract in risk has nothing to post, so its absence from the ledger is not a break
AND NOT (f.contract_id IS NULL AND ABS(r.risk_ccy) <= 0.005);
