"""
Feature Engineering & Strict Preprocessing Pipeline for TriageIQ ML Stack.

Implements:
- Zero-drop missingness and invalid-value hygiene with explicit indicator flags.
- Vectorized Wilson 95% binomial bounds and Empirical Bayes CVR shrinkage.
- Domain economic, efficiency, and query lexical shape features.
- Strict train-before-fit preprocessing (StandardScaler + OneHotEncoder + TF-IDF SVD)
  to eliminate data leakage across train, validation, and test splits.
"""

import re
import numpy as np
import pandas as pd
from typing import Dict, Any, List, Optional, Tuple
from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.compose import ColumnTransformer
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler


NUMERIC_FEATURE_COLUMNS: List[str] = [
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
    "off_target_lex_score",
    "off_target_conflict",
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

CATEGORICAL_FEATURE_COLUMNS: List[str] = ["match_type", "campaign"]

COMMERCIAL_MODIFIER_PATTERN = re.compile(
    r"\b(?:apply|quote|quotes|rate|rates|lender|lenders|loan|loans|financing|finance|funding|"
    r"capital|credit|advance|mca|sba|equipment|crm|software|platform|enterprise|pricing|demo|buy|trial)\b"
)
TOOL_MODIFIER_PATTERN = re.compile(
    r"\b(?:calculator|calculators|estimate|estimator|template|templates|sample|pdf|example)\b"
)
QUESTION_PREFIX_PATTERN = re.compile(r"^(?:how|what|why|when|where|which|can|should|is|are|do|does)\b")


def vectorized_wilson_bounds(
    successes: np.ndarray,
    trials: np.ndarray,
    confidence: float = 0.95,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Vectorized exact asymmetric Wilson score confidence interval computation.
    Matches triage_engine.stats.wilson_score_interval mathematically across all edge cases.
    """
    z_map = {0.90: 1.644853, 0.95: 1.959964, 0.99: 2.575829}
    z = z_map.get(confidence, 1.959964)

    n = np.asarray(trials, dtype=np.float64)
    s = np.clip(np.asarray(successes, dtype=np.float64), 0.0, np.maximum(0.0, n))

    lower = np.zeros_like(n, dtype=np.float64)
    upper = np.zeros_like(n, dtype=np.float64)

    valid = n > 0
    if np.any(valid):
        n_v = n[valid]
        p_v = s[valid] / n_v
        z2 = z * z
        denom = 1.0 + (z2 / n_v)
        centre = (p_v + (z2 / (2.0 * n_v))) / denom
        spread = (z * np.sqrt((p_v * (1.0 - p_v) / n_v) + (z2 / (4.0 * (n_v ** 2))))) / denom
        lower[valid] = np.clip(centre - spread, 0.0, 1.0)
        upper[valid] = np.clip(centre + spread, 0.0, 1.0)

    return lower, upper


def engineer_search_term_features(
    df: pd.DataFrame,
    target_cpa: float = 220.0,
    campaign_target_cpas: Optional[Dict[str, float]] = None,
    off_target_triggers: Optional[List[str]] = None,
    prior_alpha: float = 1.2,
    prior_beta: float = 28.0,
    confidence: float = 0.95,
) -> pd.DataFrame:
    """
    Builds a rich, clean, vectorized feature DataFrame preserving 100% of input rows.
    Handles missing/invalid numeric fields safely and generates missingness indicators.
    """
    out = df.copy()
    n_rows = len(out)

    # Standardize text fields safely
    if "query_text" not in out.columns:
        out["query_text"] = out.get("search_term", "")
    out["query_text"] = out["query_text"].fillna("").astype(str).str.strip()
    out["query_lower"] = out["query_text"].str.lower()

    if "campaign" not in out.columns:
        out["campaign"] = "Default Campaign"
    out["campaign"] = out["campaign"].fillna("Default Campaign").astype(str).str.strip()

    if "ad_group" not in out.columns:
        out["ad_group"] = "Default Ad Group"
    out["ad_group"] = out["ad_group"].fillna("Default Ad Group").astype(str).str.strip()

    if "match_type" not in out.columns:
        out["match_type"] = "Broad"
    out["match_type"] = out["match_type"].fillna("Broad").astype(str).str.strip().str.title()

    if "row_id" not in out.columns:
        out["row_id"] = np.arange(1, n_rows + 1)

    # Missingness indicators + safe numeric coercion (Zero dropped rows)
    for col, miss_col, is_int in [
        ("impressions", "impressions_missing", True),
        ("clicks", "clicks_missing", True),
        ("cost", "cost_missing", False),
        ("conversions", "conversions_missing", False),
        ("conversion_value", "conversion_value_missing", False),
    ]:
        if col not in out.columns:
            out[miss_col] = 1
            out[col] = 0 if is_int else 0.0
        else:
            numeric_raw = pd.to_numeric(out[col], errors="coerce")
            out[miss_col] = (numeric_raw.isna() | (numeric_raw < 0)).astype(int)
            coerced = numeric_raw.fillna(0.0).clip(lower=0.0)
            out[col] = coerced.round().astype(int) if is_int else coerced.astype(float)

    impr = out["impressions"].to_numpy(dtype=np.float64)
    clicks = out["clicks"].to_numpy(dtype=np.float64)
    cost = out["cost"].to_numpy(dtype=np.float64)
    convs = out["conversions"].to_numpy(dtype=np.float64)
    conv_val = out["conversion_value"].to_numpy(dtype=np.float64)

    # Active campaign target CPA vector
    cmap = campaign_target_cpas or {}
    active_tcpa = np.array(
        [float(cmap.get(c, target_cpa)) for c in out["campaign"]], dtype=np.float64
    )
    active_tcpa = np.maximum(1.0, active_tcpa)
    out["active_target_cpa"] = active_tcpa

    # Derived efficiency metrics
    ctr = np.where(impr > 0, clicks / np.maximum(1.0, impr), 0.0)
    cpc = np.where(clicks > 0, cost / np.maximum(1.0, clicks), 0.0)
    raw_cvr = np.where(clicks > 0, convs / np.maximum(1.0, clicks), 0.0)
    cpa = np.where(convs > 0, cost / np.maximum(1e-9, convs), np.nan)
    roas = np.where(cost > 0, conv_val / np.maximum(1e-9, cost), np.nan)

    out["ctr"] = np.round(ctr, 4)
    out["cpc"] = np.round(cpc, 2)
    out["raw_cvr"] = np.round(raw_cvr, 4)
    out["cpa"] = np.where(np.isnan(cpa), None, np.round(cpa, 2))
    out["roas"] = np.where(np.isnan(roas), None, np.round(roas, 2))

    # Statistical uncertainty features (Wilson CI & Empirical Bayes)
    conv_int = np.rint(convs).astype(int)
    click_int = np.rint(clicks).astype(int)
    ci_lower, ci_upper = vectorized_wilson_bounds(conv_int, click_int, confidence=confidence)
    ci_width = np.clip(ci_upper - ci_lower, 0.0, 1.0)
    shrunk_cvr = np.where(
        (click_int >= 0) & (conv_int >= 0),
        (conv_int + prior_alpha) / (click_int + prior_alpha + prior_beta),
        0.0,
    )

    uncertainty_score = np.where(
        click_int == 0,
        1.0,
        np.where(
            click_int < 5,
            np.maximum(0.65, np.minimum(1.0, ci_width)),
            np.where(
                click_int < 15,
                np.maximum(0.35, np.minimum(1.0, ci_width * 1.2)),
                np.minimum(1.0, ci_width),
            ),
        ),
    )

    out["shrunk_cvr"] = np.round(shrunk_cvr, 4)
    out["ci_lower"] = np.round(ci_lower, 4)
    out["ci_upper"] = np.round(ci_upper, 4)
    out["ci_width"] = np.round(ci_width, 4)
    out["uncertainty_score"] = np.round(uncertainty_score, 2)
    out["sample_power_ratio"] = np.clip(clicks / 10.0, 0.0, 5.0)

    # Log-transformed scale features
    out["log1p_impressions"] = np.log1p(impr)
    out["log1p_clicks"] = np.log1p(clicks)
    out["log1p_cost"] = np.log1p(cost)
    out["log1p_conversions"] = np.log1p(convs)
    out["log1p_conv_value"] = np.log1p(conv_val)

    spend_ratio = cost / active_tcpa
    cpa_ratio = np.where(convs > 0, (cost / np.maximum(1.0, convs)) / active_tcpa, spend_ratio + 2.0)
    out["roas_safe"] = np.clip(np.where(np.isnan(roas), 0.0, roas), 0.0, 25.0)
    out["spend_to_target_ratio"] = np.clip(spend_ratio, 0.0, 20.0)
    out["cpa_to_target_ratio"] = np.clip(cpa_ratio, 0.0, 20.0)
    out["zero_conv_spend_pressure"] = np.where(convs == 0, np.clip(spend_ratio, 0.0, 20.0), 0.0)
    out["has_conversions"] = (convs > 0).astype(int)

    # Lexical & Query Shape features
    q_lower = out["query_lower"]
    out["query_word_count"] = q_lower.str.split().str.len().fillna(0).astype(int)
    out["query_char_len"] = q_lower.str.len().fillna(0).astype(int)
    out["has_question_prefix"] = q_lower.str.contains(QUESTION_PREFIX_PATTERN, regex=True).astype(int)
    out["has_commercial_modifier"] = q_lower.str.contains(COMMERCIAL_MODIFIER_PATTERN, regex=True).astype(int)
    out["has_tool_modifier"] = q_lower.str.contains(TOOL_MODIFIER_PATTERN, regex=True).astype(int)

    triggers = off_target_triggers or []
    if triggers:
        sorted_trigs = sorted(set(triggers), key=len, reverse=True)
        trig_regex = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in sorted_trigs) + r")(?!\w)")
        matched_lists = q_lower.str.findall(trig_regex)
        out["matched_trigger"] = matched_lists.apply(lambda lst: lst[0] if lst else None)
        out["off_target_lex_score"] = np.clip(matched_lists.str.len().astype(float), 0.0, 5.0)
    else:
        out["matched_trigger"] = None
        out["off_target_lex_score"] = 0.0

    out["off_target_conflict"] = ((out["off_target_lex_score"] > 0) & (convs > 0)).astype(int)

    # Default placeholders for upstream ML Model 1/2/3 enrichment (filled by ML pipeline)
    for col, default_val in [
        ("ml_off_target_prob", 0.0),
        ("ml_commercial_prob", 0.5),
        ("ml_expected_cvr", 0.04),
        ("ml_cvr_surprise_z", 0.0),
        ("ml_anomaly_score", 0.0),
    ]:
        if col not in out.columns:
            out[col] = default_val

    return out


class TextSVDTransformer(BaseEstimator, TransformerMixin):
    """
    Fits TF-IDF + TruncatedSVD strictly on training text samples and projects
    queries into dense low-dimensional semantic features without data leakage.
    """

    def __init__(self, n_components: int = 12, max_features: int = 350, random_state: int = 42):
        self.n_components = n_components
        self.max_features = max_features
        self.random_state = random_state
        self.vectorizer_: Optional[TfidfVectorizer] = None
        self.svd_: Optional[TruncatedSVD] = None
        self.effective_components_: int = 0

    def fit(self, X, y=None):
        texts = self._extract_texts(X)
        self.vectorizer_ = TfidfVectorizer(
            ngram_range=(1, 2),
            max_features=self.max_features,
            min_df=1,
            sublinear_tf=True,
        )
        tfidf = self.vectorizer_.fit_transform(texts)
        max_possible = max(1, min(self.n_components, tfidf.shape[1] - 1, tfidf.shape[0] - 1))
        if tfidf.shape[1] >= 2 and tfidf.shape[0] >= 3:
            self.effective_components_ = max_possible
            self.svd_ = TruncatedSVD(n_components=max_possible, random_state=self.random_state)
            self.svd_.fit(tfidf)
        else:
            self.effective_components_ = 0
            self.svd_ = None
        return self

    def transform(self, X):
        texts = self._extract_texts(X)
        tfidf = self.vectorizer_.transform(texts)
        if self.svd_ is not None:
            return self.svd_.transform(tfidf)
        return np.zeros((len(texts), 1), dtype=np.float64)

    def get_feature_names_out(self, input_features=None):
        n = max(1, self.effective_components_)
        return np.array([f"semantic_svd_{i+1}" for i in range(n)])

    @staticmethod
    def _extract_texts(X) -> List[str]:
        if isinstance(X, pd.DataFrame):
            return X.iloc[:, 0].fillna("").astype(str).tolist()
        if isinstance(X, pd.Series):
            return X.fillna("").astype(str).tolist()
        arr = np.asarray(X)
        if arr.ndim == 2:
            return ["" if v is None else str(v) for v in arr[:, 0]]
        return ["" if v is None else str(v) for v in arr]


def build_strict_feature_preprocessor(
    numeric_cols: Optional[List[str]] = None,
    categorical_cols: Optional[List[str]] = None,
    svd_components: int = 12,
) -> ColumnTransformer:
    """
    Constructs a strict Scikit-Learn ColumnTransformer pipeline combining:
    1. Median imputation + StandardScaler for numerical & statistical evidence features.
    2. Constant imputation + OneHotEncoder (handle_unknown='ignore') for categorical metadata.
    3. TF-IDF + TruncatedSVD dense projection for query semantics.

    Designed strictly to be fit ONLY on training splits before touching val/test splits.
    """
    num_cols = numeric_cols or NUMERIC_FEATURE_COLUMNS
    cat_cols = categorical_cols or CATEGORICAL_FEATURE_COLUMNS

    numeric_transformer = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
        ]
    )

    categorical_transformer = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="constant", fill_value="Unknown")),
            ("onehot", OneHotEncoder(handle_unknown="ignore", max_categories=20, sparse_output=False)),
        ]
    )

    text_transformer = Pipeline(
        steps=[
            ("text_svd", TextSVDTransformer(n_components=svd_components, max_features=350, random_state=42)),
        ]
    )

    preprocessor = ColumnTransformer(
        transformers=[
            ("num", numeric_transformer, num_cols),
            ("cat", categorical_transformer, cat_cols),
            ("txt", text_transformer, ["query_text"]),
        ],
        remainder="drop",
        verbose_feature_names_out=False,
    )
    return preprocessor
