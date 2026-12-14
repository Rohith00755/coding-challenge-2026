"""
Frontend UI Layer for TriageIQ.
Encapsulates Enterprise Design System styles, theme injection, evidence cards,
and the ML Model Studio dashboard component.
"""

from frontend.styles import inject_custom_css, get_custom_css
from frontend.components import render_evidence_card
from frontend.ml_studio import render_ml_model_studio

__all__ = [
    "inject_custom_css",
    "get_custom_css",
    "render_evidence_card",
    "render_ml_model_studio",
]
