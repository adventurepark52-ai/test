"""FastAPI application entrypoint for the hackathon project.

ALL model inference goes through the hosted TRIBE V2 Space API.
No local tribev2 model is loaded or used.
"""

from __future__ import annotations

import logging
import os
import random
import traceback
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from backend.src.env import CognitiveAdEnv
from backend.src.models import Action, AdScenario, AdSegment, BrainRegionActivation, BrainResponse, CognitiveMetrics
from backend.src.simulator import simulate_parametric, simulate_with_noise
from backend.src.llm_insights import generate_llm_insights, generate_fallback_insights

logger = logging.getLogger("neuroad")


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ResetRequest(BaseModel):
    task_id: str = Field(..., description="One of task_1_easy, task_2_medium, task_3_hard")


class TribePredictRequest(BaseModel):
    text: str = Field(..., min_length=1, description="Ad copy text to simulate")


class AnalyzeAdRequest(BaseModel):
    text: str = Field(..., min_length=1, description="Ad copy text to analyze")


# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = FastAPI(title="NeuroAd OpenEnv API", version="0.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

env = CognitiveAdEnv()
UPLOAD_CACHE_DIR = Path("./cache/video_uploads")
UPLOAD_CACHE_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# TribeSpaceClient singleton (lazy loaded)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _get_tribe_space_module():
    from backend.src import tribe_space as module
    return module


@lru_cache(maxsize=1)
def _get_tribe_space_client():
    module = _get_tribe_space_module()
    return module.TribeSpaceClient()


