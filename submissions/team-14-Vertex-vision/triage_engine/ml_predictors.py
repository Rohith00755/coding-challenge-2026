"""
Latent Conversion Rate Predictor & Unsupervised Anomaly Detector for TriageIQ (Models 2 & 3).

- Model 2 (LatentCVRPredictor): Binomial Logistic Regression weighted by click volume,
  predicting true expected conversion probability purely from observable query text,
  campaign metadata, CTR, CPC, and NLP intent — with zero target leakage.
  Computes standardized CVR Surprise Z-Scores to catch small-sample variance traps.

- Model 3 (SearchAnomalyDetector): Isolation Forest trained strictly on the training
  distribution to detect anomalous click/cost/CVR patterns, spend bleed spikes, and traps.
"""

import numpy as np
import pandas as pd
from typing import List, Optional, Dict, Any
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import IsolationForest
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from .ml_features import TextSVDTransformer


CVR_NUMERIC_COLS: List[str] = [
    "log1p_impressions",
    "log1p_clicks",
    "ctr",
    "cpc",
    "ml_off_target_prob",
    "ml_commercial_prob",
    "query_word_count",
    "has_question_prefix",
    "has_commercial_modifier",
    "has_tool_modifier",
]
CVR_CAT_COLS: List[str] = ["match_type", "campaign"]

ANOMALY_COLS: List[str] = [
    "log1p_impressions",
    "log1p_clicks",
    "log1p_cost",
    "log1p_conversions",
    "ctr",
    "cpc",
    "raw_cvr",
    "spend_to_target_ratio",
    "ml_cvr_surprise_z",
    "ml_off_target_prob",
]


