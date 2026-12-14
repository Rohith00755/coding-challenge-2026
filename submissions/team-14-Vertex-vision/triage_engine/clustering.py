"""
Intent Clustering and Near-Duplicate Normalization Module (TriageIQ).

Groups lexical and syntactic variations of the same intent:
- Lowercasing, punctuation stripping, token-sorting.
- Preserves distinct commercial qualifiers (e.g. 'alternatives', 'calculator', 'bad credit', 'personal', 'jobs').
- Detects conflicting decisions within clusters for reviewer reconciliation.
- Attaches cluster_id and canonical query back to every input row for 100% row traceability.

LIMITATIONS DOCUMENTATION:
This clustering engine uses token-level syntactic normalization and deterministic n-gram similarity.
It reliably collapses pluralizations ('loan' vs 'loans'), punctuation differences, and word re-orderings.
It explicitly preserves critical business and commercial distinctions:
- Business loans vs personal loans are strictly segregated.
- Financing vs employment/career queries are strictly segregated.
- Calculators and alternatives are strictly kept in distinct intent groups.
"""

import re
from typing import List, Dict, Any, Tuple
from collections import defaultdict, Counter
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

# Common search stop words that don't differentiate commercial intent
STOPWORDS = {
    "a", "about", "an", "and", "are", "as", "at", "be", "by", "for", 
    "from", "how", "in", "is", "it", "of", "on", "or", "that", "the", 
    "this", "to", "was", "what", "when", "where", "who", "will", "with"
}

# Critical qualifiers that must NEVER be stripped, altered, or conflated
CRITICAL_QUALIFIERS = {
    "alternative", "alternatives", "vs", "versus", "calculator", "calculators",
    "requirements", "bad credit", "poor credit", "review", "reviews",
    "login", "portal", "template", "templates", "free", "rates", "interest",
    "personal", "student", "car", "auto", "mortgage", "job", "jobs", "salary",
    "career", "careers", "hiring", "resume", "internship", "grant", "grants"
}

def normalize_query_tokens(query: str) -> List[str]:
    """
    Cleans and tokenizes a search query, stripping punctuation and minor stop words,
    while performing lightweight stemming for simple plurals without distorting words.
    """
    clean = re.sub(r"[^a-zA-Z0-9\s]", " ", str(query).lower()).strip()
    raw_tokens = clean.split()
    normalized = []
    
    for t in raw_tokens:
        if t in CRITICAL_QUALIFIERS:
            normalized.append(t)
            continue
            
        if t not in STOPWORDS and len(t) > 1:
            # Conservative plural stemming: only remove trailing 's' if not 'ss', 'us', 'is'
            if t.endswith("s") and len(t) > 3 and not (t.endswith("ss") or t.endswith("us") or t.endswith("is")):
                t = t[:-1]
            normalized.append(t)
            
    return normalized if normalized else raw_tokens


def get_canonical_intent_key(query: str) -> str:
    """
    Produces a canonical sorted token representation for fast exact-intent grouping.
    e.g., "business loans fast online" and "fast online business loan" -> "business fast loan online"
    """
    tokens = normalize_query_tokens(query)
    tokens.sort()
    return " ".join(tokens)


