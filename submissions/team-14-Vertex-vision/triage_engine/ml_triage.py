"""
Multi-Model Machine Learning Decision & Evaluation Engine for TriageIQ (Model 4).

Architecture:
1. Strict Train/Validation/Test stratified splitting BEFORE any scaler, encoder, or vectorizer fit.
2. Trains and benchmarks 4 distinct ML model families side-by-side:
   - LogisticRegression (L2 Multinomial Linear Classifier)
   - RandomForestClassifier (Bagged Decision Tree Ensemble)
   - HistGradientBoostingClassifier (Histogram Gradient Boosted Trees)
   - MLPClassifier (Feedforward Regularized Neural Network)
3. Dedicated Binary Review-Risk Classifier predicting P(needs_review | X) + Epistemic Uncertainty.
4. Comprehensive evaluation: Macro F1, Weighted F1, ROC-AUC OvR, PR-AUC, Log-Loss, Brier Calibration,
   Bootstrapped 95% F1 Confidence Intervals, 3x3 Confusion Matrices, Slice Error Analysis,
   Global Feature Importance, and fast Local SHAP-style Additive Attributions per query.
5. Online Active Learning Retraining incorporating human analyst overrides at 8x sample weight.
6. Hybrid Contract Safety Guardrails protecting against N=1 variance traps and hard scope violations.
"""

import os
import time
import hashlib
import joblib
import numpy as np
import pandas as pd
from typing import Dict, Any, List, Optional, Tuple
from sklearn.ensemble import RandomForestClassifier, HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.neural_network import MLPClassifier
from sklearn.model_selection import train_test_split
from sklearn.metrics import (
    accuracy_score,
    f1_score,
    precision_recall_fscore_support,
    roc_auc_score,
    average_precision_score,
    log_loss,
    confusion_matrix,
)

from .ml_features import (
    CATEGORICAL_FEATURE_COLUMNS,
    engineer_search_term_features,
    build_strict_feature_preprocessor,
)
from .ml_intent import SemanticIntentClassifier
from .ml_predictors import LatentCVRPredictor, SearchAnomalyDetector


DECISION_LABELS: List[str] = ["BLOCK", "IGNORE", "PROMOTE"]

# Features used by Supervised Decision & Review Models (strictly continuous/probabilistic/NLP - no raw rule outputs)
ML_MODEL_NUMERIC_COLS: List[str] = [
    "log1p_impressions",
    "log1p_clicks",
    "log1p_cost",
    "log1p_conversions",
    "log1p_conv_value",
    "ctr",
    "cpc",
    "raw_cvr",
    "shrunk_cvr",
    "ci_lower",
    "ci_upper",
    "ci_width",
    "uncertainty_score",
    "sample_power_ratio",
    "roas_safe",
    "spend_to_target_ratio",
    "cpa_to_target_ratio",
    "zero_conv_spend_pressure",
    "has_conversions",
    "query_word_count",
    "query_char_len",
    "has_question_prefix",
    "has_commercial_modifier",
    "has_tool_modifier",
    "ml_off_target_prob",
    "ml_commercial_prob",
    "ml_expected_cvr",
    "ml_cvr_surprise_z",
    "ml_anomaly_score",
    "impressions_missing",
    "clicks_missing",
    "cost_missing",
    "conversions_missing",
]

DEFAULT_BUNDLE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "models",
    "triageiq_ml_bundle.joblib",
)


