"""
Decision Engine and ML-Powered Evidence Policy for Search Term Triage (TriageIQ).

Executes the 4-Stage Machine Learning Pipeline (NLP Semantic Intent Classifier,
Latent Binomial CVR Predictor, IsolationForest Anomaly Detector, and Benchmarked
Multi-Model Ensemble Classifier) paired with Contract Safety Guardrails:
- Exactly one decision per row: PROMOTE, BLOCK, or IGNORE.
- Human review is strictly represented via the boolean flag: needs_review.
- Preserves full auditability with ML probabilities, SHAP-style feature attributions,
  supporting evidence, counterevidence, and next actions.
"""

from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional
import datetime
import pandas as pd

from .stats import calculate_uncertainty_metrics, calculate_derived_metrics
from .ml_triage import (
    TriageMLSystem,
    DEFAULT_BUNDLE_PATH,
    compute_dataset_signature,
)


_SHARED_PRETRAINED_BUNDLE: Optional[TriageMLSystem] = None


def _get_shared_ml_bundle(
    supported_products: Optional[List[str]] = None,
    off_target_triggers: Optional[List[str]] = None,
) -> Optional[TriageMLSystem]:
    """
    Lazily loads and caches the serialized TriageMLSystem bundle once per process
    so repeated single-row inferences run in milliseconds without disk reload overhead.
    """
    global _SHARED_PRETRAINED_BUNDLE
    if _SHARED_PRETRAINED_BUNDLE is not None and _SHARED_PRETRAINED_BUNDLE.is_fitted_:
        return _SHARED_PRETRAINED_BUNDLE

    loaded = TriageMLSystem.load_bundle(DEFAULT_BUNDLE_PATH)
    if loaded is not None and loaded.is_fitted_:
        _SHARED_PRETRAINED_BUNDLE = loaded
        return _SHARED_PRETRAINED_BUNDLE

    return None


@dataclass
class AdvertiserProfile:
    """
    Configurable business constraints and product offering boundaries.
    Default profile configured for Kestrel Business Funding.
    """
    name: str = "Kestrel Business Funding"
    industry: str = "US Small Business Lending"
    supported_products: List[str] = field(default_factory=lambda: [
        "working capital loans", "equipment finance", "business lines of credit",
        "merchant cash advances", "sba loans"
    ])
    # Explicit off-target triggers (Kestrel does NOT sell these, nor is it hiring)
    off_target_triggers: List[str] = field(default_factory=lambda: [
        # Multi-word triggers (checked first for greedy phrase matching)
        "personal loan", "personal loans", "home loan", "home loans",
        "car loan", "car loans", "auto loan", "auto loans", "vehicle loan",
        "student loan", "student loans", "college loan",
        "government grant", "federal grant", "gov grant", "small business grant",
        "invoice template", "bill template", "contract template",
        "download free", "sample test", "interview questions",
        # Single-word triggers
        "personal", "mortgage", "mortgages", "student", "grant", "grants",
        "job", "jobs", "hiring", "career", "careers", "salary", "salaries", "resume", "internship",
        "template", "templates", "free", "crack", "torrent", "nulled", "login", "portal",
        "reddit", "youtube", "wikipedia", "definition", "meaning", "pdf"
    ])
    default_target_cpa: float = 220.0
    default_target_roas: float = 3.0