def infer_intent_category(tokens: List[str]) -> Tuple[str, str]:
    """
    Infers the high-level intent category and generates a concise shared explanation.
    """
    tok_set = set(tokens)
    
    if any(k in tok_set for k in ["personal", "student", "car", "auto", "mortgage", "grant", "grants", "job", "jobs", "salary", "resume", "template"]):
        return (
            "Off-Target / Non-Commercial",
            "Queries targeting consumer loans, grants, employment, or templates outside B2B commercial finance scope."
        )
    elif any(k in tok_set for k in ["calculator", "calculators", "estimate", "estimator"]):
        return (
            "Tool / Loan Calculator",
            "Queries from borrowers seeking financial payment calculators, amortization tools, or cost estimators."
        )
    elif any(k in tok_set for k in ["alternative", "alternatives", "vs", "versus", "competitor"]):
        return (
            "Competitor / Alternative Comparison",
            "Borrowers actively evaluating alternative funding options or comparing competing lenders."
        )
    elif any(k in tok_set for k in ["equipment", "machinery", "lease", "leasing"]):
        return (
            "Equipment Financing & Leasing",
            "Commercial borrowers seeking capital specifically to purchase or lease business equipment and machinery."
        )
    elif any(k in tok_set for k in ["bad", "poor", "credit", "score"]):
        return (
            "Credit Qualification / Subprime",
            "Borrowers specifically searching for lenders accommodating low credit scores or challenging financial history."
        )
    elif any(k in tok_set for k in ["working", "capital", "line", "cash", "advance", "mca"]):
        return (
            "Working Capital & Cash Flow",
            "Businesses seeking short-term working capital, lines of credit, or revenue-based cash advances."
        )
    else:
        return (
            "General Commercial Borrowing",
            "Core commercial search terms seeking small business loans, commercial lenders, or funding terms."
        )


