"""
Frontend View: ML Model Studio & Diagnostics Dashboard.
Displays the 4-Model Comparison Leaderboard, 3x3 Confusion Matrix Heatmap,
Global Feature Importance, Slice-Based Error Analysis, NLP Intent & Anomaly Distribution,
and Online Active Learning Retraining Controls.
"""

import streamlit as st
import pandas as pd
import numpy as np
import altair as alt
from typing import Dict, Any


def render_ml_model_studio(
    ml_diagnostics: Dict[str, Any],
    res_df: pd.DataFrame,
    reviewer_actions_count: int = 0,
    on_retrain_callback=None,
) -> None:
    """
    Renders the complete Machine Learning Model Observatory & Active Learning Control Plane.
    """
    if not ml_diagnostics or not ml_diagnostics.get("is_fitted"):
        st.warning("⚠️ ML Diagnostics unavailable for small snippet (<60 rows). Load a full dataset or upload a CSV with 60+ rows to view full train/val/test benchmarks.")
        return

    active_name = ml_diagnostics.get("active_model_name", "HistGradientBoosting")
    best_name = ml_diagnostics.get("best_model_name", "HistGradientBoosting")
    bench = ml_diagnostics.get("benchmark_results", [])
    split_sum = ml_diagnostics.get("split_summary", {})
    feat_imps = ml_diagnostics.get("feature_importances", [])
    slices = ml_diagnostics.get("slice_analysis", [])
    rev_metrics = ml_diagnostics.get("review_model_metrics", {})
    dec_labels = ml_diagnostics.get("decision_labels", ["BLOCK", "IGNORE", "PROMOTE"])

    active_bm = next((b for b in bench if b["model_name"] == active_name), bench[0] if bench else {})

    # 1. KPI Summary Strip (4 Cards matching TriageIQ Dark Plum System)
    k1, k2, k3, k4 = st.columns(4)
    with k1:
        with st.container(border=True):
            st.markdown(
                "<div style='border-left:4px solid #8000FF; padding-left:10px;'>"
                "<div style='font-size:0.75rem; font-weight:700; color:#D5A2FF; text-transform:uppercase;'>Active Champion Model</div>"
                f"<div style='font-size:1.35rem; font-weight:700; color:#FFFFFF; margin-top:2px;'>{active_name}</div>"
                f"<div style='font-size:0.75rem; color:#34D399; margin-top:4px;'>Test Accuracy: <strong>{active_bm.get('accuracy', 0.0):.2%}</strong></div>"
                "</div>",
                unsafe_allow_html=True,
            )
    with k2:
        with st.container(border=True):
            st.markdown(
                "<div style='border-left:4px solid #10B981; padding-left:10px;'>"
                "<div style='font-size:0.75rem; font-weight:700; color:#34D399; text-transform:uppercase;'>Test Macro F1 (95% CI)</div>"
                f"<div style='font-size:1.35rem; font-weight:700; color:#FFFFFF; margin-top:2px;'>{active_bm.get('macro_f1', 0.0):.3f}</div>"
                f"<div style='font-size:0.75rem; color:#D1CBD5; margin-top:4px;'>CI [{active_bm.get('f1_ci_low', 0.0):.3f}, {active_bm.get('f1_ci_high', 0.0):.3f}] · AUC {active_bm.get('roc_auc_ovr', 0.0):.3f}</div>"
                "</div>",
                unsafe_allow_html=True,
            )
    with k3:
        with st.container(border=True):
            st.markdown(
                "<div style='border-left:4px solid #38BDF8; padding-left:10px;'>"
                "<div style='font-size:0.75rem; font-weight:700; color:#38BDF8; text-transform:uppercase;'>NLP Intent & Review Models</div>"
                f"<div style='font-size:1.35rem; font-weight:700; color:#FFFFFF; margin-top:2px;'>{ml_diagnostics.get('intent_cv_accuracy', 0.0):.1%} CV</div>"
                f"<div style='font-size:0.75rem; color:#D1CBD5; margin-top:4px;'>Review Risk AUC: <strong>{rev_metrics.get('roc_auc', 0.0):.3f}</strong></div>"
                "</div>",
                unsafe_allow_html=True,
            )
    with k4:
        with st.container(border=True):
            anom_count = int(res_df["ml_is_anomaly"].sum()) if "ml_is_anomaly" in res_df.columns else 0
            st.markdown(
                "<div style='border-left:4px solid #F59E0B; padding-left:10px;'>"
                "<div style='font-size:0.75rem; font-weight:700; color:#FBBF24; text-transform:uppercase;'>Active Feedback & Anomalies</div>"
                f"<div style='font-size:1.35rem; font-weight:700; color:#FFFFFF; margin-top:2px;'>{reviewer_actions_count:,} Labels</div>"
                f"<div style='font-size:0.75rem; color:#D1CBD5; margin-top:4px;'>IsolationForest Flags: <strong>{anom_count:,}</strong></div>"
                "</div>",
                unsafe_allow_html=True,
            )

    # 2. Strict Train/Val/Test Audit Banner + Active Learning Retrain Action
    with st.container(border=True):
        c_info, c_btn = st.columns([3.5, 1.5])
        with c_info:
            cvr_auc = ml_diagnostics.get("cvr_val_roc_auc")
            cvr_txt = f"Latent CVR Val ROC-AUC: <strong style='color:#34D399;'>{cvr_auc:.3f}</strong>" if cvr_auc is not None else "Latent CVR Baseline Calibrated"
            st.markdown(
                f"<div style='font-size:0.86rem; color:#F3EFF7; line-height:1.5;'>"
                f"<strong style='color:#D5A2FF;'>Strict Zero-Leakage ML Protocol:</strong> "
                f"Stratified Split <strong>Train={split_sum.get('train_rows', 0):,} (70%)</strong> · "
                f"<strong>Val={split_sum.get('val_rows', 0):,} (15%)</strong> · "
                f"<strong>Test={split_sum.get('test_rows', 0):,} (15%)</strong> fitted strictly before TF-IDF/SVD, OneHot & StandardScaler.<br>"
                f"All 4 model families benchmarked identically ({ml_diagnostics.get('training_time_sec', 0.0):.2f}s) · {cvr_txt} · "
                f"Human Overrides Weighted <strong>8.0x</strong> ({split_sum.get('human_override_rows', 0):,} in active train fold)."
                f"</div>",
                unsafe_allow_html=True,
            )
        with c_btn:
            if st.button("🔄 Retrain All 4 ML Models Live", key="btn_ml_studio_retrain", type="primary", use_container_width=True):
                if on_retrain_callback is not None:
                    on_retrain_callback()

    # 3. Model Comparison Leaderboard Table & Grouped Altair Chart
    with st.container(border=True):
        st.markdown(
            "<div style='font-weight:700; font-size:1.08rem; color:#FFFFFF;'>🏆 Head-to-Head Model Comparison Leaderboard (Unseen 15% Test Set)</div>"
            "<div style='font-size:0.8rem; color:#D1CBD5; margin-bottom:12px;'>"
            "Comparing Linear Baseline (LogisticRegression), Bagged Ensemble (RandomForest), Gradient Boosted Trees (HistGradientBoosting), and Neural Network (MLPNeuralNet)."
            "</div>",
            unsafe_allow_html=True,
        )
        if bench:
            lb_rows = []
            for b in bench:
                lb_rows.append({
                    "Model Family": f"⭐ {b['model_name']}" if b.get("is_selected") else b["model_name"],
                    "Test Accuracy": f"{b['accuracy']:.2%}",
                    "Macro F1": f"{b['macro_f1']:.4f}",
                    "Bootstrap 95% F1 CI": f"[{b['f1_ci_low']:.3f}, {b['f1_ci_high']:.3f}]",
                    "Weighted F1": f"{b['weighted_f1']:.4f}",
                    "ROC-AUC (OvR)": f"{b['roc_auc_ovr']:.4f}",
                    "PR-AUC": f"{b['pr_auc_macro']:.4f}",
                    "Log-Loss ↓": f"{b['log_loss']:.4f}",
                    "Brier ↓": f"{b['brier_score']:.4f}",
                    "Train Time": f"{b['train_time_ms']:.0f} ms",
                })
            st.dataframe(pd.DataFrame(lb_rows), hide_index=True, use_container_width=True)

            chart_df = pd.DataFrame([
                {"Model": b["model_name"], "Metric": "Accuracy", "Score": b["accuracy"]}
                for b in bench
            ] + [
                {"Model": b["model_name"], "Metric": "Macro F1", "Score": b["macro_f1"]}
                for b in bench
            ] + [
                {"Model": b["model_name"], "Metric": "ROC-AUC", "Score": b["roc_auc_ovr"]}
                for b in bench
            ])
            comp_chart = alt.Chart(chart_df).mark_bar(cornerRadiusEnd=3).encode(
                x=alt.X("Model:N", title="", axis=alt.Axis(labelColor="#FFFFFF", labelAngle=0, labelFontSize=12)),
                y=alt.Y("Score:Q", scale=alt.Scale(domain=[0.75, 1.0]), title="Test Score", axis=alt.Axis(labelColor="#D1CBD5", titleColor="#FFFFFF", gridColor="rgba(160, 80, 200, 0.12)")),
                xOffset="Metric:N",
                color=alt.Color("Metric:N", scale=alt.Scale(domain=["Accuracy", "Macro F1", "ROC-AUC"], range=["#8000FF", "#10B981", "#38BDF8"]), title="Metric"),
                tooltip=["Model", "Metric", alt.Tooltip("Score:Q", format=".4f")],
            ).properties(height=230)
            st.altair_chart(comp_chart, use_container_width=True)

    # 4. Confusion Matrix + Global Feature Importance Side-by-Side
    c_cm, c_fi = st.columns(2)
    with c_cm:
        with st.container(border=True):
            st.markdown(
                f"<div style='font-weight:700; font-size:1.02rem; color:#FFFFFF;'>🎯 Test Confusion Matrix ({active_name})</div>"
                "<div style='font-size:0.78rem; color:#D1CBD5; margin-bottom:10px;'>True vs. Predicted decisions on completely held-out test queries.</div>",
                unsafe_allow_html=True,
            )
            cm = active_bm.get("confusion_matrix", [])
            if cm:
                cm_rows = []
                for i, t_lbl in enumerate(dec_labels):
                    for j, p_lbl in enumerate(dec_labels):
                        cm_rows.append({"Actual": t_lbl, "Predicted": p_lbl, "Count": int(cm[i][j])})
                cm_df = pd.DataFrame(cm_rows)

                base = alt.Chart(cm_df).encode(
                    x=alt.X("Predicted:N", sort=dec_labels, axis=alt.Axis(labelColor="#FFFFFF", titleColor="#D1CBD5")),
                    y=alt.Y("Actual:N", sort=dec_labels, axis=alt.Axis(labelColor="#FFFFFF", titleColor="#D1CBD5")),
                )
                heatmap = base.mark_rect().encode(
                    color=alt.Color("Count:Q", scale=alt.Scale(range=["#140A1F", "#8000FF"]), legend=None),
                    tooltip=["Actual", "Predicted", "Count"],
                )
                text = base.mark_text(baseline="middle", fontWeight="bold", fontSize=13).encode(
                    text="Count:Q",
                    color=alt.value("#FFFFFF"),
                )
                st.altair_chart((heatmap + text).properties(height=230), use_container_width=True)

            per_cls = active_bm.get("per_class", {})
            if per_cls:
                pc_df = pd.DataFrame([
                    {
                        "Class": lbl,
                        "Precision": f"{m['precision']:.2%}",
                        "Recall": f"{m['recall']:.2%}",
                        "F1-Score": f"{m['f1']:.4f}",
                        "Test Support": m["support"],
                    }
                    for lbl, m in per_cls.items()
                ])
                st.dataframe(pc_df, hide_index=True, use_container_width=True)

    with c_fi:
        with st.container(border=True):
            st.markdown(
                "<div style='font-weight:700; font-size:1.02rem; color:#FFFFFF;'>🔬 Top Global Feature Importances</div>"
                "<div style='font-size:0.78rem; color:#D1CBD5; margin-bottom:10px;'>Blended Decision Tree split gain & Logistic weights driving triage decisions.</div>",
                unsafe_allow_html=True,
            )
            if feat_imps:
                fi_df = pd.DataFrame(feat_imps[:14])
                fi_chart = alt.Chart(fi_df).mark_bar(color="#A855F7", cornerRadiusEnd=3).encode(
                    x=alt.X("importance:Q", title="Normalized Importance", axis=alt.Axis(format=".1%", labelColor="#D1CBD5", titleColor="#FFFFFF", gridColor="rgba(160, 80, 200, 0.12)")),
                    y=alt.Y("feature:N", sort="-x", title="", axis=alt.Axis(labelColor="#FFFFFF", labelFontSize=11, labelLimit=180)),
                    tooltip=[
                        alt.Tooltip("feature:N", title="Feature"),
                        alt.Tooltip("importance:Q", title="Blended", format=".2%"),
                        alt.Tooltip("tree_importance:Q", title="Tree Gain", format=".2%"),
                        alt.Tooltip("linear_weight:Q", title="Linear Weight", format=".2%"),
                    ],
                ).properties(height=355)
                st.altair_chart(fi_chart, use_container_width=True)

    # 5. Slice-Based Error Analysis & IsolationForest Anomaly Diagnostics
    c_sl, c_anom = st.columns(2)
    with c_sl:
        with st.container(border=True):
            st.markdown(
                "<div style='font-weight:700; font-size:1.02rem; color:#FFFFFF;'>🧩 Slice-Based Error Analysis (Test Set)</div>"
                "<div style='font-size:0.78rem; color:#D1CBD5; margin-bottom:10px;'>Verifying fairness & stability across Match Types and Click Volume Regimes.</div>",
                unsafe_allow_html=True,
            )
            if slices:
                sl_df = pd.DataFrame(slices)
                sl_df["Accuracy"] = sl_df["accuracy"].apply(lambda x: f"{x:.2%}")
                sl_df["Macro F1"] = sl_df["macro_f1"].apply(lambda x: f"{x:.4f}")
                sl_disp = sl_df[["slice_group", "slice_name", "samples", "Accuracy", "Macro F1"]]
                sl_disp.columns = ["Slice Dimension", "Segment", "Test Samples", "Accuracy", "Macro F1"]
                st.dataframe(sl_disp, hide_index=True, use_container_width=True)

    with c_anom:
        with st.container(border=True):
            st.markdown(
                "<div style='font-weight:700; font-size:1.02rem; color:#FFFFFF;'>🚨 IsolationForest Anomalies & Variance Outliers</div>"
                "<div style='font-size:0.78rem; color:#D1CBD5; margin-bottom:10px;'>Top search terms exhibiting extreme CVR Surprise Z-Score or anomalous spend behavior.</div>",
                unsafe_allow_html=True,
            )
            if "ml_anomaly_score" in res_df.columns:
                anom_df = (
                    res_df.sort_values(by=["ml_anomaly_score", "cost"], ascending=[False, False])
                    .head(8)[["row_id", "query_text", "clicks", "conversions", "ml_expected_cvr", "ml_cvr_surprise_z", "ml_anomaly_score", "decision"]]
                    .copy()
                )
                anom_df["ml_expected_cvr"] = anom_df["ml_expected_cvr"].apply(lambda x: f"{x:.1%}" if pd.notnull(x) else "—")
                anom_df["ml_cvr_surprise_z"] = anom_df["ml_cvr_surprise_z"].apply(lambda x: f"{x:+.2f}σ" if pd.notnull(x) else "—")
                anom_df.columns = ["Row", "Search Term", "Clicks", "Convs", "Exp CVR", "Surprise Z", "Anom Score", "Decision"]
                st.dataframe(anom_df, hide_index=True, use_container_width=True)

    # 6. NLP Semantic Intent Distribution Chart
    if "ml_intent_label" in res_df.columns:
        with st.container(border=True):
            st.markdown(
                "<div style='font-weight:700; font-size:1.02rem; color:#FFFFFF;'>🗣️ Supervised NLP Intent Distribution Across Queries</div>"
                "<div style='font-size:0.78rem; color:#D1CBD5; margin-bottom:10px;'>Classified by Dual Word+Char TF-IDF + Calibrated Logistic Regression across all rows.</div>",
                unsafe_allow_html=True,
            )
            int_agg = res_df.groupby(["ml_intent_label", "decision"]).size().reset_index(name="Count")
            int_chart = alt.Chart(int_agg).mark_bar(cornerRadiusEnd=3).encode(
                y=alt.Y("ml_intent_label:N", sort="-x", title="", axis=alt.Axis(labelColor="#FFFFFF", labelLimit=200)),
                x=alt.X("Count:Q", title="Query Count", axis=alt.Axis(labelColor="#D1CBD5", titleColor="#FFFFFF", gridColor="rgba(160, 80, 200, 0.12)")),
                color=alt.Color("decision:N", scale=alt.Scale(domain=["PROMOTE", "BLOCK", "IGNORE"], range=["#10B981", "#EF4444", "#6B7280"]), title="Decision"),
                tooltip=["ml_intent_label", "decision", "Count"],
            ).properties(height=210)
            st.altair_chart(int_chart, use_container_width=True)