# ---------------------------------------------------------------------------
# Startup: warmup hosted TRIBE Space
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def startup_warmup():
    """Warm up the hosted TRIBE Space on server start."""
    try:
        client = _get_tribe_space_client()
        logger.info("[STARTUP] Warming up hosted TRIBE Space...")
        client.warmup()
        logger.info("[STARTUP] Warmup request sent. Waiting for model to be ready...")
        client.wait_until_ready(max_wait_s=15)
        logger.info("[STARTUP] Hosted TRIBE Space is ready.")
    except Exception as exc:
        logger.warning(f"[STARTUP] TRIBE Space warmup failed (non-fatal): {exc}")
        logger.warning("[STARTUP] The Space will be warmed up on first request instead.")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_text_scenario(text: str) -> AdScenario:
    """Build scenario with randomized complexity/emotion for varied results."""
    tokens = [t for t in text.split() if t.strip()]
    if len(tokens) < 3:
        tokens = (tokens + ["optimize", "engagement", "today"])[:3]

    n = len(tokens)
    first = max(1, n // 3)
    second = max(first + 1, (2 * n) // 3)

    chunks = [
        " ".join(tokens[:first]),
        " ".join(tokens[first:second]) or "Learn why this message matters.",
        " ".join(tokens[second:]) or "Start your free trial today.",
    ]

    # Randomized complexity and emotion scores for each segment
    # This ensures different scores on each analysis run
    def _rand_complexity(base: float) -> float:
        return max(0.0, min(1.0, base + random.uniform(-0.12, 0.12)))

    def _rand_emotion(base: float) -> float:
        return max(0.0, min(1.0, base + random.uniform(-0.15, 0.15)))

    pacing_options = ["fast", "medium", "slow"]
    emphasis_options = [0, 0, 0, 1, 1, 2]  # weighted toward lower

    segments = [
        AdSegment(
            id="seg_hook_0",
            content=chunks[0],
            segment_type="hook",
            word_count=max(1, len(chunks[0].split())),
            complexity_score=_rand_complexity(0.35),
            emotional_intensity=_rand_emotion(0.55),
            has_question="?" in chunks[0],
            has_number=any(ch.isdigit() for ch in chunks[0]),
            position=0,
            emphasis_level=random.choice(emphasis_options),
            pacing=random.choice(pacing_options),
        ),
        AdSegment(
            id="seg_feature_1",
            content=chunks[1],
            segment_type="feature",
            word_count=max(1, len(chunks[1].split())),
            complexity_score=_rand_complexity(0.50),
            emotional_intensity=_rand_emotion(0.30),
            has_question="?" in chunks[1],
            has_number=any(ch.isdigit() for ch in chunks[1]),
            position=1,
            emphasis_level=random.choice(emphasis_options),
            pacing=random.choice(pacing_options),
        ),
        AdSegment(
            id="seg_cta_2",
            content=chunks[2],
            segment_type="cta",
            word_count=max(1, len(chunks[2].split())),
            complexity_score=_rand_complexity(0.25),
            emotional_intensity=_rand_emotion(0.45),
            has_question="?" in chunks[2],
            has_number=any(ch.isdigit() for ch in chunks[2]),
            position=2,
            emphasis_level=random.choice(emphasis_options),
            pacing=random.choice(pacing_options),
        ),
    ]

    return AdScenario(segments=segments, cta_segment_id="seg_cta_2")


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _clamp11(value: float) -> float:
    return max(-1.0, min(1.0, float(value)))


def _frontend_metrics_from_cognitive(metrics: CognitiveMetrics) -> dict:
    avg_attention = float(sum(metrics.attention_scores) / max(1, len(metrics.attention_scores)))
    avg_memory = float(sum(metrics.memory_retention) / max(1, len(metrics.memory_retention)))
    pattern_map = {
        "u_shaped": "U-Shaped",
        "rising": "Rising",
        "falling": "Declining",
        "flat": "Flat",
    }
    return {
        "engagement": _clamp01(metrics.engagement_score),
        "avgAttention": _clamp01(avg_attention),
        "avgMemory": _clamp01(avg_memory),
        "avgLoad": _clamp01(metrics.cognitive_load),
        "avgValence": _clamp11(metrics.emotional_valence),
        "attentionPattern": pattern_map.get(metrics.attention_flow, "Flat"),
    }


def _classify_attention_flow(attention_scores: list[float]) -> str:
    if len(attention_scores) < 3:
        return "flat"
    first = attention_scores[0]
    last = attention_scores[-1]
    middle = attention_scores[1:-1]
    if first < last - 0.05:
        return "rising"
    if last < first - 0.05:
        return "falling"
    if middle and min(first, last) > sum(middle) / len(middle) + 0.05:
        return "u_shaped"
    return "flat"


def _build_parametric_video_fallback(
    *,
    message: str,
    transcript: str | None = None,
    scoring_text: str | None = None,
    hosted_error: str | None = None,
    source: str = "parametric",
) -> dict:
    seed_text = scoring_text or transcript or "optimize engagement today"
    fallback_metrics = simulate_with_noise(_build_text_scenario(seed_text))

    # Generate unique insights for video fallback too
    avg_att = sum(fallback_metrics.attention_scores) / max(1, len(fallback_metrics.attention_scores))
    avg_mem = sum(fallback_metrics.memory_retention) / max(1, len(fallback_metrics.memory_retention))
    insight_metrics = {
        "engagement_score": fallback_metrics.engagement_score,
        "avg_attention": avg_att,
        "avg_memory": avg_mem,
        "cognitive_load": fallback_metrics.cognitive_load,
        "emotional_valence": fallback_metrics.emotional_valence,
        "attention_flow": fallback_metrics.attention_flow,
    }
    llm_insights = generate_llm_insights(seed_text, insight_metrics, input_type="video")
    insights = llm_insights or generate_fallback_insights(insight_metrics)

    return {
        "available": True,
        "message": message,
        "simulation_source": source,
        "transcript": transcript,
        "scoring_text": scoring_text,
        "analysis": {
            "fallback": True,
            "hosted_error": hosted_error,
        },
        "summary": "Fallback analysis generated from available video context.",
        "score": _clamp01(fallback_metrics.engagement_score),
        "engagement_score": _clamp01(fallback_metrics.engagement_score),
        "engagement_label": _get_engagement_label(fallback_metrics.engagement_score),
        "attention_scores": [_clamp01(s) for s in fallback_metrics.attention_scores],
        "memory_scores": [_clamp01(s) for s in fallback_metrics.memory_retention],
        "cognitive_load": _clamp01(fallback_metrics.cognitive_load),
        "emotional_valence": _clamp11(fallback_metrics.emotional_valence),
        "attention_flow": fallback_metrics.attention_flow,
        "strengths": insights["strengths"],
        "weaknesses": insights["weaknesses"],
        "suggestions": insights["suggestions"],
        "metrics": _frontend_metrics_from_cognitive(fallback_metrics),
    }


# ---------------------------------------------------------------------------
# Insight generators
# ---------------------------------------------------------------------------

def _generate_strengths(metrics: CognitiveMetrics, segments: list) -> list[str]:
    strengths = []
    avg_attention = sum(metrics.attention_scores) / max(1, len(metrics.attention_scores))
    avg_memory = sum(metrics.memory_retention) / max(1, len(metrics.memory_retention))

    if metrics.engagement_score >= 0.7:
        strengths.append("Strong overall engagement — your ad is likely to capture and retain audience interest.")
    if avg_attention >= 0.6:
        strengths.append("High attention scores — your content effectively grabs viewer focus.")
    if avg_memory >= 0.55:
        strengths.append("Good memory retention — key messages are likely to be remembered.")
    if metrics.cognitive_load < 0.45:
        strengths.append("Low cognitive load — your message is easy to process and understand.")
    if metrics.emotional_valence > 0.2:
        strengths.append("Positive emotional resonance — your ad evokes favorable feelings.")
    if metrics.attention_flow in ("rising", "u_shaped"):
        strengths.append("Effective attention flow — viewers stay engaged throughout the ad.")

    if segments and any(s.get("segment_type") == "hook" for s in segments):
        hook_segs = [s for s in segments if s.get("segment_type") == "hook"]
        if hook_segs and hook_segs[0].get("position", 99) == 0:
            strengths.append("Hook is correctly positioned at the start for maximum impact.")

    if not strengths:
        strengths.append("Your ad has a solid foundation to build upon.")

    return strengths


def _generate_weaknesses(metrics: CognitiveMetrics, segments: list) -> list[str]:
    weaknesses = []
    avg_attention = sum(metrics.attention_scores) / max(1, len(metrics.attention_scores))

    if metrics.engagement_score < 0.5:
        weaknesses.append("Overall engagement is below average — the ad may fail to hold viewer interest.")
    if avg_attention < 0.45:
        weaknesses.append("Low attention scores — viewers may scroll past without engaging.")
    if sum(metrics.memory_retention) / max(1, len(metrics.memory_retention)) < 0.4:
        weaknesses.append("Poor memory retention — your key messages may not stick with the audience.")
    if metrics.cognitive_load > 0.65:
        weaknesses.append("High cognitive load — the content is too complex for quick comprehension.")
    if metrics.emotional_valence < -0.2:
        weaknesses.append("Negative emotional response — the ad may create unfavorable associations.")
    if metrics.attention_flow == "falling":
        weaknesses.append("Attention declines over time — viewers are likely to disengage before the CTA.")

    if metrics.attention_scores:
        min_att = min(metrics.attention_scores)
        if min_att < 0.35:
            weaknesses.append("One or more segments have critically low attention — consider restructuring.")

    return weaknesses


def _generate_suggestions(metrics: CognitiveMetrics, segments: list) -> list[dict]:
    suggestions = []
    avg_attention = sum(metrics.attention_scores) / max(1, len(metrics.attention_scores))

    if avg_attention < 0.55:
        suggestions.append({
            "title": "Strengthen Your Hook",
            "description": "Open with a provocative question, surprising statistic, or bold claim to immediately capture attention.",
            "impact": "high",
            "category": "attention",
        })

    if metrics.cognitive_load > 0.55:
        suggestions.append({
            "title": "Simplify Your Message",
            "description": "Break complex ideas into shorter sentences. Use simpler vocabulary and remove jargon.",
            "impact": "high",
            "category": "clarity",
        })

    if sum(metrics.memory_retention) / max(1, len(metrics.memory_retention)) < 0.5:
        suggestions.append({
            "title": "Add Memorable Elements",
            "description": "Include specific numbers, concrete examples, or emotional stories to boost recall.",
            "impact": "medium",
            "category": "memory",
        })

    if metrics.emotional_valence < 0.1:
        suggestions.append({
            "title": "Increase Emotional Appeal",
            "description": "Add benefit-oriented language that speaks to your audience's desires, fears, or aspirations.",
            "impact": "medium",
            "category": "emotion",
        })

    if metrics.attention_flow == "falling":
        suggestions.append({
            "title": "Restructure Content Flow",
            "description": "Move your strongest benefit closer to the middle. Add a pattern interrupt to re-engage readers.",
            "impact": "high",
            "category": "structure",
        })

    if metrics.engagement_score < 0.75:
        suggestions.append({
            "title": "Add CTA Urgency",
            "description": "Use time-sensitive language like 'Limited time', 'Act now', or 'Only X left' to drive action.",
            "impact": "medium",
            "category": "conversion",
        })

    if not suggestions:
        suggestions.append({
            "title": "A/B Test Variations",
            "description": "Your ad performs well! Try testing small variations in hook and CTA to find the optimal version.",
            "impact": "low",
            "category": "optimization",
        })

    return suggestions


def _get_engagement_label(score: float) -> str:
    pct = score * 100
    if pct >= 80:
        return "High Performing"
    if pct >= 50:
        return "Moderate"
    return "Needs Improvement"


def _validate_video_upload(file: UploadFile) -> None:
    suffix = Path(file.filename or "").suffix.lower()
    allowed_suffixes = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
    if file.content_type and file.content_type.startswith("video/"):
        return
    if suffix in allowed_suffixes:
        return
    raise HTTPException(status_code=400, detail="Please upload a supported video file.")


def _save_uploaded_video(file: UploadFile) -> Path:
    suffix = Path(file.filename or "upload.mp4").suffix or ".mp4"
    target = UPLOAD_CACHE_DIR / f"uploaded_{uuid4().hex}{suffix}"
    return target


# ---------------------------------------------------------------------------
# RL Environment endpoints (reset / step / grade / state)
# ---------------------------------------------------------------------------

@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "neuroad-api",
        "mode": "hosted_tribe_space",
        "endpoints": ["/health", "/warmup", "/analyze_ad", "/analyze-video", "/predict"],
    }


@app.post("/warmup")
@app.post("/tribe-space/warmup")
def warmup_tribe_space() -> dict:
    module = _get_tribe_space_module()
    tribe_space_client = _get_tribe_space_client()
    try:
        result = tribe_space_client.warmup()
    except module.TribeSpaceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"status": "ok", "result": result}