def cluster_search_queries(records: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Groups search queries into stable intent clusters with decision conflict detection.
    
    Returns:
        (clusters_summary, updated_records)
        where updated_records has 'cluster_id', 'cluster_canonical_query', and 'cluster_size' added to every row.
    """
    # 1. Group records by canonical intent key
    canonical_map = defaultdict(list)
    for idx, r in enumerate(records):
        query = r.get("query_text") or r.get("search_term") or ""
        key = get_canonical_intent_key(query)
        canonical_map[key].append(idx)
        
    clusters_summary = []
    cluster_counter = 1
    
    # Sort keys for deterministic, stable cluster IDs across runs
    sorted_keys = sorted(canonical_map.keys())
    
    # Precompute global TF-IDF matrix ONCE across multi-variant unique strings for ~100x speedup
    multi_variant_strings: List[str] = []
    cluster_unique_map: Dict[str, List[str]] = {}
    for key in sorted_keys:
        indices = canonical_map[key]
        u_vars = list(dict.fromkeys((records[i].get("query_text") or records[i].get("search_term") or "").strip() for i in indices))
        cluster_unique_map[key] = u_vars
        if len(u_vars) >= 2:
            multi_variant_strings.extend(u_vars)

    tfidf_lookup: Dict[str, int] = {}
    tfidf_matrix = None
    if multi_variant_strings:
        try:
            dedup_multi = list(dict.fromkeys(multi_variant_strings))
            vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 4), lowercase=True, max_features=2000)
            tfidf_matrix = vec.fit_transform(dedup_multi)
            tfidf_lookup = {s: idx for idx, s in enumerate(dedup_multi)}
        except Exception:
            tfidf_matrix = None

    for key in sorted_keys:
        indices = canonical_map[key]
        group_records = [records[i] for i in indices]
        
        # Pick canonical variant with the highest impressions / clicks
        group_records_sorted = sorted(
            group_records, 
            key=lambda x: (x.get("impressions", 0), x.get("clicks", 0)), 
            reverse=True
        )
        canonical_query = group_records_sorted[0].get("query_text") or group_records_sorted[0].get("search_term") or key
        cluster_id = f"CLUSTER-{cluster_counter:05d}"
        cluster_size = len(indices)
        
        tot_impr = sum(r.get("impressions", 0) for r in group_records)
        tot_clicks = sum(r.get("clicks", 0) for r in group_records)
        tot_cost = sum(r.get("cost", 0.0) for r in group_records)
        tot_conv = sum(r.get("conversions", 0.0) for r in group_records)
        tot_val = sum(r.get("conversion_value", 0.0) for r in group_records)
        
        # Detect decision conflicts within the cluster
        decisions_in_cluster = set(r.get("decision", "IGNORE") for r in group_records)
        has_conflict = len(decisions_in_cluster) > 1
        
        if has_conflict:
            dec_list = " vs ".join(sorted(decisions_in_cluster))
            conflict_type = f"MIXED_DECISIONS ({dec_list})"
            conflict_explanation = (
                f"⚠️ Decision Conflict: Member queries have divergent recommendations ({dec_list}). "
                f"For example, one variation met statistical promotion thresholds while another was quarantined or ignored. "
                f"Reviewer reconciliation is recommended to harmonize keyword rules."
            )
        else:
            unanimous_dec = list(decisions_in_cluster)[0] if decisions_in_cluster else "IGNORE"
            conflict_type = "UNIFORM"
            conflict_explanation = f"Consensus: All {cluster_size} query variations unanimously assigned {unanimous_dec}."
            
        # Intent category and explanation (aggregated with ML Semantic Intent label when present)
        intent_cat, intent_expl = infer_intent_category(key.split())
        ml_intents = [r.get("ml_intent_label") for r in group_records if r.get("ml_intent_label")]
        dominant_ml_intent = Counter(ml_intents).most_common(1)[0][0] if ml_intents else intent_cat

        # Compute TF-IDF Semantic Cluster Cohesion using precomputed global sparse matrix
        unique_variants = cluster_unique_map[key]
        if len(unique_variants) >= 2 and tfidf_matrix is not None:
            try:
                v_idxs = [tfidf_lookup[v] for v in unique_variants if v in tfidf_lookup]
                if len(v_idxs) >= 2:
                    sub = tfidf_matrix[v_idxs]
                    sim_mat = (sub @ sub.T).toarray()
                    tri_upper = sim_mat[np.triu_indices(len(v_idxs), k=1)]
                    cluster_cohesion = round(float(np.mean(tri_upper)) if len(tri_upper) > 0 else 1.0, 3)
                else:
                    cluster_cohesion = 1.0
            except Exception:
                cluster_cohesion = 1.0
        else:
            cluster_cohesion = 1.0
        
        # Build individual member details list
        member_queries = []
        for r in group_records:
            member_queries.append({
                "row_id": r.get("row_id"),
                "query_text": r.get("query_text") or r.get("search_term") or "",
                "campaign": r.get("campaign", "—"),
                "ad_group": r.get("ad_group", "—"),
                "clicks": r.get("clicks", 0),
                "cost": round(r.get("cost", 0.0), 2),
                "conversions": int(r.get("conversions", 0)),
                "cpa": r.get("cpa"),
                "ci_lower": r.get("ci_lower", 0.0),
                "ci_upper": r.get("ci_upper", 0.0),
                "decision": r.get("decision", "IGNORE"),
                "needs_review": bool(r.get("needs_review", False)),
                "reason": r.get("reason", "")
            })
        
        # Annotate each original row with cluster metadata for complete traceability
        for i in indices:
            records[i]["cluster_id"] = cluster_id
            records[i]["cluster_canonical_query"] = canonical_query
            records[i]["cluster_size"] = cluster_size
            records[i]["cluster_has_conflict"] = has_conflict
            records[i]["cluster_cohesion"] = cluster_cohesion
            
        clusters_summary.append({
            "cluster_id": cluster_id,
            "canonical_query": canonical_query,
            "intent_key": key,
            "intent_category": intent_cat,
            "ml_intent_label": dominant_ml_intent,
            "cluster_cohesion": cluster_cohesion,
            "shared_intent_explanation": intent_expl,
            "has_conflict": has_conflict,
            "conflict_type": conflict_type,
            "conflict_explanation": conflict_explanation,
            "variant_count": cluster_size,
            "variants": unique_variants,
            "member_queries": member_queries,
            "record_indices": indices,
            "total_impressions": tot_impr,
            "total_clicks": tot_clicks,
            "total_cost": round(tot_cost, 2),
            "total_conversions": round(tot_conv, 1),
            "total_conversion_value": round(tot_val, 2)
        })
        cluster_counter += 1
        
    return clusters_summary, records
