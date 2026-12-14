"""
Backend Machine Learning Module.
Exposes the complete 4-stage ML Engine:
- Feature Engineering & Strict Train-Before-Fit Preprocessing
- Model 1: Supervised NLP Semantic Intent Classifier
- Model 2: Latent Binomial CVR Predictor & Surprise Z-Score
- Model 3: Unsupervised IsolationForest Anomaly Detector
- Model 4: Multi-Model Triage Classifier Comparison, Calibration, Explanations & Active Learning
"""

from triage_engine.ml_features import (
    NUMERIC_FEATURE_COLUMNS,
    CATEGORICAL_FEATURE_COLUMNS,
    vectorized_wilson_bounds,
    engineer_search_term_features,
    build_strict_feature_preprocessor,
)
from triage_engine.ml_intent import (
    INTENT_CLASSES,
    OFF_TARGET_INTENTS,
    COMMERCIAL_INTENTS,
    SemanticIntentClassifier,
)
from triage_engine.ml_predictors import (
    LatentCVRPredictor,
    SearchAnomalyDetector,
)
from triage_engine.ml_triage import (
    DECISION_LABELS,
    DEFAULT_BUNDLE_PATH,
    TriageMLSystem,
    derive_weak_supervision_targets,
)

__all__ = [
    "NUMERIC_FEATURE_COLUMNS",
    "CATEGORICAL_FEATURE_COLUMNS",
    "vectorized_wilson_bounds",
    "engineer_search_term_features",
    "build_strict_feature_preprocessor",
    "INTENT_CLASSES",
    "OFF_TARGET_INTENTS",
    "COMMERCIAL_INTENTS",
    "SemanticIntentClassifier",
    "LatentCVRPredictor",
    "SearchAnomalyDetector",
    "DECISION_LABELS",
    "DEFAULT_BUNDLE_PATH",
    "TriageMLSystem",
    "derive_weak_supervision_targets",
]