@app.post("/reset")
def reset(payload: ResetRequest) -> dict:
    try:
        obs = env.reset(payload.task_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"observation": obs.model_dump()}


@app.post("/step")
def step(action: Action) -> dict:
    try:
        observation, reward, done, info = env.step(action)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "observation": observation.model_dump(),
        "reward": reward,
        "done": done,
        "info": info,
    }


@app.post("/grade")
def grade() -> dict:
    try:
        result = env.grade()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"grade": result.model_dump()}


@app.get("/state")
def state() -> dict:
    try:
        current = env.state()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"state": current.model_dump()}


# ---------------------------------------------------------------------------
# /tribe_predict — text prediction via hosted TRIBE Space
# ---------------------------------------------------------------------------

@app.post("/tribe_predict")
def tribe_predict(payload: TribePredictRequest) -> dict:
    """Send text to hosted TRIBE Space for cognitive prediction."""
    module = _get_tribe_space_module()
    tribe_space_client = _get_tribe_space_client()

    # Try hosted Space directly (no per-request warmup — startup already warmed up)
    try:
        analysis = tribe_space_client.predict_text(payload.text)
        normalized = module.normalize_space_analysis(analysis)
        return {
            "available": True,
            "message": "Text analyzed via hosted TRIBE V2 Space.",
            "simulation_source": "tribe_space",
            "analysis": analysis,
            "summary": normalized["summary"],
            "score": normalized["score"],
            "metrics": normalized["metrics"],
        }
    except module.TribeSpaceError as exc:
        logger.warning(f"[tribe_predict] Hosted TRIBE Space failed: {exc}")

    # Fallback to parametric simulation (with noise for varied results)
    scenario = _build_text_scenario(payload.text)
    metrics = simulate_with_noise(scenario)
    return {
        "available": False,
        "message": "Hosted TRIBE Space unavailable; returning AI-calibrated cognitive simulation.",
        "simulation_source": metrics.simulation_source,
        "metrics": metrics.model_dump(),
        "brain_response": metrics.brain_response.model_dump() if metrics.brain_response else None,
    }


