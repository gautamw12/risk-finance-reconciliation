-- Classify each contract-level break by root cause.
-- Evidence used: the risk balance one month earlier, this month's and last month's FX rates,
-- the product-to-GL mapping, and the loan's origination date. A break can carry more than one
-- cause (for example wrong account and wrong rate); all are listed and the first is primary.
CREATE OR REPLACE TABLE recon.break_classified AS
WITH ev AS (
    SELECT d.*, p.period_idx,
           prev.exposure_ccy                      AS risk_prior_ccy,
           fx.eur_rate                            AS rate_now,
           fxp.eur_rate                           AS rate_prior,
           COALESCE(d.fin_ccy, 0) - COALESCE(d.risk_ccy, 0) AS diff_ccy,
           COALESCE(d.fin_eur, 0) - COALESCE(d.risk_eur, 0) AS diff_eur
    FROM recon.contract_diff d
    JOIN recon.dim_period p USING (period_end)
    LEFT JOIN recon.dim_period pp ON pp.period_idx = p.period_idx - 1
    LEFT JOIN recon.risk_extract prev ON prev.contract_id = d.contract_id AND prev.period_end = pp.period_end
    LEFT JOIN fx_rates fx  ON fx.snapshot_date = d.period_end AND fx.currency = COALESCE(d.fin_currency, d.risk_currency)
    LEFT JOIN fx_rates fxp ON fxp.snapshot_date = pp.period_end AND fxp.currency = COALESCE(d.fin_currency, d.risk_currency)
),
other_rate AS (   -- does the ledger's EUR amount fit another currency's rate?
    SELECT e.period_end, e.contract_id, MIN(o.currency) AS rate_of_currency
    FROM ev e JOIN fx_rates o ON o.snapshot_date = e.period_end AND o.currency NOT IN (e.fin_currency, 'EUR')
    WHERE e.in_gl AND e.in_risk AND ABS(e.fin_eur - e.fin_ccy * o.eur_rate) <= getvariable('tolerance_eur')
    GROUP BY 1, 2
),
flags AS (
    SELECT e.*, o.rate_of_currency,
           (NOT in_gl AND DATE_TRUNC('month', origination_date) = DATE_TRUNC('month', period_end)) AS f_late_booking,
           (NOT in_gl AND DATE_TRUNC('month', origination_date) <> DATE_TRUNC('month', period_end)) AS f_missing_gl,
           (NOT in_risk)                                                                    AS f_missing_risk,
           (in_gl AND in_risk AND posting_count > 1
              AND ABS(fin_ccy / posting_count - risk_ccy) <= getvariable('tolerance_ccy'))  AS f_duplicate,
           (in_gl AND in_risk AND fin_entity <> risk_entity)                                AS f_map_entity,
           (in_gl AND in_risk AND fin_gl_account <> expected_gl_account)                    AS f_map_account,
           (in_gl AND in_risk AND posting_count = 1)                                        AS single
    FROM ev e LEFT JOIN other_rate o USING (period_end, contract_id)
),
amounts AS (
    SELECT f.*,
           (single AND ABS(diff_ccy) > getvariable('tolerance_ccy') AND ABS(fin_ccy + risk_ccy) <= getvariable('tolerance_ccy')) AS f_sign,
           (single AND ABS(diff_ccy) > getvariable('tolerance_ccy') AND risk_prior_ccy IS NOT NULL
              AND ABS(fin_ccy - risk_prior_ccy) <= getvariable('tolerance_ccy'))                                              AS f_stale,
           (single AND ABS(diff_ccy) > getvariable('tolerance_ccy') AND ABS(fin_ccy - 10 * risk_ccy) <= 0.1)                   AS f_x10,
           (single AND ABS(diff_ccy) > getvariable('tolerance_ccy') AND ABS(fin_ccy - risk_ccy / 10) <= 0.011)                 AS f_div10,
           (single AND ABS(diff_ccy) >= 9 AND ABS(ROUND(diff_ccy) - diff_ccy) < 0.005 AND CAST(ROUND(ABS(diff_ccy)) AS BIGINT) % 9 = 0) AS f_transposition,
           (single AND ABS(diff_ccy) <= getvariable('tolerance_ccy') AND ABS(diff_eur) > getvariable('tolerance_eur'))         AS f_fx
    FROM flags f
),
classed AS (
    SELECT a.*,
           list_filter([
               CASE WHEN f_missing_gl   THEN 'MISSING_IN_GL' END,
               CASE WHEN f_late_booking THEN 'TIMING' END,
               CASE WHEN f_missing_risk THEN 'MISSING_IN_RISK' END,
               CASE WHEN f_duplicate    THEN 'DUPLICATE' END,
               CASE WHEN f_sign         THEN 'SIGN' END,
               CASE WHEN f_stale AND NOT f_sign THEN 'TIMING' END,
               CASE WHEN (f_x10 OR f_div10 OR f_transposition) AND NOT f_sign AND NOT f_stale THEN 'AMOUNT' END,
               CASE WHEN f_fx           THEN 'FX' END,
               CASE WHEN f_map_account OR f_map_entity THEN 'MAPPING' END
           ], lambda x: x IS NOT NULL) AS causes
    FROM amounts a
)
SELECT
    period_end, period_idx, contract_id,
    COALESCE(causes[1], 'UNEXPLAINED')                    AS break_class,
    CASE COALESCE(causes[1], 'UNEXPLAINED')
        WHEN 'MISSING_IN_GL'   THEN 'in risk, not in ledger'
        WHEN 'MISSING_IN_RISK' THEN CASE WHEN risk_prior_ccy IS NOT NULL THEN 'dropped from risk extract' ELSE 'never in risk extract' END
        WHEN 'TIMING'          THEN CASE WHEN f_late_booking THEN 'late_booking' ELSE 'stale_balance' END
        WHEN 'DUPLICATE'       THEN 'double_posting'
        WHEN 'SIGN'            THEN 'sign_flip'
        WHEN 'AMOUNT'          THEN CASE WHEN f_x10 THEN 'x10' WHEN f_div10 THEN 'div10' ELSE 'transposition' END
        WHEN 'FX'              THEN CASE WHEN rate_prior IS NOT NULL AND ABS(fin_eur - fin_ccy * rate_prior) <= getvariable('tolerance_eur') THEN 'stale_rate'
                                         WHEN rate_of_currency IS NOT NULL THEN 'wrong_currency_rate (' || rate_of_currency || ')'
                                         ELSE 'rate_unexplained' END
        WHEN 'MAPPING'         THEN CASE WHEN f_map_account AND f_map_entity THEN 'wrong_account_and_entity'
                                         WHEN f_map_account THEN 'wrong_account' ELSE 'wrong_entity' END
        ELSE 'amount difference with no pattern'
    END                                                   AS break_sub_class,
    CASE WHEN LEN(causes) = 0 THEN ['UNEXPLAINED'] ELSE causes END AS all_causes,
    in_gl, in_risk, posting_count,
    COALESCE(risk_entity, fin_entity)                     AS entity,
    product_code, expected_gl_account, fin_entity, fin_gl_account,
    COALESCE(risk_currency, fin_currency)                 AS currency,
    fin_ccy, risk_ccy, fin_eur, risk_eur, diff_ccy, diff_eur,
    -- gross amount misstated: the whole balance for presence and mapping breaks, the difference otherwise
    CASE WHEN NOT in_gl THEN ABS(risk_eur)
         WHEN NOT in_risk THEN ABS(fin_eur)
         WHEN (f_map_account OR f_map_entity) THEN GREATEST(ABS(risk_eur), ABS(diff_eur))
         ELSE ABS(diff_eur) END                           AS misstatement_eur
FROM classed;
