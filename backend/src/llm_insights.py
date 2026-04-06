"""LLM-powered insight generator using HuggingFace Inference API.

Uses Llama 3.1 (or any HF-hosted model) to generate unique, contextual
strengths, weaknesses, and suggestions for each ad analysis.
Every call produces different results — like a real AI assistant.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
from pathlib import Path
from typing import Any

import requests

# Try to auto-load .env files for HF_TOKEN
try:
    from dotenv import load_dotenv
    # Look for .env in multiple locations
    for env_path in [
        Path(__file__).resolve().parents[2] / ".env",    # backend/.env
        Path(__file__).resolve().parents[1] / ".env",    # backend/src/.env
        Path(__file__).resolve().parents[3] / ".env",    # project root/.env
    ]:
        if env_path.exists():
            load_dotenv(env_path, override=False)
except ImportError:
    pass

logger = logging.getLogger("neuroad.llm")

LLM_TIMEOUT_SECONDS = float(os.environ.get("LLM_TIMEOUT_SECONDS", "15"))


def _get_hf_token() -> str:
    """Lazy-read HF token so .env changes are picked up."""
    return os.environ.get("HF_TOKEN", "").strip()


def _get_inference_url() -> str:
    """Lazy-read model name so .env changes are picked up."""
    model = os.environ.get("MODEL_NAME", "meta-llama/Llama-3.1-8B-Instruct")
    return f"https://api-inference.huggingface.co/models/{model}"


def _call_llm(prompt: str, max_tokens: int = 1024) -> str | None:
    """Call the HuggingFace Inference API. Returns raw text or None on failure."""
    hf_token = _get_hf_token()
    if not hf_token:
        logger.warning("[LLM] No HF_TOKEN set — skipping LLM call")
        return None

    headers = {
        "Authorization": f"Bearer {hf_token}",
        "Content-Type": "application/json",
    }

    # HF Inference API for text-generation models
    payload = {
        "inputs": prompt,
        "parameters": {
            "max_new_tokens": max_tokens,
            "temperature": 0.85,
            "top_p": 0.92,
            "do_sample": True,
            "return_full_text": False,
        },
    }

    try:
        resp = requests.post(
            _get_inference_url(),
            headers=headers,
            json=payload,
            timeout=LLM_TIMEOUT_SECONDS,
        )
        if not resp.ok:
            logger.warning(f"[LLM] HF API returned {resp.status_code}: {resp.text[:200]}")
            return None

        data = resp.json()
        if isinstance(data, list) and data:
            return data[0].get("generated_text", "").strip()
        return None
    except Exception as exc:
        logger.warning(f"[LLM] HF Inference API call failed: {exc}")
        return None


def _parse_json_from_llm(text: str) -> dict | None:
    """Extract JSON from LLM output, handling markdown code blocks."""
    if not text:
        return None

    # Try to find JSON in code blocks first
    json_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass

    # Try to find raw JSON object
    json_match = re.search(r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}', text, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(0))
        except json.JSONDecodeError:
            pass

    return None


def generate_llm_insights(
    ad_text: str,
    metrics: dict[str, Any],
    input_type: str = "text",
) -> dict[str, Any] | None:
    """Generate unique AI insights for an ad using LLM.

    Args:
        ad_text: The original ad text (or description for images/videos)
        metrics: Dict with keys like engagement_score, cognitive_load, etc.
        input_type: "text", "image", or "video"

    Returns:
        Dict with 'strengths', 'weaknesses', 'suggestions' or None on failure
    """
    engagement = metrics.get("engagement_score", 0.5)
    attention = metrics.get("avg_attention", 0.5)
    memory = metrics.get("avg_memory", 0.5)
    load = metrics.get("cognitive_load", 0.5)
    valence = metrics.get("emotional_valence", 0.0)

    prompt = f"""<|begin_of_text|><|start_header_id|>system<|end_header_id|>
You are NeuroAd, an expert AI advertising analyst specializing in cognitive neuroscience applied to marketing. You analyze ads and provide actionable, specific insights based on cognitive metrics. Always give unique, creative, and varied suggestions. Never repeat the same advice twice. Be specific to the actual ad content.
<|eot_id|><|start_header_id|>user<|end_header_id|>
Analyze this {input_type} advertisement and provide insights.

**Ad Content:** "{ad_text[:500]}"

**Cognitive Metrics:**
- Engagement Score: {engagement:.0%}
- Average Attention: {attention:.0%}
- Memory Retention: {memory:.0%}
- Cognitive Load: {load:.0%}
- Emotional Valence: {valence:+.2f} (range -1 to +1)