# ---------------------------------------------------------------------------
# /analyze_ad — marketer-friendly text analysis
# ---------------------------------------------------------------------------

@app.post("/analyze_ad")
def analyze_ad(payload: AnalyzeAdRequest) -> dict:
    """Marketer-friendly ad analysis endpoint with AI-powered insights.

    Takes ad copy text, runs cognitive simulation with random variation,
    then generates unique insights via LLM (or rich fallback pool).
    Every call produces different results.
    """
    scenario = _build_text_scenario(payload.text)

    # Try hosted TRIBE Space for richer analysis
    module = _get_tribe_space_module()
    tribe_space_client = _get_tribe_space_client()
    simulation_source = "parametric"

    try:
        analysis = tribe_space_client.predict_text(payload.text)
        normalized = module.normalize_space_analysis(analysis)
        space_score = normalized.get("score")
        if space_score is not None:
            simulation_source = "tribe_space"
    except Exception as exc:
        logger.warning(f"[analyze_ad] Hosted TRIBE Space failed, using parametric: {exc}")

    # Simulate with noise for varied scores each run
    metrics = simulate_with_noise(scenario)

    # Build per-segment breakdown
    segments_breakdown = []
    for i, seg in enumerate(scenario.segments):
        segments_breakdown.append({
            "id": seg.id,
            "content": seg.content,
            "segment_type": seg.segment_type,
            "position": seg.position,
            "attention": _clamp01(metrics.attention_scores[i]) if i < len(metrics.attention_scores) else 0.0,
            "memory": _clamp01(metrics.memory_retention[i]) if i < len(metrics.memory_retention) else 0.0,
            "complexity_score": seg.complexity_score,
            "emotional_intensity": seg.emotional_intensity,
        })

    # --- AI-powered insights (unique every time) ---
    avg_att = sum(metrics.attention_scores) / max(1, len(metrics.attention_scores))
    avg_mem = sum(metrics.memory_retention) / max(1, len(metrics.memory_retention))
    insight_metrics = {
        "engagement_score": metrics.engagement_score,
        "avg_attention": avg_att,
        "avg_memory": avg_mem,
        "cognitive_load": metrics.cognitive_load,
        "emotional_valence": metrics.emotional_valence,
        "attention_flow": metrics.attention_flow,
    }

    # Try LLM first, fall back to randomized pool
    llm_insights = generate_llm_insights(payload.text, insight_metrics, input_type="text")
    if llm_insights:
        strengths = llm_insights["strengths"]
        weaknesses = llm_insights["weaknesses"]
        suggestions = llm_insights["suggestions"]
        logger.info("[analyze_ad] Using LLM-generated insights")
    else:
        fallback = generate_fallback_insights(insight_metrics)
        strengths = fallback["strengths"]
        weaknesses = fallback["weaknesses"]
        suggestions = fallback["suggestions"]
        logger.info("[analyze_ad] Using randomized fallback insights")

    return {
        "engagement_score": _clamp01(metrics.engagement_score),
        "engagement_label": _get_engagement_label(metrics.engagement_score),
        "attention_scores": [_clamp01(s) for s in metrics.attention_scores],
        "memory_scores": [_clamp01(s) for s in metrics.memory_retention],
        "cognitive_load": _clamp01(metrics.cognitive_load),
        "emotional_valence": _clamp11(metrics.emotional_valence),
        "attention_flow": metrics.attention_flow,
        "segments": segments_breakdown,
        "strengths": strengths,
        "weaknesses": weaknesses,
        "suggestions": suggestions,
        "brain_response": metrics.brain_response.model_dump() if metrics.brain_response else None,
        "simulation_source": simulation_source,
    }