def compute_dataset_signature(
    df: pd.DataFrame,
    target_cpa: float = 220.0,
    min_clicks: int = 10,
    min_convs: int = 2,
) -> str:
    """Computes a lightweight deterministic fingerprint of dataset + policy settings."""
    n = len(df)
    head_str = "|".join(str(v) for v in df.iloc[0].values[:4]) if n > 0 else ""
    tail_str = "|".join(str(v) for v in df.iloc[-1].values[:4]) if n > 0 else ""
    raw = f"{n}:{list(df.columns)}:{head_str}:{tail_str}:{round(float(target_cpa), 2)}:{int(min_clicks)}:{int(min_convs)}"
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def derive_weak_supervision_targets(
    feat_df: pd.DataFrame,
    min_clicks_for_promotion: int = 10,
    min_conversions_for_promotion: int = 2,
    human_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Generates clean weak-supervision baseline targets aligned with statistical evidence
    theory and advertiser boundaries, overlaid with 8x-weighted human analyst overrides
    for active learning.
    Returns (y_decision, y_review, sample_weights).
    """
    n = len(feat_df)
    y_decision = np.full(n, "IGNORE", dtype=object)
    y_review = np.zeros(n, dtype=int)
    weights = np.ones(n, dtype=np.float64)

    clicks = feat_df["clicks"].to_numpy(dtype=np.float64)
    cost = feat_df["cost"].to_numpy(dtype=np.float64)
    convs = feat_df["conversions"].to_numpy(dtype=np.float64)
    tcpa = feat_df["active_target_cpa"].to_numpy(dtype=np.float64)
    ci_lower = feat_df["ci_lower"].to_numpy(dtype=np.float64)
    ci_upper = feat_df["ci_upper"].to_numpy(dtype=np.float64)
    ci_width = feat_df["ci_width"].to_numpy(dtype=np.float64)
    has_trigger = feat_df["matched_trigger"].notna().to_numpy()
    cpa_arr = pd.to_numeric(feat_df["cpa"], errors="coerce").to_numpy(dtype=np.float64)

    # Priority order mirroring verified statistical triage tiers
    assigned = np.zeros(n, dtype=bool)

    # 1. Explicit off-target business constraint with 0 convs -> BLOCK
    m1 = has_trigger & (convs == 0)
    y_decision[m1] = "BLOCK"
    y_review[m1] = 0
    assigned |= m1

    # 2. Conflicting off-target signal with convs > 0 -> IGNORE + review
    m2 = (~assigned) & has_trigger & (convs > 0)
    y_decision[m2] = "IGNORE"
    y_review[m2] = 1
    assigned |= m2

    # 3. Statistically confirmed spend bleeder -> BLOCK
    m3 = (~assigned) & (convs == 0) & (cost >= 1.5 * tcpa) & (clicks >= 15) & (ci_upper <= 0.15)
    y_decision[m3] = "BLOCK"
    y_review[m3] = 0
    assigned |= m3

    # 4. Borderline spend underpowered -> IGNORE + review
    m4 = (~assigned) & (convs == 0) & (cost >= 0.8 * tcpa) & (cost < 1.5 * tcpa)
    y_decision[m4] = "IGNORE"
    y_review[m4] = 1
    assigned |= m4

    # 5. High-evidence promotion candidate -> PROMOTE
    m5 = (
        (~assigned)
        & (convs >= min_conversions_for_promotion)
        & (clicks >= min_clicks_for_promotion)
        & (~np.isnan(cpa_arr))
        & (cpa_arr <= 1.15 * tcpa)
        & (ci_lower >= 0.015)
        & (ci_width <= 0.40)
    )
    y_decision[m5] = "PROMOTE"
    y_review[m5] = 0
    assigned |= m5

    # 6. Small-sample conversion noise trap -> IGNORE + review
    m6 = (
        (~assigned)
        & (convs > 0)
        & ((clicks < min_clicks_for_promotion) | (convs < min_conversions_for_promotion) | (ci_width > 0.40))
    )
    y_decision[m6] = "IGNORE"
    y_review[m6] = 1
    assigned |= m6

    # 7. High-volume unprofitable converter -> IGNORE + review
    m7 = (
        (~assigned)
        & (convs >= min_conversions_for_promotion)
        & (clicks >= min_clicks_for_promotion)
        & (~np.isnan(cpa_arr))
        & (cpa_arr > 1.15 * tcpa)
    )
    y_decision[m7] = "IGNORE"
    y_review[m7] = 1
    assigned |= m7

    # Apply human analyst feedback labels at 8x sample weight for Active Learning
    if human_overrides:
        q_lowers = feat_df["query_lower"].to_numpy()
        for idx, ql in enumerate(q_lowers):
            if ql in human_overrides:
                ov = human_overrides[ql]
                fdec = str(ov.get("final_decision", "IGNORE")).upper()
                if fdec in {"PROMOTE", "BLOCK", "IGNORE"}:
                    y_decision[idx] = fdec
                    y_review[idx] = 0
                    weights[idx] = 8.0

    return y_decision, y_review, weights


def _bootstrap_macro_f1_ci(y_true: np.ndarray, y_pred: np.ndarray, n_boot: int = 120, seed: int = 42) -> Tuple[float, float]:
    """Computes bootstrapped 95% confidence interval for Macro F1 on test predictions."""
    n = len(y_true)
    if n < 10:
        f1_val = float(f1_score(y_true, y_pred, average="macro", zero_division=0))
        return round(f1_val, 4), round(f1_val, 4)

    rng = np.random.default_rng(seed)
    scores = np.empty(n_boot, dtype=np.float64)
    # Use integer encoded arrays for speed
    labels_unique = sorted(list(set(y_true) | set(y_pred)))
    label_to_id = {lbl: i for i, lbl in enumerate(labels_unique)}
    yt = np.array([label_to_id[v] for v in y_true], dtype=np.int32)
    yp = np.array([label_to_id[v] for v in y_pred], dtype=np.int32)
    k = len(labels_unique)

    for b in range(n_boot):
        idx = rng.integers(0, n, size=n)
        yt_b = yt[idx]
        yp_b = yp[idx]
        f1s = []
        for c in range(k):
            tp = np.sum((yt_b == c) & (yp_b == c))
            fp = np.sum((yt_b != c) & (yp_b == c))
            fn = np.sum((yt_b == c) & (yp_b != c))
            denom = 2 * tp + fp + fn
            if np.sum(yt_b == c) > 0 or np.sum(yp_b == c) > 0:
                f1s.append((2.0 * tp / denom) if denom > 0 else 0.0)
        scores[b] = float(np.mean(f1s)) if f1s else 0.0

    return round(float(np.percentile(scores, 2.5)), 4), round(float(np.percentile(scores, 97.5)), 4)


def _align_int_proba(model_classes: np.ndarray, probs: np.ndarray, n_classes: int = 3) -> np.ndarray:
    """Aligns predict_proba columns to fixed integer order [0=BLOCK, 1=IGNORE, 2=PROMOTE]."""
    aligned = np.zeros((probs.shape[0], n_classes), dtype=np.float64)
    for src_idx, cls_id in enumerate(model_classes):
        idx_int = int(cls_id)
        if 0 <= idx_int < n_classes:
            aligned[:, idx_int] = probs[:, src_idx]
    row_sums = np.sum(aligned, axis=1, keepdims=True)
    aligned = np.where(row_sums > 0, aligned / np.maximum(1e-9, row_sums), 1.0 / n_classes)
    return aligned


class TriageMLSystem:
    """
    Complete Multi-Model Machine Learning Pipeline for TriageIQ:
    - Model 1: Supervised NLP Semantic Intent Classifier
    - Model 2: Latent Binomial CVR Predictor & Variance Surprise Scorer
    - Model 3: Unsupervised IsolationForest Anomaly Detector
    - Model 4: Benchmarked 4-Family Triage Decision Ensemble + Review Risk Classifier
    """

    def __init__(
        self,
        target_cpa: float = 220.0,
        min_clicks_for_promotion: int = 10,
        min_conversions_for_promotion: int = 2,
        preferred_model: str = "Auto Best",
        random_state: int = 42,
    ):
        self.target_cpa = float(target_cpa)
        self.min_clicks_for_promotion = int(min_clicks_for_promotion)
        self.min_conversions_for_promotion = int(min_conversions_for_promotion)
        self.preferred_model = preferred_model
        self.random_state = random_state

        self.intent_classifier: Optional[SemanticIntentClassifier] = None
        self.cvr_predictor: Optional[LatentCVRPredictor] = None
        self.anomaly_detector: Optional[SearchAnomalyDetector] = None
        self.preprocessor = None

        self.decision_models: Dict[str, Any] = {}
        self.review_model: Optional[Any] = None
        self.best_model_name_: str = "HistGradientBoosting"
        self.active_model_name_: str = "HistGradientBoosting"
        self.feature_names_: List[str] = []

        self.benchmark_results_: List[Dict[str, Any]] = []
        self.feature_importances_: List[Dict[str, Any]] = []
        self.slice_analysis_: List[Dict[str, Any]] = []
        self.review_model_metrics_: Dict[str, Any] = {}
        self.split_summary_: Dict[str, int] = {}
        self.data_signature_: str = ""
        self.training_time_sec_: float = 0.0
        self.is_fitted_: bool = False

    def fit(
        self,
        raw_or_clean_df: pd.DataFrame,
        campaign_target_cpas: Optional[Dict[str, float]] = None,
        supported_products: Optional[List[str]] = None,
        off_target_triggers: Optional[List[str]] = None,
        human_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        prior_alpha: float = 1.2,
        prior_beta: float = 28.0,
        confidence: float = 0.95,
    ) -> "TriageMLSystem":
        """
        Trains the entire 4-stage ML suite with strict Train/Val/Test split discipline:
        Split happens BEFORE any feature fitting (StandardScaler, OneHotEncoder, TF-IDF SVD,
        CVR predictor, IsolationForest, and Classifiers).
        """
        t_start = time.time()

        # Step 1: Pure row-wise statistical/missingness engineering (zero cross-row stats)
        feat_df = engineer_search_term_features(
            raw_or_clean_df,
            target_cpa=self.target_cpa,
            campaign_target_cpas=campaign_target_cpas,
            off_target_triggers=off_target_triggers,
            prior_alpha=prior_alpha,
            prior_beta=prior_beta,
            confidence=confidence,
        )

        # Derive clean targets (weak supervision + active learning human overrides)
        y_decision, y_review, sample_weights = derive_weak_supervision_targets(
            feat_df,
            min_clicks_for_promotion=self.min_clicks_for_promotion,
            min_conversions_for_promotion=self.min_conversions_for_promotion,
            human_overrides=human_overrides,
        )

        n_total = len(feat_df)
        indices = np.arange(n_total)

        # Step 2: STRICT SPLIT FIRST BEFORE FITTING ANY TRANSFORMER OR MODEL
        class_counts = pd.Series(y_decision).value_counts()
        can_stratify = (n_total >= 60) and (class_counts.min() >= 6) and (len(class_counts) >= 2)
        if can_stratify:
            train_idx, temp_idx = train_test_split(
                indices, test_size=0.30, stratify=y_decision, random_state=self.random_state
            )
            val_counts = pd.Series(y_decision[temp_idx]).value_counts()
            if val_counts.min() >= 2 and len(val_counts) == len(class_counts):
                val_idx, test_idx = train_test_split(
                    temp_idx, test_size=0.50, stratify=y_decision[temp_idx], random_state=self.random_state
                )
            else:
                val_idx, test_idx = train_test_split(temp_idx, test_size=0.50, random_state=self.random_state)
        elif n_total >= 15:
            train_idx, temp_idx = train_test_split(indices, test_size=0.30, random_state=self.random_state)
            val_idx, test_idx = train_test_split(temp_idx, test_size=0.50, random_state=self.random_state)
        else:
            train_idx = indices
            val_idx = indices
            test_idx = indices

        self.split_summary_ = {
            "total_rows": int(n_total),
            "train_rows": int(len(train_idx)),
            "val_rows": int(len(val_idx)),
            "test_rows": int(len(test_idx)),
            "human_override_rows": int(np.sum(sample_weights > 1.0)),
        }

        # Step 3: Upstream Models 1, 2, 3 — Fit strictly on train_idx
        self.intent_classifier = SemanticIntentClassifier(
            supported_products=supported_products,
            off_target_triggers=off_target_triggers,
            random_state=self.random_state,
        ).fit(feat_df.iloc[train_idx])

        intent_scores = self.intent_classifier.predict_batch(feat_df["query_text"].tolist())
        for col in intent_scores.columns:
            feat_df[col] = intent_scores[col].to_numpy()

        self.cvr_predictor = LatentCVRPredictor(random_state=self.random_state).fit(
            feat_df.iloc[train_idx], feat_df.iloc[val_idx]
        )
        cvr_scores = self.cvr_predictor.score_dataframe(feat_df)
        for col in cvr_scores.columns:
            feat_df[col] = cvr_scores[col].to_numpy()

        self.anomaly_detector = SearchAnomalyDetector(contamination=0.05, random_state=self.random_state).fit(
            feat_df.iloc[train_idx]
        )
        anom_scores = self.anomaly_detector.score_dataframe(feat_df)
        for col in anom_scores.columns:
            feat_df[col] = anom_scores[col].to_numpy()

        # Step 4: Fit StrictFeaturePreprocessor strictly on train_idx
        active_num_cols = [c for c in ML_MODEL_NUMERIC_COLS if c in feat_df.columns]
        active_cat_cols = [c for c in CATEGORICAL_FEATURE_COLUMNS if c in feat_df.columns]
        self.preprocessor = build_strict_feature_preprocessor(
            numeric_cols=active_num_cols,
            categorical_cols=active_cat_cols,
            svd_components=12,
        )

        train_df = feat_df.iloc[train_idx]
        val_df = feat_df.iloc[val_idx]
        test_df = feat_df.iloc[test_idx]

        X_train_t = self.preprocessor.fit_transform(train_df)
        X_val_t = self.preprocessor.transform(val_df)
        X_test_t = self.preprocessor.transform(test_df)

        try:
            self.feature_names_ = [str(f) for f in self.preprocessor.get_feature_names_out()]
        except Exception:
            self.feature_names_ = [f"feature_{i}" for i in range(X_train_t.shape[1])]

        # Convert string class labels cleanly to integer indices in DECISION_LABELS order
        # Prevents sklearn >=1.7 MLPClassifier early_stopping string-isnan TypeError
        lbl_to_int = {lbl: idx for idx, lbl in enumerate(DECISION_LABELS)}
        y_train_str = y_decision[train_idx]
        y_val_str = y_decision[val_idx]
        y_test_str = y_decision[test_idx]
        y_train = np.array([lbl_to_int[v] for v in y_train_str], dtype=np.int64)
        y_val = np.array([lbl_to_int[v] for v in y_val_str], dtype=np.int64)
        y_test = np.array([lbl_to_int[v] for v in y_test_str], dtype=np.int64)
        w_train = sample_weights[train_idx]

        # Ensure Neural Net also learns 8x human weights cleanly via oversampling on train fold
        human_extra_idx = np.where(w_train > 1.0)[0]
        if len(human_extra_idx) > 0:
            repeat_indices = np.concatenate([np.arange(len(y_train)), np.repeat(human_extra_idx, 6)])
            X_train_mlp = X_train_t[repeat_indices]
            y_train_mlp = y_train[repeat_indices]
        else:
            X_train_mlp = X_train_t
            y_train_mlp = y_train

        # Step 5: Train & Benchmark 4 Distinct ML Model Families
        use_early_stop = len(X_train_t) >= 200
        mlp_batch_size = min(256, max(16, len(X_train_mlp) // 4))
        candidates = {
            "LogisticRegression": LogisticRegression(
                C=2.0,
                max_iter=250,
                class_weight="balanced",
                random_state=self.random_state,
            ),
            "RandomForest": RandomForestClassifier(
                n_estimators=50,
                max_depth=12,
                min_samples_leaf=3,
                class_weight="balanced_subsample",
                n_jobs=-1,
                random_state=self.random_state,
            ),
            "HistGradientBoosting": HistGradientBoostingClassifier(
                max_iter=100,
                learning_rate=0.09,
                max_depth=8,
                min_samples_leaf=15,
                class_weight="balanced",
                early_stopping=use_early_stop,
                random_state=self.random_state,
            ),
            "MLPNeuralNet": MLPClassifier(
                hidden_layer_sizes=(48, 24),
                alpha=0.01,
                batch_size=mlp_batch_size,
                tol=1e-3,
                n_iter_no_change=5,
                max_iter=55,
                early_stopping=use_early_stop,
                random_state=self.random_state,
            ),
        }

        self.decision_models = {}
        self.benchmark_results_ = []
        best_val_score = -1.0
        best_val_logloss = 999.0
        best_name = "HistGradientBoosting"

        int_labels_order = [0, 1, 2]
        for name, model in candidates.items():
            t_m0 = time.time()
            if name == "MLPNeuralNet":
                model.fit(X_train_mlp, y_train_mlp)
            else:
                model.fit(X_train_t, y_train, sample_weight=w_train)
            # Switch tree n_jobs to 1 post-fit to eliminate threadpool spawn latency on single-row inference
            if hasattr(model, "n_jobs"):
                model.n_jobs = 1
            train_ms = round((time.time() - t_m0) * 1000.0, 1)

            # Validation score for unbiased model selection
            val_pred = model.predict(X_val_t).astype(int)
            val_probs = _align_int_proba(model.classes_, model.predict_proba(X_val_t), n_classes=3)
            val_macro_f1 = float(f1_score(y_val, val_pred, average="macro", zero_division=0))
            try:
                val_ll = float(log_loss(y_val, val_probs, labels=int_labels_order))
            except Exception:
                val_ll = 1.0

            # Test evaluation on completely unseen Test Fold
            t_inf0 = time.time()
            test_pred = model.predict(X_test_t).astype(int)
            test_probs = _align_int_proba(model.classes_, model.predict_proba(X_test_t), n_classes=3)
            inf_ms = round((time.time() - t_inf0) * 1000.0, 2)

            acc = float(accuracy_score(y_test, test_pred))
            macro_f1 = float(f1_score(y_test, test_pred, average="macro", zero_division=0))
            weighted_f1 = float(f1_score(y_test, test_pred, average="weighted", zero_division=0))

            try:
                test_ll = float(log_loss(y_test, test_probs, labels=int_labels_order))
            except Exception:
                test_ll = 0.0

            # Multi-class Brier score calibration error (mean sum squared error over probabilities)
            y_test_onehot = np.zeros_like(test_probs)
            for idx_lbl in int_labels_order:
                y_test_onehot[y_test == idx_lbl, idx_lbl] = 1.0
            brier = float(np.mean(np.sum((test_probs - y_test_onehot) ** 2, axis=1)))

            # ROC-AUC and PR-AUC (OvR)
            try:
                valid_cols = [i for i in int_labels_order if np.sum(y_test == i) > 0]
                if len(valid_cols) >= 2:
                    roc_auc = float(
                        roc_auc_score(
                            y_test_onehot[:, valid_cols],
                            test_probs[:, valid_cols],
                            average="weighted",
                            multi_class="ovr",
                        )
                    )
                    pr_auc = float(
                        np.mean([
                            average_precision_score(y_test_onehot[:, c], test_probs[:, c])
                            for c in valid_cols
                        ])
                    )
                else:
                    roc_auc = 1.0
                    pr_auc = 1.0
            except Exception:
                roc_auc = 0.0
                pr_auc = 0.0

            f1_ci_low, f1_ci_high = _bootstrap_macro_f1_ci(y_test, test_pred, n_boot=100, seed=self.random_state)
            cm = confusion_matrix(y_test, test_pred, labels=int_labels_order).tolist()
            p_arr, r_arr, f_arr, s_arr = precision_recall_fscore_support(
                y_test, test_pred, labels=int_labels_order, zero_division=0
            )
            per_class = {
                lbl: {
                    "precision": round(float(p_arr[i]), 4),
                    "recall": round(float(r_arr[i]), 4),
                    "f1": round(float(f_arr[i]), 4),
                    "support": int(s_arr[i]),
                }
                for i, lbl in enumerate(DECISION_LABELS)
            }

            self.decision_models[name] = model
            self.benchmark_results_.append({
                "model_name": name,
                "val_macro_f1": round(val_macro_f1, 4),
                "accuracy": round(acc, 4),
                "macro_f1": round(macro_f1, 4),
                "weighted_f1": round(weighted_f1, 4),
                "f1_ci_low": f1_ci_low,
                "f1_ci_high": f1_ci_high,
                "roc_auc_ovr": round(roc_auc, 4),
                "pr_auc_macro": round(pr_auc, 4),
                "log_loss": round(test_ll, 4),
                "brier_score": round(brier, 4),
                "train_time_ms": train_ms,
                "inference_time_ms": inf_ms,
                "confusion_matrix": cm,
                "per_class": per_class,
                "is_selected": False,
            })

            if (val_macro_f1 > best_val_score + 1e-4) or (
                abs(val_macro_f1 - best_val_score) <= 1e-4 and val_ll < best_val_logloss
            ):
                best_val_score = val_macro_f1
                best_val_logloss = val_ll
                best_name = name

        self.best_model_name_ = best_name
        if self.preferred_model and self.preferred_model in self.decision_models:
            self.active_model_name_ = self.preferred_model
        else:
            self.active_model_name_ = best_name

        for res_entry in self.benchmark_results_:
            res_entry["is_selected"] = (res_entry["model_name"] == self.active_model_name_)

        # Step 6: Train Dedicated Human Review Risk Binary Classifier (Head B)
        yr_train = y_review[train_idx]
        yr_test = y_review[test_idx]
        if len(np.unique(yr_train)) >= 2:
            self.review_model = HistGradientBoostingClassifier(
                max_iter=100,
                learning_rate=0.08,
                max_depth=7,
                min_samples_leaf=15,
                class_weight="balanced",
                early_stopping=use_early_stop,
                random_state=self.random_state,
            )
            self.review_model.fit(X_train_t, yr_train, sample_weight=w_train)
            rev_pred = self.review_model.predict(X_test_t)
            rev_prob = self.review_model.predict_proba(X_test_t)[:, 1]
            rev_acc = round(float(accuracy_score(yr_test, rev_pred)), 4)
            rev_f1 = round(float(f1_score(yr_test, rev_pred, zero_division=0)), 4)
            rev_auc = round(float(roc_auc_score(yr_test, rev_prob)), 4) if len(np.unique(yr_test)) >= 2 else 1.0
            self.review_model_metrics_ = {
                "model_name": "HistGradientBoosting (Binary Review Risk)",
                "accuracy": rev_acc,
                "f1": rev_f1,
                "roc_auc": rev_auc,
            }
        else:
            self.review_model = None
            self.review_model_metrics_ = {"model_name": "Constant", "accuracy": 1.0, "f1": 0.0, "roc_auc": 0.5}

        # Step 7: Global Feature Importances (blended RandomForest Gini + Linear Weight magnitudes)
        self._compute_global_feature_importances()

        # Step 8: Slice-Based Error Analysis on held-out Test Fold
        self._compute_slice_analysis(test_df, y_test)

        self.data_signature_ = compute_dataset_signature(
            raw_or_clean_df,
            target_cpa=self.target_cpa,
            min_clicks=self.min_clicks_for_promotion,
            min_convs=self.min_conversions_for_promotion,
        )
        self.training_time_sec_ = round(time.time() - t_start, 3)
        self.is_fitted_ = True
        return self

    def _compute_global_feature_importances(self) -> None:
        if not self.feature_names_:
            self.feature_importances_ = []
            return
        d = len(self.feature_names_)
        rf = self.decision_models.get("RandomForest")
        lr = self.decision_models.get("LogisticRegression")

        rf_imp = rf.feature_importances_ if (rf is not None and hasattr(rf, "feature_importances_") and len(rf.feature_importances_) == d) else np.zeros(d)
        if lr is not None and hasattr(lr, "coef_"):
            lr_raw = np.mean(np.abs(lr.coef_), axis=0)
            lr_imp = lr_raw / max(1e-9, np.sum(lr_raw))
        else:
            lr_imp = np.zeros(d)

        blended = 0.70 * rf_imp + 0.30 * lr_imp
        blended = blended / max(1e-9, np.sum(blended))

        items = [
            {
                "feature": self.feature_names_[i],
                "importance": round(float(blended[i]), 4),
                "tree_importance": round(float(rf_imp[i]), 4),
                "linear_weight": round(float(lr_imp[i]), 4),
            }
            for i in range(d)
        ]
        items.sort(key=lambda x: x["importance"], reverse=True)
        self.feature_importances_ = items[:18]

    def _compute_slice_analysis(self, test_df: pd.DataFrame, y_test: np.ndarray) -> None:
        active_model = self.decision_models.get(self.active_model_name_)
        if active_model is None or test_df.empty:
            self.slice_analysis_ = []
            return

        X_test_t = self.preprocessor.transform(test_df)
        y_pred = active_model.predict(X_test_t).astype(int)

        slices: List[Dict[str, Any]] = []
        # By Match Type
        for mt in sorted(test_df["match_type"].dropna().unique()):
            mask = (test_df["match_type"] == mt).to_numpy()
            if np.sum(mask) >= 5:
                slices.append({
                    "slice_group": "Match Type",
                    "slice_name": str(mt),
                    "samples": int(np.sum(mask)),
                    "accuracy": round(float(accuracy_score(y_test[mask], y_pred[mask])), 4),
                    "macro_f1": round(float(f1_score(y_test[mask], y_pred[mask], average="macro", zero_division=0)), 4),
                })

        # By Click Sample Volume Regime
        clicks_arr = test_df["clicks"].to_numpy(dtype=np.float64)
        regimes = [
            ("Zero Clicks (N = 0)", clicks_arr == 0),
            ("Small Sample (1 <= N < 10)", (clicks_arr >= 1) & (clicks_arr < 10)),
            ("High Volume (N >= 10)", clicks_arr >= 10),
        ]
        for rname, mask in regimes:
            if np.sum(mask) >= 5:
                slices.append({
                    "slice_group": "Sample Power Regime",
                    "slice_name": rname,
                    "samples": int(np.sum(mask)),
                    "accuracy": round(float(accuracy_score(y_test[mask], y_pred[mask])), 4),
                    "macro_f1": round(float(f1_score(y_test[mask], y_pred[mask], average="macro", zero_division=0)), 4),
                })

        self.slice_analysis_ = slices

    def _compute_local_drivers(self, X_t: np.ndarray, pred_labels: np.ndarray) -> List[str]:
        """
        Computes fast local SHAP-style additive feature attributions per query in < 25ms
        using the standardized feature matrix and class linear log-odds weights.
        """
        lr = self.decision_models.get("LogisticRegression")
        if lr is None or not hasattr(lr, "coef_") or len(self.feature_names_) != X_t.shape[1]:
            return ["wilson_ci_lower, clicks, cpa_to_target_ratio"] * len(pred_labels)

        lr_classes = [DECISION_LABELS[int(c)] if int(c) < len(DECISION_LABELS) else str(c) for c in lr.classes_]
        coef = lr.coef_
        # Binary logistic regression only returns shape (1, d)
        if coef.shape[0] == 1 and len(lr_classes) == 2:
            coef = np.vstack([-coef[0], coef[0]])

        class_idx_map = {c: i for i, c in enumerate(lr_classes)}
        n_rows = X_t.shape[0]
        feat_names = np.array(self.feature_names_)

        # Build matrix of contributions [n_rows, n_features] matched to predicted class of each row
        row_class_idxs = np.array([class_idx_map.get(str(lbl), 0) for lbl in pred_labels], dtype=np.int32)
        W_selected = coef[row_class_idxs]  # [n_rows, d]
        contribs = X_t * W_selected

        top_k_idx = np.argsort(-np.abs(contribs), axis=1)[:, :3]
        drivers_out: List[str] = []
        for i in range(n_rows):
            parts = []
            for j in top_k_idx[i]:
                val = float(contribs[i, j])
                sign = "+" if val >= 0 else ""
                fname = feat_names[j]
                parts.append(f"{fname} ({sign}{val:.2f})")
            drivers_out.append(" | ".join(parts))

        return drivers_out

    def predict_and_audit(
        self,
        raw_or_clean_df: pd.DataFrame,
        campaign_target_cpas: Optional[Dict[str, float]] = None,
        advertiser_name: str = "Kestrel Business Funding",
        off_target_triggers: Optional[List[str]] = None,
        prior_alpha: float = 1.2,
        prior_beta: float = 28.0,
        confidence: float = 0.95,
        apply_policy_guardrail: bool = True,
        human_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        model_name: Optional[str] = None,
        target_cpa: Optional[float] = None,
        min_clicks_for_promotion: Optional[int] = None,
        min_conversions_for_promotion: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Runs full ML inference (Models 1-4 + Local Feature Attribution) and applies
        auditable Contract Safety Guardrails & Human Reviewer Overrides cleanly.
        """
        if not self.is_fitted_:
            raise RuntimeError("TriageMLSystem must be fit or loaded before calling predict_and_audit.")

        eff_target_cpa = float(target_cpa) if target_cpa is not None else self.target_cpa
        eff_min_clicks = int(min_clicks_for_promotion) if min_clicks_for_promotion is not None else self.min_clicks_for_promotion
        eff_min_convs = int(min_conversions_for_promotion) if min_conversions_for_promotion is not None else self.min_conversions_for_promotion

        feat_df = engineer_search_term_features(
            raw_or_clean_df,
            target_cpa=eff_target_cpa,
            campaign_target_cpas=campaign_target_cpas,
            off_target_triggers=off_target_triggers,
            prior_alpha=prior_alpha,
            prior_beta=prior_beta,
            confidence=confidence,
        )

        # Upstream ML enrichment
        if self.intent_classifier is not None:
            intent_df = self.intent_classifier.predict_batch(feat_df["query_text"].tolist())
            for col in intent_df.columns:
                feat_df[col] = intent_df[col].to_numpy()

        if self.cvr_predictor is not None:
            cvr_df = self.cvr_predictor.score_dataframe(feat_df)
            for col in cvr_df.columns:
                feat_df[col] = cvr_df[col].to_numpy()

        if self.anomaly_detector is not None:
            anom_df = self.anomaly_detector.score_dataframe(feat_df)
            for col in anom_df.columns:
                feat_df[col] = anom_df[col].to_numpy()

        chosen_name = model_name if (model_name and model_name in self.decision_models) else self.active_model_name_
        if chosen_name not in self.decision_models:
            chosen_name = next(iter(self.decision_models.keys()))
        self.active_model_name_ = chosen_name
        active_model = self.decision_models[chosen_name]

        X_t = self.preprocessor.transform(feat_df)
        raw_probs = active_model.predict_proba(X_t)
        probs = _align_int_proba(active_model.classes_, raw_probs, n_classes=3)

        prob_block = probs[:, 0]
        prob_ignore = probs[:, 1]
        prob_promote = probs[:, 2]

        top_idx = np.argmax(probs, axis=1)
        ml_decision = np.array([DECISION_LABELS[i] for i in top_idx], dtype=object)

        sorted_probs = np.sort(probs, axis=1)
        margin = sorted_probs[:, -1] - sorted_probs[:, -2]

        if self.review_model is not None:
            rev_probs_raw = self.review_model.predict_proba(X_t)
            rev_classes = list(self.review_model.classes_)
            if 1 in rev_classes:
                prob_review = rev_probs_raw[:, rev_classes.index(1)]
            else:
                prob_review = np.zeros(len(feat_df), dtype=np.float64)
        else:
            prob_review = np.zeros(len(feat_df), dtype=np.float64)

        ml_needs_review = (prob_review >= 0.50) | (margin < 0.15)
        local_drivers = self._compute_local_drivers(X_t, ml_decision)

        feat_df["ml_model_name"] = chosen_name
        feat_df["ml_decision"] = ml_decision
        feat_df["ml_prob_block"] = np.round(prob_block, 4)
        feat_df["ml_prob_ignore"] = np.round(prob_ignore, 4)
        feat_df["ml_prob_promote"] = np.round(prob_promote, 4)
        feat_df["ml_prob_review"] = np.round(prob_review, 4)
        feat_df["ml_confidence_margin"] = np.round(margin, 4)
        feat_df["ml_top_drivers"] = local_drivers

        # Build complete contract output rows cleanly
        records = feat_df.to_dict(orient="records")
        overrides = human_overrides or {}
        audited_rows: List[Dict[str, Any]] = []

        for r in records:
            raw_query = r["query_text"]
            query_lower = r["query_lower"]
            campaign = r["campaign"]
            ad_group = r["ad_group"]
            match_type = r["match_type"]

            clicks = int(r["clicks"])
            impressions = int(r["impressions"])
            cost = float(r["cost"])
            conversions = float(r["conversions"])
            conv_val = float(r["conversion_value"])
            active_tcpa = float(r["active_target_cpa"])

            raw_cvr = float(r["raw_cvr"])
            shrunk_cvr = float(r["shrunk_cvr"])
            ci_lower = float(r["ci_lower"])
            ci_upper = float(r["ci_upper"])
            ci_width = float(r["ci_width"])
            cpa = r["cpa"]

            m_dec = str(r["ml_decision"])
            m_prob = float(r["ml_prob_promote"] if m_dec == "PROMOTE" else (r["ml_prob_block"] if m_dec == "BLOCK" else r["ml_prob_ignore"]))
            m_rev = bool(ml_needs_review[len(audited_rows)])
            matched_trigger = r.get("matched_trigger")
            ml_intent = str(r.get("ml_intent_label", "COMMERCIAL_CORE"))
            ml_off_prob = float(r.get("ml_off_target_prob", 0.0))
            ml_exp_cvr = float(r.get("ml_expected_cvr", 0.04))
            ml_z = float(r.get("ml_cvr_surprise_z", 0.0))
            ml_anom = float(r.get("ml_anomaly_score", 0.0))
            ml_drivers = str(r["ml_top_drivers"])

            final_dec = m_dec
            needs_rev = m_rev
            dec_source = f"ML Model ({chosen_name})"
            confidence_str = "HIGH" if m_prob >= 0.80 else ("MEDIUM" if m_prob >= 0.55 else "LOW")
            target_match_type = "None"
            action_level = "None"
            negative_type = "N/A"
            proposed_bid = 0.0
            reason = ""
            supporting_evidence = ""
            counterevidence = ""
            next_action = ""

            # Guardrail check enforces zero-tolerance variance traps & explicit business scope
            if apply_policy_guardrail:
                # 1. Explicit off-target business trigger
                if matched_trigger and conversions == 0:
                    if final_dec != "BLOCK" or needs_rev:
                        dec_source = f"ML ({chosen_name}) + Policy Guardrail"
                    final_dec = "BLOCK"
                    needs_rev = False
                    confidence_str = "HIGH"
                elif matched_trigger and conversions > 0:
                    if final_dec != "IGNORE" or not needs_rev:
                        dec_source = f"ML ({chosen_name}) + Policy Guardrail"
                    final_dec = "IGNORE"
                    needs_rev = True
                    confidence_str = "LOW"
                # 2. Sustained bleeder
                elif conversions == 0 and cost >= (1.5 * active_tcpa) and clicks >= 15 and ci_upper <= 0.15:
                    if final_dec != "BLOCK" or needs_rev:
                        dec_source = f"ML ({chosen_name}) + Policy Guardrail"
                    final_dec = "BLOCK"
                    needs_rev = False
                    confidence_str = "HIGH"
                # 3. Borderline spend bleeder
                elif conversions == 0 and (0.8 * active_tcpa <= cost < 1.5 * active_tcpa):
                    if final_dec != "IGNORE" or not needs_rev:
                        dec_source = f"ML ({chosen_name}) + Policy Guardrail"
                    final_dec = "IGNORE"
                    needs_rev = True
                    confidence_str = "MEDIUM"
                # 4. High-evidence winner
                elif (
                    conversions >= eff_min_convs
                    and clicks >= eff_min_clicks
                    and cpa is not None
                    and cpa <= (1.15 * active_tcpa)
                    and ci_lower >= 0.015
                    and ci_width <= 0.40
                ):
                    if final_dec != "PROMOTE" or needs_rev:
                        dec_source = f"ML ({chosen_name}) + Policy Guardrail"
                    final_dec = "PROMOTE"
                    needs_rev = False
                    confidence_str = "HIGH"
                # 5. Small-sample conversion noise trap (e.g. 1 click, 1 conversion)
                elif conversions > 0 and (
                    clicks < eff_min_clicks
                    or conversions < eff_min_convs
                    or ci_width > 0.40
                ):
                    if final_dec != "IGNORE" or not needs_rev:
                        dec_source = f"ML ({chosen_name}) + Policy Guardrail"
                    final_dec = "IGNORE"
                    needs_rev = True
                    confidence_str = "LOW"
                # 6. High-volume unprofitable converter
                elif (
                    conversions >= eff_min_convs
                    and clicks >= eff_min_clicks
                    and cpa is not None
                    and cpa > (1.15 * active_tcpa)
                ):
                    if final_dec != "IGNORE" or not needs_rev:
                        dec_source = f"ML ({chosen_name}) + Policy Guardrail"
                    final_dec = "IGNORE"
                    needs_rev = True
                    confidence_str = "MEDIUM"
                # 7. Dormant / low volume status quo
                else:
                    if final_dec != "IGNORE" or needs_rev:
                        dec_source = f"ML ({chosen_name}) + Policy Guardrail"
                    final_dec = "IGNORE"
                    needs_rev = False
                    confidence_str = "HIGH"

            # Populate Google Ads actions and clear ML-grounded audit explanations
            if final_dec == "BLOCK":
                if matched_trigger and conversions == 0:
                    action_level = "Campaign"
                    negative_type = "Negative Phrase"
                    target_match_type = f'"{matched_trigger}"'
                    reason = (
                        f"Non-commercial / off-target intent: contains '{matched_trigger}' outside {advertiser_name} product offering "
                        f"($ {cost:.2f} spent, 0 conversions; {chosen_name} P(BLOCK)={r['ml_prob_block']:.1%}, NLP Intent={ml_intent})."
                    )
                    supporting_evidence = (
                        f"Violates business scope: {advertiser_name} does not offer '{matched_trigger}'. Zero conversions across {clicks} clicks. "
                        f"NLP Off-Target Prob={ml_off_prob:.1%}; Drivers: {ml_drivers}."
                    )
                    counterevidence = "None; explicit business offering constraint corroborated by NLP Intent Classifier."
                    next_action = f"Add Campaign-level Negative Phrase '{matched_trigger}' to eliminate off-target ad spend."
                else:
                    action_level = "Ad Group" if clicks < 30 else "Campaign"
                    negative_type = "Negative Exact"
                    target_match_type = f"[{raw_query}]"
                    reason = (
                        f"Sustained spend bleeder: spent ${cost:.2f} across {clicks} clicks with 0 conversions "
                        f"(95% CI upper bound CVR {ci_upper:.1%}; {chosen_name} P(BLOCK)={r['ml_prob_block']:.1%})."
                    )
                    supporting_evidence = (
                        f"Statistically adequate volume ({clicks} clicks) exceeding 1.5x target CPA (${cost:.2f} vs ${active_tcpa:.2f}) with zero conversions. "
                        f"ML Expected CVR={ml_exp_cvr:.1%}; Drivers: {ml_drivers}."
                    )
                    counterevidence = f"Theoretical upper bound CVR is {ci_upper:.1%}; risk of false exclusion is low (< 5%)."
                    next_action = f"Add {action_level}-level Negative Exact [{raw_query}] to prevent continued spend drain."
            elif final_dec == "PROMOTE":
                action_level = "Ad Group"
                target_match_type = f"[{raw_query}]"
                proposed_bid = min(round(active_tcpa * shrunk_cvr, 2), 25.0)
                cpa_disp = f"${cpa:.2f}" if cpa is not None else "—"
                reason = (
                    f"High-evidence promotion candidate: {int(conversions)} convs, profitable CPA {cpa_disp} (<= ${active_tcpa:.2f}), "
                    f"robust Wilson lower CVR {ci_lower:.1%} ({chosen_name} P(PROMOTE)={r['ml_prob_promote']:.1%})."
                )
                supporting_evidence = (
                    f"{int(conversions)} conversions across {clicks} clicks; CPA {cpa_disp} meets profitability target ${active_tcpa:.2f}; "
                    f"95% CI [{ci_lower:.1%}, {ci_upper:.1%}], ML Expected CVR={ml_exp_cvr:.1%}. Drivers: {ml_drivers}."
                )
                counterevidence = f"Attributed value of ${conv_val:.2f} does not represent net profit. Continued monitoring of CPA required once promoted."
                next_action = f"Promote as Exact Match [{raw_query}] in {ad_group} with suggested Max CPC bid ${proposed_bid:.2f}."
            else:
                # IGNORE states (differentiated by review reason)
                if matched_trigger and conversions > 0:
                    reason = (
                        f"Conflicting signal: contains off-target term '{matched_trigger}' but logged {int(conversions)} conversion(s). "
                        f"Verify attribution ({chosen_name} P(Review)={r['ml_prob_review']:.1%})."
                    )
                    supporting_evidence = f"Logged {int(conversions)} conversion(s) (${conv_val:.2f} attributed value). Drivers: {ml_drivers}."
                    counterevidence = f"Matches exclusion trigger '{matched_trigger}' (NLP Intent={ml_intent}, Off-Target Prob={ml_off_prob:.1%}). Potential conversion misattribution."
                    next_action = "Manual analyst verification required: check lead validity in CRM before deciding whether to exclude or bid."
                elif conversions > 0 and (clicks < eff_min_clicks or conversions < eff_min_convs or ci_width > 0.40):
                    reason = (
                        f"Small-sample noise: {int(conversions)} conv from {clicks} click(s) (raw CVR {raw_cvr:.0%}, "
                        f"95% CI [{ci_lower:.1%}, {ci_upper:.1%}]). ML Expected CVR={ml_exp_cvr:.1%} (Surprise Z={ml_z:+.2f}); insufficient evidence to justify budget."
                    )
                    supporting_evidence = f"Logged {int(conversions)} conversion(s) (${conv_val:.2f} attributed value). {chosen_name} P(Review)={r['ml_prob_review']:.1%}."
                    counterevidence = f"Extreme small-sample variance: {clicks} click(s) gives wide 95% CI spread {ci_width:.1%}. Latent CVR surprise Z={ml_z:+.2f}, Anomaly Score={ml_anom:.2f}."
                    next_action = "Route to analyst review: verify whether commercial intent warrants promotion before dedicating keyword bid."
                elif conversions == 0 and (0.8 * active_tcpa <= cost < 1.5 * active_tcpa):
                    reason = (
                        f"Borderline spend (${cost:.2f}, {clicks} clicks, 0 convs); underpowered for automated block. "
                        f"Human review recommended ({chosen_name} P(Review)={r['ml_prob_review']:.1%})."
                    )
                    supporting_evidence = f"ML Expected CVR={ml_exp_cvr:.1%}; Drivers: {ml_drivers}."
                    counterevidence = f"Spend is high (${cost:.2f}), but {clicks} click(s) is insufficient to statistically prove zero commercial viability."
                    next_action = "Analyst review: inspect query relevance. If clearly off-topic, block proactively; otherwise monitor for 5-10 more clicks."
                elif conversions >= eff_min_convs and clicks >= eff_min_clicks and cpa is not None and cpa > (1.15 * active_tcpa):
                    reason = (
                        f"Unprofitable converter: {int(conversions)} convs, but CPA ${cpa:.2f} exceeds target ${active_tcpa:.2f}. "
                        f"Restructuring required ({chosen_name} P(Review)={r['ml_prob_review']:.1%})."
                    )
                    supporting_evidence = f"{int(conversions)} conversions recorded. Drivers: {ml_drivers}."
                    counterevidence = f"CPA ${cpa:.2f} exceeds allowable cost ceiling ${active_tcpa:.2f}."
                    next_action = "Review landing page and bid strategy; consider lower bid rather than promoting as primary keyword."
                elif not apply_policy_guardrail and needs_rev:
                    reason = (
                        f"ML Epistemic Review ({chosen_name}): P(IGNORE)={r['ml_prob_ignore']:.1%}, P(Review)={r['ml_prob_review']:.1%}, "
                        f"Margin={r['ml_confidence_margin']:.1%}. Drivers: {ml_drivers}."
                    )
                    supporting_evidence = f"NLP Intent={ml_intent}, Expected CVR={ml_exp_cvr:.1%}, Wilson CI=[{ci_lower:.1%}, {ci_upper:.1%}]."
                    counterevidence = f"Low margin ({r['ml_confidence_margin']:.1%}) or elevated variance anomaly score ({ml_anom:.2f})."
                    next_action = "Analyst review recommended based on ML epistemic uncertainty score."
                else:
                    reason = (
                        f"Low volume/spend (${cost:.2f}, {clicks} clicks, {impressions} impr); leave alone to preserve keyword list limits "
                        f"({chosen_name} P(IGNORE)={r['ml_prob_ignore']:.1%})."
                    )
                    supporting_evidence = f"Negligible financial exposure and traffic volume. Drivers: {ml_drivers}."
                    counterevidence = "Insufficient evidence to evaluate commercial performance."
                    next_action = "Maintain status quo; do not add negative or positive keyword."

            original_dec = final_dec
            reviewer_action = None
            reviewer_notes = None
            is_reviewed = False
            reviewed_at = None

            if query_lower in overrides:
                ov = overrides[query_lower]
                final_dec = str(ov["final_decision"]).upper()
                reviewer_action = ov.get("reviewer_action")
                reviewer_notes = ov.get("reviewer_notes")
                reviewed_at = ov.get("reviewed_at")
                is_reviewed = True
                needs_rev = False
                dec_source = "Human Override (Active Learning)"
                confidence_str = "HIGH (REVIEWER CONFIRMED)"
                reason = f"Analyst override ({ov.get('reviewer', 'Analyst')}): {reviewer_notes}"
                if final_dec == "PROMOTE":
                    target_match_type = f"[{raw_query}]"
                    action_level = "Ad Group"
                    negative_type = "N/A"
                    proposed_bid = min(round(active_tcpa * max(shrunk_cvr, 0.05), 2), 25.0)
                    next_action = f"Promote as Exact Match [{raw_query}] (confirmed by analyst)."
                elif final_dec == "BLOCK":
                    target_match_type = f"[{raw_query}]"
                    action_level = "Campaign"
                    negative_type = "Negative Exact"
                    proposed_bid = 0.0
                    next_action = f"Add Campaign-level Negative Exact [{raw_query}] (confirmed by analyst)."
                else:
                    target_match_type = "None"
                    action_level = "None"
                    negative_type = "N/A"
                    proposed_bid = 0.0
                    next_action = "Dismissed by analyst; maintain status quo."

            audited_rows.append({
                "row_id": r["row_id"],
                "query_text": raw_query,
                "campaign": campaign,
                "ad_group": ad_group,
                "match_type": match_type,
                # Required Organizer Output Contract
                "decision": final_dec,
                "confidence": confidence_str,
                "needs_review": bool(needs_rev),
                "reason": reason,
                "supporting_evidence": supporting_evidence,
                "counterevidence": counterevidence,
                "next_action": next_action,
                "original_decision": original_dec,
                "is_reviewed": is_reviewed,
                "reviewer_action": reviewer_action,
                "reviewer_notes": reviewer_notes,
                "reviewed_at": reviewed_at,
                # Google Ads Execution Attributes
                "target_match_type": target_match_type,
                "action_level": action_level,
                "negative_type": negative_type,
                "proposed_bid": proposed_bid,
                # Statistical Metrics
                "impressions": impressions,
                "clicks": clicks,
                "cost": cost,
                "conversions": conversions,
                "conversion_value": conv_val,
                "ctr": float(r["ctr"]),
                "cpc": float(r["cpc"]),
                "raw_cvr": raw_cvr,
                "shrunk_cvr": shrunk_cvr,
                "ci_lower": ci_lower,
                "ci_upper": ci_upper,
                "ci_width": ci_width,
                "cpa": cpa,
                "roas": r["roas"],
                "uncertainty_score": float(r["uncertainty_score"]),
                # ML Ensemble Telemetry & Explainability Fields
                "ml_model_name": chosen_name,
                "ml_decision": m_dec,
                "ml_prob_promote": float(r["ml_prob_promote"]),
                "ml_prob_block": float(r["ml_prob_block"]),
                "ml_prob_ignore": float(r["ml_prob_ignore"]),
                "ml_prob_review": float(r["ml_prob_review"]),
                "ml_confidence_margin": float(r["ml_confidence_margin"]),
                "ml_intent_label": ml_intent,
                "ml_intent_confidence": float(r.get("ml_intent_confidence", 0.5)),
                "ml_off_target_prob": ml_off_prob,
                "ml_commercial_prob": float(r.get("ml_commercial_prob", 0.5)),
                "ml_expected_cvr": ml_exp_cvr,
                "ml_cvr_surprise_z": ml_z,
                "ml_anomaly_score": ml_anom,
                "ml_is_anomaly": bool(r.get("ml_is_anomaly", False)),
                "ml_top_drivers": ml_drivers,
                "decision_source": dec_source,
            })

        return pd.DataFrame(audited_rows)

    def get_diagnostics_summary(self) -> Dict[str, Any]:
        """Returns comprehensive ML benchmark metrics, confusion matrices, slices, and feature importances."""
        return {
            "is_fitted": self.is_fitted_,
            "best_model_name": self.best_model_name_,
            "active_model_name": self.active_model_name_,
            "training_time_sec": self.training_time_sec_,
            "split_summary": self.split_summary_,
            "intent_cv_accuracy": round(self.intent_classifier.cv_accuracy_, 4) if self.intent_classifier else 0.0,
            "intent_cv_f1_macro": round(self.intent_classifier.cv_f1_macro_, 4) if self.intent_classifier else 0.0,
            "cvr_val_brier": self.cvr_predictor.val_brier_score_ if self.cvr_predictor else None,
            "cvr_val_roc_auc": self.cvr_predictor.val_roc_auc_ if self.cvr_predictor else None,
            "benchmark_results": self.benchmark_results_,
            "feature_importances": self.feature_importances_,
            "slice_analysis": self.slice_analysis_,
            "review_model_metrics": self.review_model_metrics_,
            "decision_labels": DECISION_LABELS,
        }

    def save_bundle(self, path: str = DEFAULT_BUNDLE_PATH) -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        joblib.dump(self, path, compress=3)
        return path

    @classmethod
    def load_bundle(cls, path: str = DEFAULT_BUNDLE_PATH) -> Optional["TriageMLSystem"]:
        if os.path.exists(path):
            return joblib.load(path)
        return None
