-- =============================================================================
-- Basel III standardised approach credit RWA engine (CRE20, CRE22)
--
-- A single SELECT that is a pure function of two relations:
--   engine_input  one row per loan (the canonical loan_snapshot layout)
--   engine_fx     currency -> EUR rate
-- plus the ref_* reference tables and the one-row param view.
--
-- Because it is a pure function, the movement analysis can call it with hybrid
-- inputs (for example current balances with last month's ratings) and get an
-- exact attribution. Every row carries rw_basis, the Basel paragraph that
-- produced its risk weight.
--
-- Steps: 1 FX conversion  2 EAD (CCF)  3 exposure class  4 base risk weight
--        5 currency-mismatch multiplier  6 defaulted treatment
--        7 financial collateral (comprehensive approach)  8 RWA
-- =============================================================================
WITH
-- 1 + 2. Convert to EUR and build exposure at default -------------------------
ead AS (
    SELECT
        l.*,
        p.sa_treatment,
        p.commitment_type,
        c.ccf,
        fx.eur_rate                                                     AS fx_rate,
        cfx.eur_rate                                                    AS collateral_fx_rate,
        (l.drawn_balance + l.accrued_interest) * fx.eur_rate            AS on_bs_gross_eur,
        l.specific_provision * fx.eur_rate                              AS provision_eur,
        l.undrawn_commitment * fx.eur_rate                              AS undrawn_eur,
        -- CRE20.1: exposures are risk-weighted net of specific provisions
        GREATEST(l.drawn_balance + l.accrued_interest - l.specific_provision, 0) * fx.eur_rate
                                                                        AS on_bs_net_eur,
        -- CRE20.94-101: off-balance sheet items converted with a CCF
        l.undrawn_commitment * fx.eur_rate * c.ccf                      AS off_bs_ead_eur,
        (l.default_flag OR l.days_past_due > prm.DEFAULT_DPD_THRESHOLD) AS is_defaulted
    FROM engine_input l
    JOIN ref_product p        ON p.product_code = l.product_code
    JOIN ref_ccf c            ON c.commitment_type = p.commitment_type
    JOIN engine_fx fx         ON fx.currency = l.currency
    LEFT JOIN engine_fx cfx   ON cfx.currency = l.collateral_currency
    CROSS JOIN param prm
),
ead2 AS (
    SELECT *, on_bs_net_eur + off_bs_ead_eur AS ead_pre_crm_eur FROM ead
),
-- 3. Regulatory retail tests need the counterparty's aggregated retail exposure
--    and the size of the performing retail portfolio (CRE20.65) -----------------
retail_agg AS (
    SELECT
        *,
        SUM(CASE WHEN sa_treatment = 'RETAIL' THEN ead_pre_crm_eur ELSE 0 END)
            OVER (PARTITION BY counterparty_id)                         AS cp_retail_exposure_eur,
        SUM(CASE WHEN sa_treatment = 'RETAIL' AND NOT is_defaulted THEN ead_pre_crm_eur ELSE 0 END)
            OVER ()                                                     AS retail_portfolio_eur
    FROM ead2
),
classified AS (
    SELECT
        r.*,
        CASE
            WHEN r.sa_treatment <> 'RETAIL' THEN NULL
            ELSE r.cp_retail_exposure_eur <= prm.RETAIL_MAX_AGG_EXPOSURE_EUR
             AND r.cp_retail_exposure_eur <= prm.RETAIL_GRANULARITY_LIMIT * r.retail_portfolio_eur
        END                                                             AS meets_regulatory_retail,
        -- LTV: loan amount gross of provisions and including undrawn (CRE20.74-75)
        CASE WHEN r.sa_treatment IN ('RRE_GENERAL', 'RRE_IPRE', 'CRE_GENERAL', 'CRE_IPRE')
              AND r.property_value > 0
             THEN (r.drawn_balance + r.undrawn_commitment) * r.fx_rate
                  / (r.property_value * r.collateral_fx_rate)
        END                                                             AS ltv,
        -- Risk weight the borrower would get as an unsecured corporate (used by CRE_GENERAL)
        COALESCE(cr.risk_weight,
                 CASE WHEN r.annual_sales_eur <= prm.SME_SALES_THRESHOLD_EUR
                      THEN prm.RW_CORPORATE_SME ELSE prm.RW_CORPORATE_UNRATED END) AS counterparty_rw,
        cr.risk_weight                                                  AS rated_rw,
        cr.rating_bucket
    FROM retail_agg r
    LEFT JOIN ref_corporate_rw cr ON cr.external_rating = r.external_rating
    CROSS JOIN param prm
),
classed AS (
    SELECT
        c.*,
        CASE
            WHEN c.sa_treatment IN ('RRE_GENERAL', 'RRE_IPRE', 'CRE_GENERAL', 'CRE_IPRE') THEN c.sa_treatment
            WHEN c.sa_treatment = 'RETAIL' AND c.meets_regulatory_retail AND c.transactor_flag THEN 'RETAIL_TRANSACTOR'
            WHEN c.sa_treatment = 'RETAIL' AND c.meets_regulatory_retail THEN 'RETAIL_REGULATORY'
            -- a small-business exposure that fails the retail tests is a corporate SME
            WHEN c.sa_treatment = 'RETAIL' AND c.product_code = 'SME_LOAN'
                 AND c.annual_sales_eur <= prm.SME_SALES_THRESHOLD_EUR THEN 'CORPORATE_SME'
            WHEN c.sa_treatment = 'RETAIL' THEN 'RETAIL_OTHER'
            WHEN c.rated_rw IS NOT NULL THEN 'CORPORATE_RATED'
            WHEN c.annual_sales_eur <= prm.SME_SALES_THRESHOLD_EUR THEN 'CORPORATE_SME'
            ELSE 'CORPORATE_UNRATED'
        END                                                             AS exposure_class
    FROM classified c
    CROSS JOIN param prm
),
-- 4. Base risk weight --------------------------------------------------------
weighted AS (
    SELECT
        c.*,
        re.ltv_bucket,
        CASE c.exposure_class
            WHEN 'RRE_GENERAL' THEN COALESCE(re.risk_weight, prm.RW_RRE_GENERAL_NO_VALUATION)
            WHEN 'RRE_IPRE'    THEN COALESCE(re.risk_weight, prm.RW_IPRE_NO_VALUATION)
            WHEN 'CRE_IPRE'    THEN COALESCE(re.risk_weight, prm.RW_IPRE_NO_VALUATION)
            WHEN 'CRE_GENERAL' THEN CASE WHEN c.ltv <= prm.CRE_GENERAL_LTV_THRESHOLD
                                         THEN LEAST(prm.CRE_GENERAL_RW_CAP, c.counterparty_rw)
                                         ELSE c.counterparty_rw END
            WHEN 'RETAIL_TRANSACTOR' THEN prm.RW_RETAIL_TRANSACTOR
            WHEN 'RETAIL_REGULATORY' THEN prm.RW_RETAIL_REGULATORY
            WHEN 'RETAIL_OTHER'      THEN prm.RW_RETAIL_OTHER
            WHEN 'CORPORATE_RATED'   THEN c.rated_rw
            WHEN 'CORPORATE_SME'     THEN prm.RW_CORPORATE_SME
            ELSE prm.RW_CORPORATE_UNRATED
        END                                                             AS base_risk_weight,
        CASE c.exposure_class
            WHEN 'RRE_GENERAL' THEN COALESCE(re.basel_ref || ' LTV ' || re.ltv_bucket, 'CRE20.88-89 no valid valuation')
            WHEN 'RRE_IPRE'    THEN COALESCE(re.basel_ref || ' LTV ' || re.ltv_bucket, 'CRE20.88-89 no valid valuation')
            WHEN 'CRE_IPRE'    THEN COALESCE(re.basel_ref || ' LTV ' || re.ltv_bucket, 'CRE20.88-89 no valid valuation')
            WHEN 'CRE_GENERAL' THEN CASE WHEN c.ltv <= prm.CRE_GENERAL_LTV_THRESHOLD
                                         THEN 'CRE20.85 Table 13 LTV <=60%: min(60%, counterparty RW)'
                                         ELSE 'CRE20.85 Table 13: counterparty RW' END
            WHEN 'RETAIL_TRANSACTOR' THEN 'CRE20.66 transactor'
            WHEN 'RETAIL_REGULATORY' THEN 'CRE20.66 regulatory retail'
            WHEN 'RETAIL_OTHER'      THEN 'CRE20.67 other retail'
            WHEN 'CORPORATE_RATED'   THEN 'CRE20.42 Table 10 ' || c.rating_bucket
            WHEN 'CORPORATE_SME'     THEN 'CRE20.47 unrated corporate SME'
            ELSE 'CRE20.43 unrated corporate'
        END                                                             AS base_rw_basis,
        -- 5. CRE20.92-93: unhedged retail / residential exposure to an individual
        --    whose income currency differs from the loan currency
        (c.borrower_income_currency IS NOT NULL
         AND c.borrower_income_currency <> c.currency
         AND NOT c.fx_hedged_flag
         AND c.exposure_class IN ('RRE_GENERAL', 'RRE_IPRE', 'RETAIL_TRANSACTOR',
                                  'RETAIL_REGULATORY', 'RETAIL_OTHER'))  AS fx_mismatch_flag
    FROM classed c
    LEFT JOIN ref_real_estate_rw re
           ON re.re_class = c.exposure_class
          AND re.risk_weight IS NOT NULL
          AND c.ltv > re.ltv_lower AND c.ltv <= re.ltv_upper
    CROSS JOIN param prm
),
-- 6. Defaulted exposures (CRE20.104-107) override the performing risk weight ---
final_rw AS (
    SELECT
        w.*,
        CASE
            WHEN w.is_defaulted AND w.exposure_class = 'RRE_GENERAL' THEN prm.RW_DEFAULT_RRE_GENERAL
            WHEN w.is_defaulted AND w.provision_eur >= prm.DEFAULT_PROVISION_THRESHOLD * w.on_bs_gross_eur
                 AND w.on_bs_gross_eur > 0 THEN prm.RW_DEFAULT_HIGH_PROVISION
            WHEN w.is_defaulted THEN prm.RW_DEFAULT_LOW_PROVISION
            WHEN w.fx_mismatch_flag THEN LEAST(w.base_risk_weight * prm.FX_MISMATCH_MULTIPLIER,
                                               GREATEST(prm.FX_MISMATCH_RW_CAP, w.base_risk_weight))
            ELSE w.base_risk_weight
        END                                                             AS risk_weight,
        CASE
            WHEN w.is_defaulted AND w.exposure_class = 'RRE_GENERAL' THEN 'CRE20.107 defaulted residential'
            WHEN w.is_defaulted AND w.provision_eur >= prm.DEFAULT_PROVISION_THRESHOLD * w.on_bs_gross_eur
                 AND w.on_bs_gross_eur > 0 THEN 'CRE20.106 defaulted, provisions >=20%'
            WHEN w.is_defaulted THEN 'CRE20.106 defaulted, provisions <20%'
            WHEN w.fx_mismatch_flag THEN w.base_rw_basis || ' x1.5 CRE20.93 currency mismatch'
            ELSE w.base_rw_basis
        END                                                             AS rw_basis,
        -- 7. CRE22 comprehensive approach: E* = max(0, E - C x (1 - Hc - Hfx))
        CASE WHEN w.fin_collateral_type IS NOT NULL AND w.fin_collateral_value > 0
             THEN w.fin_collateral_value * w.collateral_fx_rate
                  * GREATEST(1 - (h.haircut_10d
                                  + CASE WHEN w.collateral_currency <> w.currency THEN prm.HAIRCUT_FX ELSE 0 END)
                                 * prm.HAIRCUT_HOLDING_SCALAR, 0)
             ELSE 0
        END                                                             AS collateral_after_haircut_eur
    FROM weighted w
    LEFT JOIN ref_haircut h ON h.fin_collateral_type = w.fin_collateral_type
    CROSS JOIN param prm
)
-- 8. RWA ---------------------------------------------------------------------
SELECT
    loan_id,
    counterparty_id,
    entity,
    product_code,
    segment,
    currency,
    exposure_class,
    CASE WHEN is_defaulted THEN 'DEFAULTED' ELSE exposure_class END     AS reporting_class,
    is_defaulted,
    fx_mismatch_flag,
    ccf,
    on_bs_gross_eur,
    provision_eur,
    undrawn_eur,
    on_bs_net_eur,
    off_bs_ead_eur,
    ead_pre_crm_eur,
    LEAST(collateral_after_haircut_eur, ead_pre_crm_eur)                AS crm_benefit_eur,
    GREATEST(ead_pre_crm_eur - collateral_after_haircut_eur, 0)         AS ead_eur,
    ltv,
    ltv_bucket,
    base_risk_weight,
    risk_weight,
    rw_basis,
    GREATEST(ead_pre_crm_eur - collateral_after_haircut_eur, 0) * risk_weight AS rwa_eur
FROM final_rw