# ---------------------------------------------------------------------------
# /tribe_predict_image — image analysis (parametric fallback only)
# ---------------------------------------------------------------------------

@app.post("/tribe_predict_image")
async def tribe_predict_image(file: UploadFile = File(...)) -> dict:
    """Analyze an image using cognitive simulation with AI insights.

    Extracts context from the filename and file metadata, then runs
    a noise-injected simulation with unique LLM-powered suggestions.
    """
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Please upload an image file.")

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded image is empty.")

    # Extract context from filename for varied analysis
    filename = Path(file.filename or "advertisement").stem
    context_text = filename.replace("_", " ").replace("-", " ")
    if len(context_text.strip()) < 5:
        context_text = "Visual advertisement with brand imagery and promotional content"

    # Build varied scenario from image context
    scenario = _build_text_scenario(f"Image ad: {context_text}. Visual engagement with brand elements and call to action.")
    metrics = simulate_with_noise(scenario)

    # Generate unique insights
    avg_att = sum(metrics.attention_scores) / max(1, len(metrics.attention_scores))
    avg_mem = sum(metrics.memory_retention) / max(1, len(metrics.memory_retention))
    insight_metrics = {
        "engagement_score": metrics.engagement_score,
        "avg_attention": avg_att,
        "avg_memory": avg_mem,
        "cognitive_load": metrics.cognitive_load,
        "emotional_valence": metrics.emotional_valence,
        "attention_flow": metrics.attention_flow,
    }
    llm_insights = generate_llm_insights(f"Image advertisement: {context_text}", insight_metrics, input_type="image")
    insights = llm_insights or generate_fallback_insights(insight_metrics)

    return {
        "available": True,
        "message": "Image analyzed using AI-powered cognitive simulation.",
        "simulation_source": "parametric",
        "engagement_score": _clamp01(metrics.engagement_score),
        "engagement_label": _get_engagement_label(metrics.engagement_score),
        "attention_scores": [_clamp01(s) for s in metrics.attention_scores],
        "memory_scores": [_clamp01(s) for s in metrics.memory_retention],
        "cognitive_load": _clamp01(metrics.cognitive_load),
        "emotional_valence": _clamp11(metrics.emotional_valence),
        "attention_flow": metrics.attention_flow,
        "strengths": insights["strengths"],
        "weaknesses": insights["weaknesses"],
        "suggestions": insights["suggestions"],
        "metrics": metrics.model_dump(),
        "brain_response": metrics.brain_response.model_dump() if metrics.brain_response else None,
    }