class TriageEngine:
    """
    ML-Driven Search Term Triage Engine.
    Runs trained ML models for classification, semantic intent, expected CVR,
    anomaly detection, and local explainability, with optional Contract Safety Guardrails.
    """

    def __init__(
        self,
        target_cpa: float = 220.0,
        target_roas: float = 3.0,
        campaign_target_cpas: Optional[Dict[str, float]] = None,
        min_clicks_for_promotion: int = 10,
        min_conversions_for_promotion: int = 2,
        advertiser_profile: Optional[AdvertiserProfile] = None,
        prior_alpha: float = 1.2,
        prior_beta: float = 28.0,
        preferred_model: str = "Auto Best",
        apply_policy_guardrail: bool = True,
        confidence_level: float = 0.95,
    ):
        self.target_cpa = float(target_cpa)
        self.target_roas = float(target_roas)
        self.campaign_target_cpas = campaign_target_cpas or {}
        self.min_clicks_for_promotion = int(min_clicks_for_promotion)
        self.min_conversions_for_promotion = int(min_conversions_for_promotion)
        self.advertiser_profile = advertiser_profile or AdvertiserProfile()
        self.prior_alpha = float(prior_alpha)
        self.prior_beta = float(prior_beta)
        self.preferred_model = preferred_model
        self.apply_policy_guardrail = bool(apply_policy_guardrail)
        self.confidence_level = float(confidence_level)

        # Active ML system & benchmark diagnostics attached on batch execution
        self.ml_system: Optional[TriageMLSystem] = None
        self.ml_diagnostics: Dict[str, Any] = {}

        # Session storage for human reviewer overrides
        self.session_overrides: Dict[str, Dict[str, Any]] = {}

    def get_target_cpa_for_campaign(self, campaign: str) -> float:
        """Returns campaign-specific target CPA if mapped, else global target CPA."""
        return self.campaign_target_cpas.get(campaign, self.target_cpa)

    def register_human_correction(
        self,
        query: str,
        action: str,
        decision: str,
        notes: str,
        reviewer: str = "Analyst",
        timestamp: Optional[str] = None,
    ):
        """
        Records an analyst correction in session memory (Active Learning ground truth)
        without mutating original model telemetry.
        """
        norm_query = query.strip().lower()
        valid_decision = decision.upper()
        if valid_decision not in {"PROMOTE", "BLOCK", "IGNORE"}:
            raise ValueError(f"Invalid decision '{valid_decision}'. Must be PROMOTE, BLOCK, or IGNORE.")

        now_ts = timestamp or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.session_overrides[norm_query] = {
            "reviewer_action": action,
            "final_decision": valid_decision,
            "reviewer_notes": notes,
            "reviewer": reviewer,
            "reviewed_at": now_ts,
        }

    def evaluate_dataframe(
        self,
        df: pd.DataFrame,
        human_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        force_retrain: bool = False,
    ) -> pd.DataFrame:
        """
        Evaluates an entire Search Term DataFrame through the 4-stage ML pipeline:
        - Automatically reuses matching pre-trained model artifact for instant startup on canonical datasets,
          OR fits & benchmarks all 4 classifier families cleanly on custom datasets / threshold updates /
          human active learning feedback!
        """
        merged_overrides = {**self.session_overrides, **(human_overrides or {})}
        sig = compute_dataset_signature(
            df,
            target_cpa=self.target_cpa,
            min_clicks=self.min_clicks_for_promotion,
            min_convs=self.min_conversions_for_promotion,
        )

        # Reuse pre-trained canonical bundle if fingerprint matches and no retraining requested
        if not force_retrain and not merged_overrides:
            if (
                self.ml_system is not None
                and self.ml_system.is_fitted_
                and getattr(self.ml_system, "data_signature_", "") == sig
            ):
                active_ml = self.ml_system
            else:
                shared = _get_shared_ml_bundle(
                    self.advertiser_profile.supported_products,
                    self.advertiser_profile.off_target_triggers,
                )
                if (
                    shared is not None
                    and getattr(shared, "data_signature_", "") == sig
                    and len(df) >= 60
                ):
                    active_ml = shared
                    self.ml_system = shared
                elif len(df) >= 60:
                    active_ml = self._fit_new_ml_system(df, merged_overrides)
                else:
                    active_ml = shared
        else:
            if len(df) >= 60:
                active_ml = self._fit_new_ml_system(df, merged_overrides)
            else:
                active_ml = _get_shared_ml_bundle(
                    self.advertiser_profile.supported_products,
                    self.advertiser_profile.off_target_triggers,
                )

        if active_ml is not None and active_ml.is_fitted_:
            model_arg = None if self.preferred_model == "Auto Best" else self.preferred_model
            res_df = active_ml.predict_and_audit(
                df,
                campaign_target_cpas=self.campaign_target_cpas,
                advertiser_name=self.advertiser_profile.name,
                off_target_triggers=self.advertiser_profile.off_target_triggers,
                prior_alpha=self.prior_alpha,
                prior_beta=self.prior_beta,
                confidence=self.confidence_level,
                apply_policy_guardrail=self.apply_policy_guardrail,
                human_overrides=merged_overrides,
                model_name=model_arg,
                target_cpa=self.target_cpa,
                min_clicks_for_promotion=self.min_clicks_for_promotion,
                min_conversions_for_promotion=self.min_conversions_for_promotion,
            )
            self.ml_diagnostics = active_ml.get_diagnostics_summary()
            return res_df

        # Fallback path only if no bundle exists on tiny <60-row snippet
        rows = [self._fallback_evaluate_query(r) for r in df.to_dict(orient="records")]
        return pd.DataFrame(rows)

    def _fit_new_ml_system(
        self,
        df: pd.DataFrame,
        human_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> TriageMLSystem:
        ml = TriageMLSystem(
            target_cpa=self.target_cpa,
            min_clicks_for_promotion=self.min_clicks_for_promotion,
            min_conversions_for_promotion=self.min_conversions_for_promotion,
            preferred_model=self.preferred_model,
        )
        ml.fit(
            df,
            campaign_target_cpas=self.campaign_target_cpas,
            supported_products=self.advertiser_profile.supported_products,
            off_target_triggers=self.advertiser_profile.off_target_triggers,
            human_overrides=human_overrides,
            prior_alpha=self.prior_alpha,
            prior_beta=self.prior_beta,
            confidence=self.confidence_level,
        )
        self.ml_system = ml
        self.ml_diagnostics = ml.get_diagnostics_summary()
        return ml

    def evaluate_query(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """
        Evaluates a single search term row through the trained ML bundle + policy contract.
        Returns complete decision contract dictionary with ML probabilities and explanations.
        """
        bundle = self.ml_system or _get_shared_ml_bundle(
            self.advertiser_profile.supported_products,
            self.advertiser_profile.off_target_triggers,
        )
        if bundle is not None and bundle.is_fitted_:
            row_df = pd.DataFrame([row])
            model_arg = None if self.preferred_model == "Auto Best" else self.preferred_model
            res_df = bundle.predict_and_audit(
                row_df,
                campaign_target_cpas=self.campaign_target_cpas,
                advertiser_name=self.advertiser_profile.name,
                off_target_triggers=self.advertiser_profile.off_target_triggers,
                prior_alpha=self.prior_alpha,
                prior_beta=self.prior_beta,
                confidence=self.confidence_level,
                apply_policy_guardrail=self.apply_policy_guardrail,
                human_overrides=self.session_overrides,
                model_name=model_arg,
                target_cpa=self.target_cpa,
                min_clicks_for_promotion=self.min_clicks_for_promotion,
                min_conversions_for_promotion=self.min_conversions_for_promotion,
            )
            return res_df.iloc[0].to_dict()

        return self._fallback_evaluate_query(row)

    def _fallback_evaluate_query(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """Minimal safe fallback evaluator when no serialized ML bundle is present on disk."""
        row_id = row.get("row_id")
        raw_query = str(row.get("query_text") or row.get("search_term") or "").strip()
        query_lower = raw_query.lower()
        campaign = str(row.get("campaign", "Default Campaign")).strip()
        ad_group = str(row.get("ad_group", "Default Ad Group")).strip()
        match_type = str(row.get("match_type", "Broad")).strip()

        def _safe_num(val, cast_fn, default):
            try:
                v = float(val)
                if pd.isna(v):
                    return default
                return max(0 if cast_fn is int else 0.0, cast_fn(v))
            except (ValueError, TypeError):
                return default

        impressions = _safe_num(row.get("impressions", 0), int, 0)
        clicks = _safe_num(row.get("clicks", 0), int, 0)
        cost = _safe_num(row.get("cost", 0.0), float, 0.0)
        conversions = _safe_num(row.get("conversions", 0.0), float, 0.0)
        conv_val = _safe_num(row.get("conversion_value", 0.0), float, 0.0)

        active_target_cpa = self.get_target_cpa_for_campaign(campaign)
        derived = calculate_derived_metrics(impressions, clicks, cost, conversions, conv_val)
        stats_metrics = calculate_uncertainty_metrics(
            clicks=clicks,
            conversions=int(round(conversions)),
            cost=cost,
            prior_alpha=self.prior_alpha,
            prior_beta=self.prior_beta,
            target_cpa=active_target_cpa,
        )

        raw_cvr = derived["raw_cvr"]
        cpa = derived["cpa"]
        ci_lower = stats_metrics["ci_lower"]
        ci_upper = stats_metrics["ci_upper"]
        ci_width = stats_metrics["ci_width"]
        shrunk_cvr = stats_metrics["shrunk_cvr"]

        padded_query = f" {query_lower} "
        matched_trigger = next(
            (t for t in self.advertiser_profile.off_target_triggers if f" {t} " in padded_query),
            None,
        )

        rule_decision = "IGNORE"
        confidence = "HIGH"
        needs_review = False
        target_match_type = "None"
        action_level = "None"
        negative_type = "N/A"
        proposed_bid = 0.0

        if matched_trigger and conversions == 0:
            rule_decision, confidence, needs_review = "BLOCK", "HIGH", False
            action_level, negative_type, target_match_type = "Campaign", "Negative Phrase", f'"{matched_trigger}"'
            reason = f"Non-commercial / off-target intent: contains '{matched_trigger}' outside {self.advertiser_profile.name} product offering ($ {cost:.2f} spent, 0 conversions)."
            supporting_evidence = f"Violates business scope: {self.advertiser_profile.name} does not offer '{matched_trigger}'."
            counterevidence = "None; explicit business offering constraint."
            next_action = f"Add Campaign-level Negative Phrase '{matched_trigger}'."
        elif matched_trigger and conversions > 0:
            rule_decision, confidence, needs_review = "IGNORE", "LOW", True
            reason = f"Conflicting signal: contains off-target term '{matched_trigger}' but logged {int(conversions)} conversion(s)."
            supporting_evidence = f"Logged {int(conversions)} conversion(s)."
            counterevidence = f"Matches exclusion trigger '{matched_trigger}'."
            next_action = "Manual analyst verification required."
        elif conversions == 0 and cost >= (1.5 * active_target_cpa) and clicks >= 15 and ci_upper <= 0.15:
            rule_decision, confidence, needs_review = "BLOCK", "HIGH", False
            action_level = "Ad Group" if clicks < 30 else "Campaign"
            negative_type, target_match_type = "Negative Exact", f"[{raw_query}]"
            reason = f"Sustained spend bleeder: spent ${cost:.2f} across {clicks} clicks with 0 conversions."
            supporting_evidence = f"Exceeds 1.5x target CPA with 0 conversions."
            counterevidence = f"Upper bound CVR is {ci_upper:.1%}."
            next_action = f"Add {action_level}-level Negative Exact [{raw_query}]."
        elif conversions == 0 and (0.8 * active_target_cpa <= cost < 1.5 * active_target_cpa):
            rule_decision, confidence, needs_review = "IGNORE", "MEDIUM", True
            reason = f"Borderline spend (${cost:.2f}, {clicks} clicks, 0 convs); underpowered for automated block."
            supporting_evidence = "None; zero conversions recorded."
            counterevidence = f"High spend but {clicks} click(s) underpowered."
            next_action = "Analyst review recommended."
        elif (conversions >= self.min_conversions_for_promotion and clicks >= self.min_clicks_for_promotion
              and cpa is not None and cpa <= (1.15 * active_target_cpa)
              and ci_lower >= 0.015 and ci_width <= 0.40):
            rule_decision, confidence, needs_review = "PROMOTE", "HIGH", False
            action_level, target_match_type = "Ad Group", f"[{raw_query}]"
            proposed_bid = min(round(active_target_cpa * shrunk_cvr, 2), 25.0)
            reason = f"High-evidence promotion candidate: {int(conversions)} convs, profitable CPA ${cpa:.2f}."
            supporting_evidence = f"{int(conversions)} conversions across {clicks} clicks."
            counterevidence = "Monitor post-promotion CPA."
            next_action = f"Promote as Exact Match [{raw_query}] at Max CPC ${proposed_bid:.2f}."
        elif conversions > 0 and (clicks < self.min_clicks_for_promotion or conversions < self.min_conversions_for_promotion or ci_width > 0.40):
            rule_decision, confidence, needs_review = "IGNORE", "LOW", True
            reason = f"Small-sample noise: {int(conversions)} conv from {clicks} click(s) (raw CVR {raw_cvr:.0%}, 95% CI [{ci_lower:.1%}, {ci_upper:.1%}])."
            supporting_evidence = f"Logged {int(conversions)} conversion(s)."
            counterevidence = f"Extreme variance spread {ci_width:.1%}."
            next_action = "Route to analyst review."
        elif conversions >= self.min_conversions_for_promotion and clicks >= self.min_clicks_for_promotion and cpa is not None and cpa > (1.15 * active_target_cpa):
            rule_decision, confidence, needs_review = "IGNORE", "MEDIUM", True
            reason = f"Unprofitable converter: CPA ${cpa:.2f} exceeds target ${active_target_cpa:.2f}."
            supporting_evidence = f"{int(conversions)} conversions."
            counterevidence = "CPA above ceiling."
            next_action = "Lower bid or optimize landing page."
        else:
            rule_decision, confidence, needs_review = "IGNORE", "HIGH", False
            reason = f"Low volume/spend (${cost:.2f}, {clicks} clicks, {impressions} impr); leave alone."
            supporting_evidence = "Minimal exposure."
            counterevidence = "Insufficient evidence."
            next_action = "Maintain status quo."

        final_decision = rule_decision
        reviewer_action = None
        reviewer_notes = None
        is_reviewed = False
        reviewed_at = None

        if query_lower in self.session_overrides:
            ov = self.session_overrides[query_lower]
            final_decision = ov["final_decision"]
            reviewer_action = ov["reviewer_action"]
            reviewer_notes = ov["reviewer_notes"]
            reviewed_at = ov.get("reviewed_at")
            is_reviewed = True
            needs_review = False
            confidence = "HIGH (REVIEWER CONFIRMED)"
            reason = f"Analyst override ({ov['reviewer']}): {reviewer_notes}"

        return {
            "row_id": row_id,
            "query_text": raw_query,
            "campaign": campaign,
            "ad_group": ad_group,
            "match_type": match_type,
            "decision": final_decision,
            "confidence": confidence,
            "needs_review": needs_review,
            "reason": reason,
            "supporting_evidence": supporting_evidence,
            "counterevidence": counterevidence,
            "next_action": next_action,
            "original_decision": rule_decision,
            "is_reviewed": is_reviewed,
            "reviewer_action": reviewer_action,
            "reviewer_notes": reviewer_notes,
            "reviewed_at": reviewed_at,
            "target_match_type": target_match_type,
            "action_level": action_level,
            "negative_type": negative_type,
            "proposed_bid": proposed_bid,
            "impressions": impressions,
            "clicks": clicks,
            "cost": cost,
            "conversions": conversions,
            "conversion_value": conv_val,
            "ctr": derived["ctr"],
            "cpc": derived["cpc"],
            "raw_cvr": raw_cvr,
            "shrunk_cvr": shrunk_cvr,
            "ci_lower": ci_lower,
            "ci_upper": ci_upper,
            "ci_width": ci_width,
            "cpa": cpa,
            "roas": derived["roas"],
            "uncertainty_score": stats_metrics["uncertainty_score"],
            "ml_model_name": "FallbackBaseline",
            "ml_decision": final_decision,
            "ml_prob_promote": 1.0 if final_decision == "PROMOTE" else 0.0,
            "ml_prob_block": 1.0 if final_decision == "BLOCK" else 0.0,
            "ml_prob_ignore": 1.0 if final_decision == "IGNORE" else 0.0,
            "ml_prob_review": 1.0 if needs_review else 0.0,
            "ml_confidence_margin": 1.0,
            "ml_intent_label": "COMMERCIAL_CORE",
            "ml_intent_confidence": 0.5,
            "ml_off_target_prob": 0.0,
            "ml_commercial_prob": 0.5,
            "ml_expected_cvr": shrunk_cvr,
            "ml_cvr_surprise_z": 0.0,
            "ml_anomaly_score": 0.0,
            "ml_is_anomaly": False,
            "ml_top_drivers": "ci_lower, clicks, cost",
            "decision_source": "Fallback Guardrail",
        }