Provide exactly this JSON (no other text):
{{
  "strengths": ["strength 1 specific to this ad", "strength 2 specific to this ad", "strength 3"],
  "weaknesses": ["weakness 1 specific to this ad", "weakness 2"],
  "suggestions": [
    {{"title": "Short action title", "description": "Specific actionable advice for THIS ad", "impact": "high", "category": "attention"}},
    {{"title": "Another action", "description": "Specific advice", "impact": "medium", "category": "memory"}},
    {{"title": "Third suggestion", "description": "Specific advice", "impact": "medium", "category": "emotion"}}
  ]
}}
<|eot_id|><|start_header_id|>assistant<|end_header_id|>
"""

    raw = _call_llm(prompt, max_tokens=800)
    if not raw:
        return None

    parsed = _parse_json_from_llm(raw)
    if not parsed:
        logger.warning(f"[LLM] Could not parse JSON from LLM response: {raw[:200]}")
        return None

    # Validate structure
    strengths = parsed.get("strengths", [])
    weaknesses = parsed.get("weaknesses", [])
    suggestions = parsed.get("suggestions", [])

    if not isinstance(strengths, list) or not isinstance(weaknesses, list):
        return None

    # Validate suggestions have required fields
    valid_suggestions = []
    for s in suggestions:
        if isinstance(s, dict) and "title" in s and "description" in s:
            valid_suggestions.append({
                "title": str(s["title"]),
                "description": str(s["description"]),
                "impact": str(s.get("impact", "medium")),
                "category": str(s.get("category", "general")),
            })

    return {
        "strengths": [str(s) for s in strengths if s],
        "weaknesses": [str(w) for w in weaknesses if w],
        "suggestions": valid_suggestions,
    }


# ---------------------------------------------------------------------------
# Rich fallback pool (used when LLM is unavailable)
# Provides variety even without the LLM by random selection
# ---------------------------------------------------------------------------

_STRENGTH_POOL = {
    "high_engagement": [
        "Exceptional engagement potential — this ad is in the top tier for capturing and holding viewer interest.",
        "Your ad demonstrates strong engagement characteristics that should drive meaningful interaction.",
        "The overall engagement profile suggests this ad will perform well across diverse audience segments.",
        "This ad has the magnetic quality needed to stop viewers mid-scroll and hold their attention.",
    ],
    "high_attention": [
        "Attention-grabbing elements are well-placed — viewers will notice and process your key messages.",
        "Your ad effectively competes for attention in a crowded feed environment.",
        "Strong visual/textual hooks ensure your message cuts through the noise.",
        "The attention architecture of this ad is optimized for quick cognitive capture.",
    ],
    "high_memory": [
        "Key messages are structured for strong recall — your audience will remember this ad.",
        "Memory retention is above average — the ad uses effective encoding strategies.",
        "Your ad leverages cognitive anchoring techniques that boost long-term recall.",
        "The information architecture supports natural memory formation patterns.",
    ],
    "low_load": [
        "Clean, low-complexity messaging makes this ad easy to process at a glance.",
        "Your simplified message structure allows effortless comprehension.",
        "Cognitive accessibility is excellent — viewers can grasp your message without mental strain.",
        "The streamlined messaging reduces friction between exposure and understanding.",
    ],
    "positive_emotion": [
        "The ad evokes positive emotional associations that enhance brand perception.",
        "Warm emotional resonance creates favorable connections with your audience.",
        "Positive sentiment drivers in your copy foster trust and likability.",
        "The emotional tone is well-calibrated to create aspirational associations.",
    ],
    "good_flow": [
        "Narrative flow maintains momentum — attention doesn't drop off before the CTA.",
        "The content progression follows a natural cognitive journey from hook to action.",
        "Effective pacing guides the viewer through your message in a satisfying arc.",
    ],
    "baseline": [
        "Your ad has structural elements that provide a solid foundation for optimization.",
        "The core message is clear and can be enhanced with targeted improvements.",
        "There's a workable baseline here with clear opportunities for uplift.",
    ],
}

_WEAKNESS_POOL = {
    "low_engagement": [
        "Engagement is below the threshold for effective ad performance — significant optimization needed.",
        "Current engagement levels suggest the ad may struggle to generate meaningful interaction.",
        "The ad lacks the attention-holding power needed to compete in today's content environment.",
    ],
    "low_attention": [
        "Attention scores indicate viewers may scroll past without fully processing the message.",
        "The opening fails to create sufficient cognitive disruption to capture attention.",
        "Weak initial attention capture means many potential viewers will never see your full message.",
    ],
    "low_memory": [
        "Memory retention is weak — viewers are unlikely to recall your brand or message later.",
        "The ad lacks memorable anchoring elements that support long-term encoding.",
        "Without better memory triggers, your ad impact will fade quickly after exposure.",
    ],
    "high_load": [
        "Cognitive overload detected — the message is too complex for quick processing.",
        "Information density exceeds comfortable processing capacity for most viewers.",
        "Mental effort required to understand this ad will cause many viewers to disengage.",
    ],
    "negative_emotion": [
        "The ad triggers mild negative emotional associations that could hurt brand perception.",
        "Emotional tone may create resistance or discomfort in some audience segments.",
        "The copy lacks warmth — it reads as cold or transactional rather than engaging.",
    ],
    "falling_attention": [
        "Attention drops significantly toward the CTA — viewers disengage before the call to action.",
        "The message loses momentum in the middle, creating a danger zone for viewer dropout.",
        "Content fatigue sets in before the most important part of your ad.",
    ],
}

_SUGGESTION_POOL = {
    "attention": [
        {"title": "Lead With a Pattern Interrupt", "description": "Start with an unexpected statement, counterintuitive claim, or provocative question that breaks the viewer's mental autopilot.", "impact": "high"},
        {"title": "Add a Power Opening", "description": "Use a specific number, surprising statistic, or bold claim in the first line to anchor attention immediately.", "impact": "high"},
        {"title": "Create Visual Contrast", "description": "Use formatting contrasts — bold keywords, line breaks, or emoji — to create visual entry points that catch wandering eyes.", "impact": "medium"},
        {"title": "Use the Curiosity Gap", "description": "Hint at a benefit or insight without revealing it fully, compelling viewers to keep reading.", "impact": "high"},
        {"title": "Front-Load the Value Prop", "description": "Move your strongest benefit to the first 5 words — don't bury the lead.", "impact": "high"},
    ],
    "memory": [
        {"title": "Anchor With Concrete Numbers", "description": "Replace vague claims with specific data points. '10,847 customers' is more memorable than 'thousands of customers'.", "impact": "high"},
        {"title": "Use the Rule of Three", "description": "Group key benefits into exactly three items — the brain naturally encodes triads more effectively.", "impact": "medium"},
        {"title": "Add a Memorable Metaphor", "description": "Compare your product to something familiar and vivid. Metaphors create stronger neural pathways than literal descriptions.", "impact": "medium"},
        {"title": "Create a Sticky Phrase", "description": "Craft a short, rhythmic tagline or phrase that's easy to repeat and recall.", "impact": "high"},
        {"title": "Tell a Micro-Story", "description": "Include a 1-2 sentence narrative with a character, challenge, and resolution to leverage episodic memory.", "impact": "medium"},
    ],
    "emotion": [
        {"title": "Speak to Aspirations", "description": "Frame benefits in terms of who the customer becomes, not just what they get. Identity-based appeals drive deeper engagement.", "impact": "high"},
        {"title": "Add Social Proof With Emotion", "description": "Include a brief customer quote that conveys feeling, not just facts. 'This changed how I work' beats '5-star rated'.", "impact": "medium"},
        {"title": "Use Sensory Language", "description": "Replace abstract words with words that evoke sight, sound, or touch. Sensory language activates more brain regions.", "impact": "medium"},
        {"title": "Create Urgency Without Anxiety", "description": "Use positive urgency ('Join 2,000+ who already started') rather than fear-based pressure.", "impact": "medium"},
        {"title": "Mirror Your Audience's Language", "description": "Use the exact words and phrases your target audience uses to describe their problem. This builds instant rapport.", "impact": "high"},
    ],
    "clarity": [
        {"title": "Cut Jargon, Add Clarity", "description": "Replace every technical term with a plain-English equivalent. If a 12-year-old can't understand it, simplify it.", "impact": "high"},
        {"title": "Shorten Your Sentences", "description": "Break any sentence over 15 words into two. Short sentences are processed 40% faster.", "impact": "high"},
        {"title": "Use the 'So What?' Test", "description": "After each claim, ask 'So what?' for the reader. Make sure you're stating benefits, not features.", "impact": "medium"},
        {"title": "Add White Space", "description": "Break content into shorter paragraphs with visual breathing room. Dense text blocks repel mobile readers.", "impact": "medium"},
    ],
    "conversion": [
        {"title": "Make Your CTA Irresistible", "description": "Replace generic 'Learn More' with specific value — 'Get My Free Report' or 'See My Results' performs 2-3x better.", "impact": "high"},
        {"title": "Add a Risk Reversal", "description": "Include a guarantee, free trial, or 'no credit card needed' to eliminate perceived risk at the decision point.", "impact": "high"},
        {"title": "Create a Deadline", "description": "Add a specific time constraint — real deadlines outperform 'limited time' by 3x in click-through rates.", "impact": "medium"},
        {"title": "Use First-Person CTA", "description": "Change 'Start Your Trial' to 'Start My Trial' — first-person CTAs increase conversion by up to 90%.", "impact": "medium"},
        {"title": "Stack Value Before Asking", "description": "List 3-4 specific things the viewer gets before presenting the CTA. Pre-loaded value increases action.", "impact": "medium"},
    ],
}


def generate_fallback_insights(metrics: dict[str, Any]) -> dict[str, Any]:
    """Generate varied insights using the fallback pool (no LLM needed).

    Randomly selects from categorized pools based on the actual metrics,
    ensuring different results each time while staying relevant.
    """
    engagement = metrics.get("engagement_score", 0.5)
    avg_attention = metrics.get("avg_attention", 0.5)
    avg_memory = metrics.get("avg_memory", 0.5)
    load = metrics.get("cognitive_load", 0.5)
    valence = metrics.get("emotional_valence", 0.0)
    flow = metrics.get("attention_flow", "flat")

    # --- Strengths ---
    strengths = []
    if engagement >= 0.65:
        strengths.append(random.choice(_STRENGTH_POOL["high_engagement"]))
    if avg_attention >= 0.55:
        strengths.append(random.choice(_STRENGTH_POOL["high_attention"]))
    if avg_memory >= 0.5:
        strengths.append(random.choice(_STRENGTH_POOL["high_memory"]))
    if load < 0.5:
        strengths.append(random.choice(_STRENGTH_POOL["low_load"]))
    if valence > 0.15:
        strengths.append(random.choice(_STRENGTH_POOL["positive_emotion"]))
    if flow in ("rising", "u_shaped"):
        strengths.append(random.choice(_STRENGTH_POOL["good_flow"]))
    if not strengths:
        strengths.append(random.choice(_STRENGTH_POOL["baseline"]))
    # Pick 2-3 strengths max
    random.shuffle(strengths)
    strengths = strengths[:random.randint(2, min(3, len(strengths)))]

    # --- Weaknesses ---
    weaknesses = []
    if engagement < 0.55:
        weaknesses.append(random.choice(_WEAKNESS_POOL["low_engagement"]))
    if avg_attention < 0.5:
        weaknesses.append(random.choice(_WEAKNESS_POOL["low_attention"]))
    if avg_memory < 0.45:
        weaknesses.append(random.choice(_WEAKNESS_POOL["low_memory"]))
    if load > 0.6:
        weaknesses.append(random.choice(_WEAKNESS_POOL["high_load"]))
    if valence < -0.15:
        weaknesses.append(random.choice(_WEAKNESS_POOL["negative_emotion"]))
    if flow == "falling":
        weaknesses.append(random.choice(_WEAKNESS_POOL["falling_attention"]))
    # Pick 1-2 weaknesses max
    random.shuffle(weaknesses)
    weaknesses = weaknesses[:random.randint(1, min(2, max(1, len(weaknesses))))]

    # --- Suggestions ---
    # Pick from categories based on what needs improvement
    suggestion_categories = []
    if avg_attention < 0.6:
        suggestion_categories.append("attention")
    if avg_memory < 0.55:
        suggestion_categories.append("memory")
    if valence < 0.2:
        suggestion_categories.append("emotion")
    if load > 0.5:
        suggestion_categories.append("clarity")
    if engagement < 0.8:
        suggestion_categories.append("conversion")

    if not suggestion_categories:
        suggestion_categories = ["conversion", "attention", "memory"]

    suggestions = []
    used_titles = set()
    random.shuffle(suggestion_categories)
    for cat in suggestion_categories[:3]:
        pool = _SUGGESTION_POOL.get(cat, _SUGGESTION_POOL["attention"])
        candidates = [s for s in pool if s["title"] not in used_titles]
        if candidates:
            pick = random.choice(candidates)
            used_titles.add(pick["title"])
            suggestions.append({**pick, "category": cat})

    # Ensure at least 2 suggestions
    while len(suggestions) < 2:
        cat = random.choice(list(_SUGGESTION_POOL.keys()))
        candidates = [s for s in _SUGGESTION_POOL[cat] if s["title"] not in used_titles]
        if candidates:
            pick = random.choice(candidates)
            used_titles.add(pick["title"])
            suggestions.append({**pick, "category": cat})

    return {
        "strengths": strengths,
        "weaknesses": weaknesses,
        "suggestions": suggestions,
    }