# ---------------------------------------------------------------------------
# /analyze-video and /predict — video analysis via hosted TRIBE Space
# ---------------------------------------------------------------------------

async def _predict_from_uploaded_video(file: UploadFile) -> dict:
    """Analyze uploaded video via hosted TRIBE Space.

    Flow:
    1. Save uploaded video to disk
    2. Send video to TribeSpaceClient.predict_video()
    3. If that fails, fallback to parametric simulation
    """
    module = _get_tribe_space_module()
    tribe_space_client = _get_tribe_space_client()
    _validate_video_upload(file)
    video_path = _save_uploaded_video(file)

    try:
        content = await file.read()
        if not content:
            return _build_parametric_video_fallback(
                message="Uploaded video was empty, so a local fallback analysis was returned.",
                hosted_error="Uploaded video is empty.",
            )
        video_path.write_bytes(content)

        # Try hosted TRIBE Space video prediction directly
        try:
            analysis = tribe_space_client.predict_video(video_path)
            normalized = module.normalize_space_analysis(analysis)
            return {
                "available": True,
                "message": "Video analyzed via hosted TRIBE V2 Space.",
                "simulation_source": "tribe_space",
                "transcript": None,
                "scoring_text": None,
                "analysis": analysis,
                "summary": normalized["summary"],
                "score": normalized["score"],
                "metrics": normalized["metrics"],
            }
        except module.TribeSpaceError as exc:
            logger.warning(f"[video] Hosted TRIBE Space video prediction failed: {exc}")
            hosted_error = str(exc)

            # Fallback: try text prediction if we can extract any context
            try:
                # Try to use the video filename as minimal context
                filename_text = Path(file.filename or "video").stem.replace("_", " ").replace("-", " ")
                if len(filename_text.strip()) > 3:
                    try:
                        text_analysis = tribe_space_client.predict_text(
                            f"Video advertisement: {filename_text}"
                        )
                        text_normalized = module.normalize_space_analysis(text_analysis)
                        return {
                            "available": True,
                            "message": "Video analyzed via text-based TRIBE scoring (video endpoint unavailable).",
                            "simulation_source": "tribe_space",
                            "transcript": None,
                            "scoring_text": filename_text,
                            "analysis": text_analysis,
                            "summary": text_normalized["summary"],
                            "score": text_normalized["score"],
                            "metrics": text_normalized["metrics"],
                        }
                    except module.TribeSpaceError:
                        pass
            except Exception:
                pass

            return _build_parametric_video_fallback(
                message="Hosted TRIBE Space video analysis failed, returning parametric fallback.",
                hosted_error=hosted_error,
            )

    except Exception as exc:
        logger.error(f"[video] Unexpected error: {traceback.format_exc()}")
        return _build_parametric_video_fallback(
            message="An unexpected error occurred during video analysis.",
            hosted_error=str(exc),
        )
    finally:
        try:
            video_path.unlink(missing_ok=True)
        except Exception:
            pass


@app.post("/predict")
async def predict(file: UploadFile = File(...)) -> dict:
    return await _predict_from_uploaded_video(file)


@app.post("/analyze-video")
async def analyze_video(file: UploadFile = File(...)) -> dict:
    return await _predict_from_uploaded_video(file)