class LatentCVRPredictor:
    """
    Model 2: Predicts expected conversion probability E[CVR | X] using observable features
    and computes Binomial Surprise Z-scores against observed sample conversion rate.
    """

    def __init__(self, baseline_prior: float = 0.045, random_state: int = 42):
        self.baseline_prior = float(baseline_prior)
        self.random_state = random_state
        self.pipeline: Optional[Pipeline] = None
        self.val_brier_score_: Optional[float] = None
        self.val_roc_auc_: Optional[float] = None
        self.is_fitted_: bool = False

    def fit(self, train_df: pd.DataFrame, val_df: Optional[pd.DataFrame] = None) -> "LatentCVRPredictor":
        clicks = pd.to_numeric(train_df["clicks"], errors="coerce").fillna(0.0).to_numpy()
        convs = pd.to_numeric(train_df["conversions"], errors="coerce").fillna(0.0).to_numpy()

        clicked_mask = clicks > 0
        if np.sum(clicked_mask) < 20:
            self.baseline_prior = float(np.clip(np.sum(convs) / max(1.0, np.sum(clicks)), 0.01, 0.25))
            self.is_fitted_ = False
            return self

        sub_train = train_df.loc[clicked_mask].copy()
        y_train = (convs[clicked_mask] > 0).astype(int)
        if len(np.unique(y_train)) < 2:
            self.baseline_prior = float(np.clip(np.sum(convs) / max(1.0, np.sum(clicks)), 0.01, 0.25))
            self.is_fitted_ = False
            return self

        self.baseline_prior = float(np.clip(np.sum(convs) / max(1.0, np.sum(clicks)), 0.01, 0.35))
        sample_weights = np.clip(clicks[clicked_mask], 1.0, 150.0)

        preprocessor = ColumnTransformer(
            transformers=[
                (
                    "num",
                    Pipeline([("imp", SimpleImputer(strategy="median")), ("sc", StandardScaler())]),
                    [c for c in CVR_NUMERIC_COLS if c in sub_train.columns],
                ),
                (
                    "cat",
                    Pipeline([("imp", SimpleImputer(strategy="constant", fill_value="Unknown")), ("ohe", OneHotEncoder(handle_unknown="ignore", max_categories=16, sparse_output=False))]),
                    [c for c in CVR_CAT_COLS if c in sub_train.columns],
                ),
                (
                    "txt",
                    TextSVDTransformer(n_components=8, max_features=200, random_state=self.random_state),
                    ["query_text"],
                ),
            ],
            remainder="drop",
        )

        self.pipeline = Pipeline(
            steps=[
                ("prep", preprocessor),
                ("clf", LogisticRegression(C=0.5, max_iter=300, random_state=self.random_state)),
            ]
        )
        self.pipeline.fit(sub_train, y_train, clf__sample_weight=sample_weights)
        self.is_fitted_ = True

        # Optional validation metrics on held-out val fold
        if val_df is not None and not val_df.empty:
            v_clicks = pd.to_numeric(val_df["clicks"], errors="coerce").fillna(0.0).to_numpy()
            v_convs = pd.to_numeric(val_df["conversions"], errors="coerce").fillna(0.0).to_numpy()
            v_mask = v_clicks > 0
            if np.sum(v_mask) >= 10:
                y_val = (v_convs[v_mask] > 0).astype(int)
                if len(np.unique(y_val)) == 2:
                    p_val = self.predict_expected_cvr(val_df.loc[v_mask])
                    self.val_brier_score_ = round(float(brier_score_loss(y_val, p_val)), 4)
                    self.val_roc_auc_ = round(float(roc_auc_score(y_val, p_val)), 4)

        return self

    def predict_expected_cvr(self, df: pd.DataFrame) -> np.ndarray:
        """
        Predicts expected per-click CVR for every query, softly anchored to
        empirical account baseline to avoid degenerate predictions on sparse rows.
        """
        n = len(df)
        if n == 0:
            return np.array([], dtype=np.float64)
        if not self.is_fitted_ or self.pipeline is None:
            return np.full(n, self.baseline_prior, dtype=np.float64)

        try:
            probs = self.pipeline.predict_proba(df)[:, 1]
            # Convert P(at least 1 conv across row) smoothly into regularized per-click rate
            clicks = np.maximum(1.0, pd.to_numeric(df["clicks"], errors="coerce").fillna(1.0).to_numpy())
            per_click_est = 1.0 - np.power(np.clip(1.0 - probs, 1e-4, 0.999), 1.0 / np.minimum(clicks, 15.0))
            anchored = 0.70 * per_click_est + 0.30 * self.baseline_prior
            return np.round(np.clip(anchored, 0.005, 0.45), 4)
        except Exception:
            return np.full(n, self.baseline_prior, dtype=np.float64)

    def score_dataframe(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Returns DataFrame columns: ml_expected_cvr and ml_cvr_surprise_z.
        """
        expected_cvr = self.predict_expected_cvr(df)
        clicks = pd.to_numeric(df["clicks"], errors="coerce").fillna(0.0).to_numpy()
        raw_cvr = pd.to_numeric(df["raw_cvr"], errors="coerce").fillna(0.0).to_numpy()

        se = np.sqrt(np.maximum(1e-5, expected_cvr * (1.0 - expected_cvr)) / np.maximum(1.0, clicks))
        surprise_z = np.where(clicks > 0, (raw_cvr - expected_cvr) / se, 0.0)
        surprise_z = np.clip(surprise_z, -10.0, 10.0)

        return pd.DataFrame(
            {
                "ml_expected_cvr": expected_cvr,
                "ml_cvr_surprise_z": np.round(surprise_z, 3),
            },
            index=df.index,
        )


class SearchAnomalyDetector:
    """
    Model 3: Unsupervised Isolation Forest Detector identifying extreme cost/click/CVR
    anomalies, small-sample statistical variance traps, and runaway spend outliers.
    """

    def __init__(self, contamination: float = 0.05, random_state: int = 42):
        self.contamination = float(contamination)
        self.random_state = random_state
        self.pipeline: Optional[Pipeline] = None
        self.active_cols_: List[str] = []
        self.is_fitted_: bool = False

    def fit(self, train_df: pd.DataFrame) -> "SearchAnomalyDetector":
        self.active_cols_ = [c for c in ANOMALY_COLS if c in train_df.columns]
        if len(train_df) < 30 or not self.active_cols_:
            self.is_fitted_ = False
            return self

        self.pipeline = Pipeline(
            steps=[
                ("imp", SimpleImputer(strategy="median")),
                ("sc", StandardScaler()),
                (
                    "iso",
                    IsolationForest(
                        n_estimators=80,
                        contamination=self.contamination,
                        random_state=self.random_state,
                        n_jobs=1,
                    ),
                ),
            ]
        )
        self.pipeline.fit(train_df[self.active_cols_])
        self.is_fitted_ = True
        return self

    def score_dataframe(self, df: pd.DataFrame) -> pd.DataFrame:
        n = len(df)
        if n == 0:
            return pd.DataFrame(columns=["ml_anomaly_score", "ml_is_anomaly"])
        if not self.is_fitted_ or self.pipeline is None:
            return pd.DataFrame(
                {"ml_anomaly_score": np.zeros(n), "ml_is_anomaly": np.zeros(n, dtype=bool)},
                index=df.index,
            )

        X_sub = df[self.active_cols_]
        # decision_function: >0 normal, <0 anomaly
        raw_dec = self.pipeline.decision_function(X_sub)
        preds = self.pipeline.predict(X_sub)
        # Smooth logistic inversion mapped to [0, 1] where >= 0.50 indicates anomalous region
        anomaly_score = 1.0 / (1.0 + np.exp(raw_dec * 8.0))
        is_anomaly = preds == -1

        return pd.DataFrame(
            {
                "ml_anomaly_score": np.round(anomaly_score, 4),
                "ml_is_anomaly": is_anomaly,
            },
            index=df.index,
        )
