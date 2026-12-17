-- Break register: one row per open break per month-end with ageing, materiality and priority.
-- A break's age runs from the first month-end it was reported, for as long as the contract stays
-- in break without interruption, even if its classification changes on the way (a late booking
-- that is still missing a month later becomes MISSING_IN_GL but keeps its age).
CREATE OR REPLACE TABLE recon.break_register AS
WITH islands AS (
    SELECT b.*, period_idx - ROW_NUMBER() OVER (PARTITION BY contract_id ORDER BY period_idx) AS island
    FROM recon.break_classified b
),
aged AS (
    SELECT i.*,
           MIN(period_end) OVER w                                        AS first_reported,
           LAG(break_class) OVER (PARTITION BY contract_id, island ORDER BY period_idx) AS prior_class
    FROM islands i
    WINDOW w AS (PARTITION BY contract_id, island)
)
SELECT
    'BRK-' || contract_id || '-' || STRFTIME(first_reported, '%Y%m') AS break_id,
    period_end, contract_id, break_class, break_sub_class, all_causes,
    entity, product_code, currency, expected_gl_account, fin_entity, fin_gl_account,
    in_gl, in_risk, posting_count, fin_ccy, risk_ccy, fin_eur, risk_eur, diff_eur, misstatement_eur,
    first_reported,
    DATE_DIFF('day', first_reported, period_end)                         AS age_days,
    DATE_DIFF('month', first_reported, period_end)                       AS age_months,
    -- the reconciliation runs at month-ends, so breaks age in whole months
    CASE DATE_DIFF('month', first_reported, period_end)
         WHEN 0 THEN '0 - New' WHEN 1 THEN '1 month' WHEN 2 THEN '2 months' ELSE '3+ months' END AS age_bucket,
    CASE WHEN period_end = first_reported THEN 'NEW'
         WHEN prior_class <> break_class THEN 'RECLASSIFIED' ELSE 'CARRIED_FORWARD' END AS status,
    CASE WHEN misstatement_eur >= getvariable('materiality_high_eur') THEN 'HIGH'
         WHEN misstatement_eur >= getvariable('materiality_medium_eur') THEN 'MEDIUM' ELSE 'LOW' END AS materiality,
    CASE WHEN misstatement_eur >= getvariable('materiality_high_eur')
              AND DATE_DIFF('month', first_reported, period_end) >= 1 THEN '1 - Escalate'
         WHEN misstatement_eur >= getvariable('materiality_high_eur') THEN '2 - Investigate now'
         WHEN misstatement_eur >= getvariable('materiality_medium_eur')
              AND DATE_DIFF('month', first_reported, period_end) >= 2 THEN '2 - Investigate now'
         WHEN DATE_DIFF('month', first_reported, period_end) >= 3 THEN '3 - Aged, clear down'
         ELSE '4 - Monitor' END                                          AS priority
FROM aged;

-- Breaks that were open last month-end and are gone this month-end
CREATE OR REPLACE TABLE recon.break_closed AS
SELECT nxt.period_end AS closed_period_end, r.break_id, r.contract_id, r.break_class, r.materiality,
       r.misstatement_eur, r.first_reported, DATE_DIFF('day', r.first_reported, nxt.period_end) AS days_to_clear
FROM recon.break_register r
JOIN recon.dim_period p   ON p.period_end = r.period_end
JOIN recon.dim_period nxt ON nxt.period_idx = p.period_idx + 1
WHERE NOT EXISTS (SELECT 1 FROM recon.break_register x
                  WHERE x.contract_id = r.contract_id AND x.period_end = nxt.period_end);

-- Does Level 2 explain Level 1? For each ledger cell, the Level 1 difference should equal the
-- signed effect of the contract-level breaks that sit in it. What is left is within-tolerance noise.
CREATE OR REPLACE TABLE recon.l1_explained AS
WITH effect AS (
    SELECT period_end, fin_entity AS entity, fin_gl_account AS gl_account, currency, SUM(fin_eur) AS eur
    FROM recon.break_register WHERE in_gl GROUP BY ALL
    UNION ALL
    SELECT period_end, entity, expected_gl_account, currency, -SUM(risk_eur)
    FROM recon.break_register WHERE in_risk GROUP BY ALL
),
cell AS (SELECT period_end, entity, gl_account, currency, SUM(eur) AS explained_eur FROM effect GROUP BY ALL)
SELECT l.period_end, l.entity, l.gl_account, l.currency, l.status, l.gl_eur, l.risk_eur, l.diff_eur,
       COALESCE(c.explained_eur, 0)              AS explained_eur,
       l.diff_eur - COALESCE(c.explained_eur, 0) AS residual_eur
FROM recon.l1_recon l
LEFT JOIN cell c USING (period_end, entity, gl_account, currency);
