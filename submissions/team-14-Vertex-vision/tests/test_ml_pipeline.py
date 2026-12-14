"""
Comprehensive Machine Learning Pipeline Verification Suite for TriageIQ.

Tests:
1. Feature Engineering & Missingness Handling (zero row drops, vectorized Wilson match).
2. Strict Train-Before-Fit Preprocessing (no data leakage on unseen test rows).
3. Model 1: Supervised NLP Semantic Intent Classifier (CV scores, commercial vs off-target probs).
4. Model 2: Latent Binomial CVR Predictor & 1-click variance Surprise Z-score detection.
5. Model 3: IsolationForest Unsupervised Anomaly Detection.
6. Model 4: Multi-Model Benchmark Comparison (LogisticRegression, RandomForest,
   HistGradientBoosting, MLPNeuralNet), Bootstrap 95% CIs, Confusion Matrices,
   Slice Error Analysis, Feature Importances, and Local Feature Attributions.
7. Active Learning Retraining with weighted human analyst overrides.
8. TriageEngine batch ML pipeline, pure ML vs Policy Guardrail modes, and Copilot ML Q&A.
"""

import os
import unittest
import numpy as np
import pandas as pd

from backend.ml import (
    engineer_search_term_features,
    build_strict_feature_preprocessor,
    SemanticIntentClassifier,
    LatentCVRPredictor,
    SearchAnomalyDetector,
    TriageMLSystem,
    DEFAULT_BUNDLE_PATH,
    vectorized_wilson_bounds,
)
from backend import TriageEngine, AdvertiserProfile, generate_copilot_response
from triage_engine.stats import wilson_score_interval


def _build_synthetic_ppc_dataset(n_rows: int = 360, seed: int = 42) -> pd.DataFrame:
    """Generates a balanced synthetic PPC Search Term dataset covering all triage regimes."""
    rng = np.random.default_rng(seed)
    rows = []

    # 1. Strong winners (~90 rows)
    for i in range(90):
        clicks = int(rng.integers(25, 95))
        convs = int(rng.integers(3, max(4, int(clicks * 0.14))))
        cost = round(clicks * float(rng.uniform(3.0, 9.0)), 2)
        rows.append({
            "row_id": len(rows) + 1,
            "query_text": rng.choice([
                "working capital business loan",
                "commercial equipment financing quote",
                "sba 7a business loan apply",
                "instant business line of credit",
            ]),
            "campaign": rng.choice(["Search | Working Capital", "Search | Equipment Finance"]),
            "ad_group": "Commercial Core",
            "match_type": rng.choice(["Exact", "Phrase", "Broad"]),
            "impressions": clicks * int(rng.integers(6, 15)),
            "clicks": clicks,
            "cost": cost,
            "conversions": convs,
            "conversion_value": round(convs * float(rng.uniform(900.0, 2200.0)), 2),
        })

    # 2. Off-target & sustained spend bleeders (~90 rows)
    for i in range(90):
        is_off_target = (i % 2 == 0)
        clicks = int(rng.integers(18, 70)) if not is_off_target else int(rng.integers(3, 18))
        cost = round(float(rng.uniform(350.0, 750.0)), 2) if not is_off_target else round(clicks * float(rng.uniform(2.0, 8.0)), 2)
        rows.append({
            "row_id": len(rows) + 1,
            "query_text": rng.choice([
                "personal loan for bad credit",
                "free government grants money",
                "loan underwriter jobs hiring",
                "invoice template pdf free download",
            ]) if is_off_target else "how to qualify business loan with zero revenue",
            "campaign": "Search | Generic Business Loans",
            "ad_group": "Broad Discovery",
            "match_type": "Broad",
            "impressions": clicks * int(rng.integers(5, 14)),
            "clicks": clicks,
            "cost": cost,
            "conversions": 0,
            "conversion_value": 0.0,
        })

    # 3. Small-sample 1-click conversion variance traps + zero-conv peers (~60 rows)
    for i in range(60):
        clicks = int(rng.integers(1, 4))
        is_fluke_conv = (i % 4 == 0)
        rows.append({
            "row_id": len(rows) + 1,
            "query_text": "apply business loan approval online",
            "campaign": "Search | Generic Business Loans",
            "ad_group": "Startup Funding",
            "match_type": rng.choice(["Broad", "Exact"]),
            "impressions": clicks * 8,
            "clicks": clicks,
            "cost": round(clicks * float(rng.uniform(8.0, 22.0)), 2),
            "conversions": 1 if is_fluke_conv else 0,
            "conversion_value": 950.0 if is_fluke_conv else 0.0,
        })

    # 4. Dormant long-tail zero/low clicks (~120 rows)
    for i in range(n_rows - len(rows)):
        rows.append({
            "row_id": len(rows) + 1,
            "query_text": f"small business funding options state {i % 15}",
            "campaign": "Search | Working Capital",
            "ad_group": "General",
            "match_type": "Broad",
            "impressions": int(rng.integers(5, 45)),
            "clicks": int(rng.integers(0, 3)),
            "cost": round(float(rng.uniform(0.0, 18.0)), 2),
            "conversions": 0,
            "conversion_value": 0.0,
        })

    return pd.DataFrame(rows)


class TestMLPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.df = _build_synthetic_ppc_dataset(360, seed=42)
        cls.profile = AdvertiserProfile()
        cls.ml = TriageMLSystem(
            target_cpa=220.0,
            min_clicks_for_promotion=10,
            min_conversions_for_promotion=2,
        )
        cls.ml.fit(
            cls.df,
            supported_products=cls.profile.supported_products,
            off_target_triggers=cls.profile.off_target_triggers,
        )
        cls.out_df = cls.ml.predict_and_audit(
            cls.df,
            advertiser_name=cls.profile.name,
            off_target_triggers=cls.profile.off_target_triggers,
        )

    def test_vectorized_wilson_matches_scalar_exact(self):
        trials = np.array([0, 1, 2, 10, 61])
        succ = np.array([0, 1, 1, 2, 4])
        lo_v, hi_v = vectorized_wilson_bounds(succ, trials)
        for s, n, lv, hv in zip(succ, trials, lo_v, hi_v):
            ls, hs = wilson_score_interval(int(s), int(n))
            self.assertAlmostEqual(float(lv), ls, places=6)
            self.assertAlmostEqual(float(hv), hs, places=6)

    def test_missing_and_invalid_values_handled_zero_drops(self):
        dirty = pd.DataFrame([
            {"query_text": "working capital loan", "impressions": None, "clicks": "bad", "cost": -10.0, "conversions": np.nan, "conversion_value": None},
            {"query_text": "equipment loan", "impressions": 100, "clicks": 15, "cost": 120.0, "conversions": 2, "conversion_value": 800.0},
        ])
        feat = engineer_search_term_features(dirty)
        self.assertEqual(len(feat), 2, "Must preserve 100% of rows despite dirty nulls/negatives!")
        self.assertEqual(int(feat.iloc[0]["impressions_missing"]), 1)
        self.assertEqual(int(feat.iloc[0]["clicks_missing"]), 1)
        self.assertEqual(int(feat.iloc[0]["cost_missing"]), 1)
        self.assertEqual(float(feat.iloc[0]["cost"]), 0.0)

    def test_strict_train_before_fit_preprocessor(self):
        feat = engineer_search_term_features(self.df)
        train_part = feat.iloc[:250].copy()
        test_part = feat.iloc[250:].copy()
        prep = build_strict_feature_preprocessor(
            numeric_cols=["log1p_clicks", "log1p_cost", "ci_lower", "ci_width"],
            categorical_cols=["match_type", "campaign"],
            svd_components=6,
        )
        X_tr = prep.fit_transform(train_part)
        X_te = prep.transform(test_part)
        self.assertEqual(X_tr.shape[1], X_te.shape[1])
        self.assertEqual(X_te.shape[0], len(test_part))
        self.assertFalse(np.isnan(X_te).any())

    def test_nlp_semantic_intent_classifier_separates_domains(self):
        clf = SemanticIntentClassifier().fit(self.df)
        self.assertGreater(clf.cv_accuracy_, 0.70)
        preds = clf.predict_batch([
            "working capital business loan apply",
            "personal loan bad credit",
            "government grant free money",
            "finance underwriter careers hiring",
        ])
        self.assertEqual(preds.iloc[0]["ml_intent_label"], "COMMERCIAL_CORE")
        self.assertGreater(preds.iloc[0]["ml_commercial_prob"], 0.60)
        self.assertGreater(preds.iloc[1]["ml_off_target_prob"], 0.65)
        self.assertGreater(preds.iloc[2]["ml_off_target_prob"], 0.65)
        self.assertGreater(preds.iloc[3]["ml_off_target_prob"], 0.65)

    def test_latent_cvr_and_anomaly_models_flag_trap_rows(self):
        trap_rows = self.out_df[self.out_df["clicks"] <= 3]
        trap_conv = trap_rows[trap_rows["conversions"] == 1]
        self.assertFalse(trap_conv.empty)
        self.assertGreater(float(trap_conv["ml_cvr_surprise_z"].mean()), 1.0)
        self.assertTrue(self.out_df["ml_anomaly_score"].between(0.0, 1.0).all())

    def test_all_four_model_families_evaluated_and_well_calibrated(self):
        diag = self.ml.get_diagnostics_summary()
        self.assertTrue(diag["is_fitted"])
        bench = diag["benchmark_results"]
        names = {b["model_name"] for b in bench}
        self.assertEqual(names, {"LogisticRegression", "RandomForest", "HistGradientBoosting", "MLPNeuralNet"})

        for b in bench:
            self.assertGreater(b["accuracy"], 0.70)
            self.assertGreater(b["macro_f1"], 0.60)
            self.assertLessEqual(b["f1_ci_low"], b["f1_ci_high"])
            self.assertEqual(len(b["confusion_matrix"]), 3)
            self.assertEqual(len(b["confusion_matrix"][0]), 3)
            self.assertIn("PROMOTE", b["per_class"])
            self.assertIn("BLOCK", b["per_class"])
            self.assertIn("IGNORE", b["per_class"])

        self.assertGreater(len(diag["feature_importances"]), 5)
        self.assertGreater(len(diag["slice_analysis"]), 0)
        self.assertIn("roc_auc", diag["review_model_metrics"])

    def test_output_probabilities_sum_to_one_and_drivers_populated(self):
        prob_sum = (
            self.out_df["ml_prob_promote"]
            + self.out_df["ml_prob_block"]
            + self.out_df["ml_prob_ignore"]
        )
        self.assertTrue(np.allclose(prob_sum.to_numpy(), 1.0, atol=0.01))
        self.assertTrue(self.out_df["ml_prob_review"].between(0.0, 1.0).all())
        self.assertTrue((self.out_df["ml_top_drivers"].str.len() > 5).all())
        self.assertTrue(set(self.out_df["decision"]).issubset({"PROMOTE", "BLOCK", "IGNORE"}))

    def test_pure_ml_mode_and_active_learning_retrain(self):
        # Test Pure ML mode (no policy guardrail override) runs cleanly
        pure_df = self.ml.predict_and_audit(
            self.df.head(30),
            apply_policy_guardrail=False,
            model_name="RandomForest",
        )
        self.assertTrue((pure_df["ml_model_name"] == "RandomForest").all())
        self.assertTrue(set(pure_df["decision"]).issubset({"PROMOTE", "BLOCK", "IGNORE"}))

        # Test Active Learning retraining incorporates human override at 8x weight
        overrides = {
            "apply business loan approval online": {
                "reviewer_action": "APPROVED_PROMOTION",
                "final_decision": "PROMOTE",
                "reviewer_notes": "Approved manually for active training test",
                "reviewer": "Senior_Lead",
            }
        }
        retrained = TriageMLSystem(target_cpa=220.0)
        retrained.fit(self.df, human_overrides=overrides)
        diag_re = retrained.get_diagnostics_summary()
        self.assertGreater(diag_re["split_summary"]["human_override_rows"], 0)

    def test_engine_evaluate_dataframe_and_copilot_ml_qa(self):
        engine = TriageEngine(target_cpa=220.0, min_clicks_for_promotion=10, min_conversions_for_promotion=2)
        res_df = engine.evaluate_dataframe(self.df)
        self.assertEqual(len(res_df), len(self.df))
        self.assertTrue(engine.ml_diagnostics.get("is_fitted"))

        resp = generate_copilot_response(
            "Compare ML models and show feature importance",
            res_df,
            self.df,
            target_cpa=220.0,
            ml_diagnostics=engine.ml_diagnostics,
        )
        self.assertIn("HistGradientBoosting", resp)
        self.assertIn("ROC-AUC", resp)
        self.assertIn("Top Predictive ML Features", resp)

    def test_pretrained_bundle_exists_and_loads(self):
        self.assertTrue(os.path.exists(DEFAULT_BUNDLE_PATH), "Pretrained canonical ML bundle must exist!")
        loaded = TriageMLSystem.load_bundle(DEFAULT_BUNDLE_PATH)
        self.assertIsNotNone(loaded)
        self.assertTrue(loaded.is_fitted_)


if __name__ == "__main__":
    unittest.main()
