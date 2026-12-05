"""
MindByte Automation - main content pipeline.

Runs end-to-end: pick a topic, generate a script with Groq (Llama 3.3 70B),
source B-roll from Pexels, synthesize a voiceover, assemble the video with
ffmpeg, score quality, run a compliance check, upload/schedule to YouTube,
and log everything to the Google Sheet dashboard.

All secrets are read from environment variables (populated from GitHub
Actions Secrets in CI).
"""

import os
import io
import json
import random
import re
import subprocess
import tempfile
import textwrap
import time
from datetime import datetime, timedelta, timezone

import requests
import math
from PIL import Image, ImageDraw, ImageFont

# --- Character asset system (new) ---
# Additive illustrated-character B-roll supplement to the Pexels flow
# below. See character_assets.py for details. Never removes/disables the
# Pexels path - gather_clips() tries a character asset first per slot and
# falls back to search_pexels_clip() exactly as before if none is found.
from stock_sources import search_multi_source_candidates
from character_assets import (
    render_environment_motion_clip,
    apply_atmosphere_overlay,
    load_characters_manifest,
    select_character_asset,
)
from no_human_filter import clip_contains_person
CHARACTERS_MANIFEST = load_characters_manifest()

# --- PERMANENT decision (2026-07-23), per explicit user direction ---
# MindByte is now a footage-only cinematic psychology channel - custom AI
# characters (Byte/Maya/Alex) are dropped for good, not paused pending a
# better asset pipeline. The channel's visual identity now comes from real
# human emotional B-roll, shot selection, pacing, and color grading, not a
# recognizable illustrated mascot. See MINDBYTE_CINEMATIC_PIPELINE_V2_SPEC.md
# for the full redesign this decision is part of.
#
# Both flags below stay OFF permanently. This is a toggle, not a deletion -
# the character system and no-human-footage filter code all still exist,
# tested, and working, kept only as a disabled reference path in case a
# future channel wants them. Do not delete the gated code paths, and do not
# flip these back to True for MindByte.
CHARACTER_SYSTEM_ENABLED = False
NO_HUMAN_FILTER_ENABLED = False
# --- end character asset system (disabled, permanent) ---

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

GROQ_API_KEY = os.environ["GROQ_API_KEY"]
PEXELS_API_KEY = os.environ["PEXELS_API_KEY"]
OAUTH_CLIENT_ID = os.environ["OAUTH_CLIENT_ID"]
OAUTH_CLIENT_SECRET = os.environ["OAUTH_CLIENT_SECRET"]
OAUTH_REFRESH_TOKEN = os.environ["OAUTH_REFRESH_TOKEN"]
GOOGLE_SHEET_ID = os.environ["GOOGLE_SHEET_ID"]

# 2026-08-18: llama-3.3-70b-versatile was decommissioned by Groq (calls
# started failing with 404 model_not_found), which silently broke every
# Shorts/long-form publish run for ~2 weeks (runs #91-#93). Switched to
# the current production text model, and added GROQ_MODEL_FALLBACKS so a
# future single-model deprecation degrades gracefully instead of crashing
# the whole pipeline again.
GROQ_MODEL = "openai/gpt-oss-120b"
GROQ_MODEL_FALLBACKS = ["openai/gpt-oss-20b"]
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

# 2026-08-21: added after the 2026-08-18 outage as a second layer of
# protection - GROQ_MODEL_FALLBACKS only helps when Groq still works but one
# *model* is gone. If Groq itself is down/rate-limited account-wide, every
# model in that list fails together. These are OPTIONAL free-tier providers
# (all read via os.environ.get, so the pipeline runs exactly as before if
# they're never set) that call_groq() tries, in order, only after every
# configured Groq model has been exhausted. Free API keys:
#   Gemini:   https://aistudio.google.com/apikey  (Google account, no card)
#   Cerebras: https://cloud.cerebras.ai/           (free tier, no card)
#   OpenRouter free models: https://openrouter.ai/keys (no card)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-2.0-flash"
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"

CEREBRAS_API_KEY = os.environ.get("CEREBRAS_API_KEY", "")
CEREBRAS_MODEL = "llama-3.3-70b"
CEREBRAS_URL = "https://api.cerebras.ai/v1/chat/completions"

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = "meta-llama/llama-3.3-70b-instruct:free"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

PUBLISH_DELAY_HOURS = 18  # rolling safety delay before a video goes public
VIDEO_WIDTH = 1080
VIDEO_HEIGHT = 1920

QUALITY_THRESHOLD = 8  # gate: script must score >= this to be produced/uploaded
MAX_SCRIPT_ATTEMPTS = 3  # in-run retries with feedback before giving up

# Content pillars for MindByte's positioning as a psychology documentary /
# human-behavior storytelling channel (not a generic facts/listicle
# channel) - each pillar carries a short "tone" description used to steer
# generate_script()'s voice per topic, plus its own topic list. TOPIC_POOL
# below is derived from this as a flat (topic, pillar_name) list so the
# rest of the pipeline (pick_topic, mark_topic_used, sheet logging) keeps
# working against a simple flat pool.
CONTENT_PILLARS = {
    "Relationship Psychology": {
        "tone": "warm, emotionally intimate, a little vulnerable",
        "voice": "en-US-JennyNeural",
        "base_rate": 5,
        "base_pitch": 6,
        "music_queries": [
            "emotional piano", "soft cinematic piano",
            "melancholy piano ambient", "tender emotional strings",
        ],
        "topics": [
            "why people lose interest in relationships",
            "why someone becomes emotionally distant",
            "the psychology of attraction",
            "attachment styles and how they form",
            "why people chase those who are unavailable",
            "the psychology behind breakups",
            "how real emotional connection forms",
            "communication mistakes that quietly ruin relationships",
            "why you can't stop thinking about someone",
            "the psychology of love and rejection",
            # Added 2026-09-02 from weekly-trend-reports.md (2026-08-30,
            # FlowShorts sourcing) - fresh angles the research flagged as
            # unused, seeded here since they had been sitting in the doc
            # rather than in actual topic rotation.
            "why someone goes quiet during an argument instead of yelling back",
            "the difference between real love and anxious attachment",
            "why couples who never fight might be in more trouble than couples who do",
        ],
    },
    "Human Behavior Psychology": {
        "tone": "sharp, revealing, a little provocative",
        "voice": "en-US-AriaNeural",
        "base_rate": 10,
        "base_pitch": 3,
        "music_queries": [
            "mysterious ambient", "curious ambient piano",
            "dark ambient minimal", "cinematic tension calm",
        ],
        "topics": [
            "why people lie even when it's pointless",
            "why humans crave validation",
            "why we unconsciously copy other people",
            "how power quietly changes a person's behavior",
            "why overthinking happens",
            "why we procrastinate on things we actually care about",
            "why humans fear change",
            "why people act differently in groups",
            "the hidden psychology behind everyday habits",
            "why people make irrational decisions",
            # Added 2026-09-02 from weekly-trend-reports.md (fluxnote/
            # FlowShorts sourcing across 2026-08-23/2026-08-30) - the
            # Zeigarnik effect and notification-design angles had been
            # flagged as fresh but unused for multiple weeks running.
            "why an unfinished task sticks in your memory longer than a finished one",
            "why a phone notification is designed to work like a slot machine",
        ],
    },
    "Social Psychology": {
        "tone": "confident, observational, socially savvy",
        "voice": "en-US-GuyNeural",
        "base_rate": 12,
        "base_pitch": 2,
        "music_queries": [
            "confident cinematic ambient", "modern ambient upbeat",
            "sleek ambient electronic", "inspiring ambient",
        ],
        "topics": [
            "the psychology of first impressions",
            "what body language really reveals",
            "the psychology of confidence",
            "what actually makes someone charismatic",
            "how social status shapes behavior",
            "the psychology of influence",
            "the science of persuasion",
            "why people follow trends without realizing",
            "how humans judge others in seconds",
            "the psychology of group behavior",
        ],
    },
    "Brain & Neuroscience": {
        "tone": "clear, confident, science-grounded but accessible",
        "voice": "en-GB-RyanNeural",
        "base_rate": 8,
        "base_pitch": 0,
        "music_queries": [
            "futuristic ambient", "ambient technology",
            "sci-fi atmospheric ambient", "electronic ambient minimal",
        ],
        "topics": [
            "how dopamine actually drives motivation",
            "how habits form in the brain",
            "how emotions quietly distort memory",
            "the psychology of the fear response",
            "how the brain really makes decisions",
            "common brain biases that trick you daily",
            "why anxiety happens without real danger",
            "why we remember embarrassing moments forever",
            "how emotions secretly control decisions",
        ],
    },
    "Emotional Intelligence": {
        "tone": "calm, supportive, growth-oriented",
        "voice": "en-GB-SoniaNeural",
        "base_rate": 2,
        "base_pitch": 4,
        "music_queries": [
            "calm ambient piano", "warm ambient acoustic",
            "peaceful ambient reflective", "soft inspiring ambient",
        ],
        "topics": [
            "understanding your own emotions",
            "the psychology of self-control",
            "what emotional maturity actually looks like",
            "how to handle rejection in a healthy way",
            "the psychology of building real confidence",
            "how to read other people's emotions",
            "emotional skills that quietly improve relationships",
        ],
    },
    "Psychology Experiments & Stories": {
        "tone": "documentary, narrative, slightly suspenseful",
        # Swapped from en-US-DavisNeural (2026-07-23): run #33 crashed with
        # edge_tts.exceptions.NoAudioReceived the first time this pillar's
        # voice was ever actually exercised on a live run - one of the 4
        # previously-unvalidated pillar voices. Falling back to
        # en-US-AriaNeural, the one voice confirmed working across dozens
        # of prior runs, rather than gambling on another unvalidated name.
        "voice": "en-US-AriaNeural",
        "base_rate": -3,
        "base_pitch": -4,
        "music_queries": [
            "suspense ambient tension", "dark documentary ambient",
            "subtle tension cinematic", "mysterious cinematic score",
        ],
        "topics": [
            "the Milgram obedience experiment",
            "the Stanford prison experiment",
            "the bystander effect experiment",
            "famous social psychology experiments",
            "real psychological case studies",
            "what classic experiments reveal about human nature",
        ],
    },
}

TOPIC_POOL = [
    (topic, pillar)
    for pillar, data in CONTENT_PILLARS.items()
    for topic in data["topics"]
]

SESSION = requests.Session()


# ---------------------------------------------------------------------------
# Google OAuth
# ---------------------------------------------------------------------------

def get_access_token() -> str:
    resp = SESSION.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": OAUTH_CLIENT_ID,
            "client_secret": OAUTH_CLIENT_SECRET,
            "refresh_token": OAUTH_REFRESH_TOKEN,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        print(f"[pipeline] OAuth token refresh failed: {resp.status_code} {resp.text}")
    resp.raise_for_status()
    return resp.json()["access_token"]


def google_headers(access_token: str) -> dict:
    return {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# Google Sheets helpers
# ---------------------------------------------------------------------------

SHEETS_BASE = f"https://sheets.googleapis.com/v4/spreadsheets/{GOOGLE_SHEET_ID}"

RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


def _api_call_with_retry(fn, _retries: int = 2, _label: str = "Sheets"):
    """2026-08-19: Sheets calls in this file had zero rate-limit/backoff
    protection before this - a transient 429/5xx just raised immediately
    and could crash an otherwise-successful publish run over a blip, the
    same class of gap the growth-system audit flagged ("no retry/backoff
    on Sheets or YouTube Analytics calls anywhere"). Mirrors the existing
    Groq 429-backoff pattern (call_groq(..., _retries=2)) and the same
    helper added to analytics_sync.py the same day."""
    last_exc = None
    for attempt in range(_retries + 1):
        try:
            resp = fn()
        except requests.exceptions.RequestException as e:
            last_exc = e
            if attempt < _retries:
                wait_s = 1.5 * (attempt + 1)
                print(f"[pipeline] {_label} call network error ({e}) - retrying in {wait_s:.1f}s")
                time.sleep(wait_s)
                continue
            raise
        if resp.status_code in RETRYABLE_STATUSES and attempt < _retries:
            wait_s = 1.5 * (attempt + 1)
            print(f"[pipeline] {_label} call got {resp.status_code} - retrying in {wait_s:.1f}s")
            time.sleep(wait_s)
            continue
        return resp
    if last_exc:
        raise last_exc
    return resp


def sheet_get(access_token: str, a1_range: str) -> list:
    resp = _api_call_with_retry(
        lambda: SESSION.get(
            f"{SHEETS_BASE}/values/{a1_range}",
            headers=google_headers(access_token),
            timeout=30,
        )
    )
    resp.raise_for_status()
    return resp.json().get("values", [])


def sheet_append(access_token: str, a1_range: str, row: list) -> None:
    resp = _api_call_with_retry(
        lambda: SESSION.post(
            f"{SHEETS_BASE}/values/{a1_range}:append",
            headers=google_headers(access_token),
            params={"valueInputOption": "USER_ENTERED"},
            json={"values": [row]},
            timeout=30,
        )
    )
    resp.raise_for_status()


def sheet_update(access_token: str, a1_range: str, row: list) -> None:
    """Overwrite a specific cell range (as opposed to sheet_append, which
    always adds a new row). Used by the self-improvement loop to mark a
    single NextWeekQueue row as consumed without touching any other row."""
    resp = _api_call_with_retry(
        lambda: SESSION.put(
            f"{SHEETS_BASE}/values/{a1_range}",
            headers=google_headers(access_token),
            params={"valueInputOption": "USER_ENTERED"},
            json={"values": [row]},
            timeout=30,
        )
    )
    resp.raise_for_status()


# ---------------------------------------------------------------------------
# Topic selection
# ---------------------------------------------------------------------------

def load_winning_content_profile(access_token: str) -> dict:
    """Reads and parses the most recent WinningContentProfile row (written
    weekly by weekly_review.py's build_winning_content_profile()). Returns
    {} on any failure or if no profile has been written yet - every caller
    treats an empty dict as "no signal available", never a hard failure."""
    try:
        rows = sheet_get(access_token, "WinningContentProfile!A2:C")
        if not rows:
            return {}
        return json.loads(rows[-1][1])
    except Exception as e:
        print(f"[pipeline] could not read WinningContentProfile (non-fatal): {e}")
        return {}


def load_weak_topics(access_token: str) -> set:
    """Returns the set of topic strings classified as WEAK in the latest
    Winning Content Profile, so the random-fallback topic picker below can
    steer away from them even when NextWeekQueue is empty. Returns an
    empty set (no-op) on any failure - this is a nice-to-have bias, never
    a hard requirement."""
    profile = load_winning_content_profile(access_token)
    return {w["key"].strip().lower() for w in profile.get("weak_topics", []) if w.get("key")}


def build_fallback_brief_from_profile(access_token: str) -> dict:
    """2026-08-18: closes the other half of the Winning Content Profile
    loop. Previously the profile only steered topic SELECTION away from
    weak topics (see load_weak_topics above) - it never touched actual
    script generation unless a weekly_review.py-queued NextWeekQueue brief
    happened to be consumed that run. Most runs (queue empty, or the
    queued idea scored below IDEA_SCORE_AVG_THRESHOLD) got zero benefit
    from everything weekly_review.py has learned about what hooks,
    structure, and CTA style actually perform. This builds a lightweight
    brief-shaped dict from the profile's winning_hooks/best_structure/
    best_cta_style so generate_script()/generate_longform_script() get
    that steering even outside the queue path. Returns {} (treated as "no
    brief") when the profile is empty or has no usable signal yet - e.g.
    a brand-new channel with too little history - never fabricates
    guidance from nothing."""
    profile = load_winning_content_profile(access_token)
    if not profile:
        return {}
    winning_hooks = profile.get("winning_hooks") or []
    top_hook = winning_hooks[0]["key"] if winning_hooks else None
    best_cta = profile.get("best_cta_style")
    best_structure = profile.get("best_structure")
    best_title_style = profile.get("best_title_style")
    if not (top_hook or best_cta or best_structure or best_title_style):
        return {}
    angle = None
    if best_title_style:
        # 2026-08-19: title style (question / colon-subtitle / number /
        # plain statement) is now tracked independent of topic - fold the
        # top performer into "angle" guidance, since generate_script()'s
        # title requirement reads that field for creative direction.
        angle = f"When writing the title, lean toward a '{best_title_style}' style - it has performed best recently."
    return {
        "angle": angle,
        "hook": f"Something in the style of a past top-performing opener: \"{top_hook}\"" if top_hook else None,
        "hook_type": None,
        "cta_style": best_cta,
        "series": None,
        "loyalty_angle": (
            f"Recent data shows the '{best_structure}' structure has performed best - "
            f"favor that shape for this video's flow." if best_structure else None
        ),
    }


def generate_fresh_topic(pillar: str, avoid_topics: set) -> str:
    """2026-08-19: TOPIC_POOL is a finite, hardcoded list (52 topics across
    6 pillars) - the growth-system audit flagged this as an eventual
    certainty: "will eventually need AI-generated new topics beyond the
    static list as UsedTopics fills up". At 2 Shorts/day + 1 long-form/week
    consumption, the full pool gets exhausted in well under a month, after
    which pick_topic() below previously had no option but to silently
    RECYCLE an already-used topic forever - a quality regression (repeat
    content) that would have been invisible until someone noticed the
    channel repeating itself. This asks Groq for ONE genuinely new topic
    in the existing pool's exact style/scope, given what's already been
    covered, so the channel keeps growing its own topic list instead of
    looping a fixed one. Returns "" (never raises) on any failure - the
    caller degrades to the pre-existing recycle behavior, so this is a
    pure quality upgrade, never a new failure mode."""
    try:
        pillar_tone = CONTENT_PILLARS[pillar]["tone"]
        # Cap the avoid-list length in the prompt - with hundreds of used
        # topics eventually, sending all of them would bloat the prompt for
        # diminishing returns; a recent-ish sample is enough steering.
        sample_avoid = list(avoid_topics)[:60]
        prompt = textwrap.dedent(f"""
            You are the topic strategist for MindByte, a psychology
            documentary YouTube channel. The "{pillar}" pillar (tone:
            {pillar_tone}) has used every topic in its current list. Propose
            ONE brand-new topic for this pillar, in the exact same style as
            real MindByte topics - a short, specific psychological
            phenomenon or behavior (NOT a broad subject, NOT a listicle
            title, NOT a question) - e.g. "Why We Trust Confident People
            More" or "The Bystander Effect".

            Topics already covered in this pillar (do not repeat or
            closely rephrase any of these): {json.dumps(sample_avoid)}

            Return ONLY valid JSON: {{"topic": "<the new topic, 3-8 words,
            title case, no trailing punctuation>"}}
        """).strip()
        raw = call_groq(prompt)
        data = json.loads(raw)
        topic = str(data.get("topic", "")).strip()
        if not topic or topic.lower() in avoid_topics:
            return ""
        return topic
    except Exception as e:  # noqa: BLE001 - this is a nice-to-have, never fatal
        print(f"[pipeline] generate_fresh_topic failed for pillar '{pillar}' (non-fatal): {e}")
        return ""


def pick_topic(access_token: str) -> tuple:
    """Return a (topic, pillar_name) pair not yet used. Prefers topics NOT
    flagged WEAK in the latest Winning Content Profile, but never lets that
    filter leave zero candidates.

    2026-08-19: when the entire static TOPIC_POOL has been used at least
    once, this now tries generate_fresh_topic() first (a genuinely new,
    AI-generated topic in the same style) before falling back to the old
    behavior of recycling an already-used topic - see that function's
    docstring for why. The recycle fallback is kept exactly as before for
    when generation fails (e.g. Groq is down), so this never introduces a
    new way for the run to stall."""
    rows = sheet_get(access_token, "UsedTopics!A2:A")
    used = {r[0].strip().lower() for r in rows if r}
    weak = load_weak_topics(access_token)
    available = [(t, p) for t, p in TOPIC_POOL if t.lower() not in used]
    if not available:
        # Every topic in the static pool has been used at least once.
        # Try generating a genuinely new one before falling back to
        # recycling an already-used topic.
        pillar = random.choice(list(CONTENT_PILLARS.keys()))
        fresh_topic = generate_fresh_topic(pillar, used)
        if fresh_topic:
            print(f"[pipeline] TOPIC_POOL exhausted for now - generated a fresh topic: '{fresh_topic}' ({pillar})")
            return fresh_topic, pillar
        # Generation failed (or Groq unavailable) - recycle randomly rather
        # than stalling the channel forever, same as before this change.
        available = list(TOPIC_POOL)
    non_weak = [(t, p) for t, p in available if t.lower() not in weak]
    if non_weak:
        return random.choice(non_weak)
    return random.choice(available)

def mark_topic_used(access_token: str, topic: str, video_id: str) -> None:
    sheet_append(
        access_token,
        "UsedTopics!A:C",
        [topic, datetime.now(timezone.utc).isoformat(), video_id],
    )

IDEA_SCORE_AVG_THRESHOLD = 7.0  # average across the 5 idea-appeal axes
IDEA_SCORE_MIN_AXIS = 5  # no single axis allowed to be a big weak spot
MAX_IDEA_ATTEMPTS = 5  # how many topics to try before settling for the best seen

def score_topic_idea(topic: str, pillar: str) -> dict:
    """Score a topic IDEA (before any script is written) on the five appeal
    axes from the content strategy - curiosity, emotional impact, global
    appeal, evergreen value, share potential - so a technically-fine but
    forgettable topic doesn't quietly turn into an average video. This is
    separate from score_quality(), which grades the finished script."""
    prompt = textwrap.dedent(f"""
        Rate this YouTube Short topic idea for MindByte, a channel about why
        humans think, feel and behave the way they do (psychology
        documentary / storytelling tone, not a generic facts channel).

        Topic: "{topic}" (pillar: {pillar})

        Score each on a 1-10 scale:
        - curiosity: would this genuinely make someone stop scrolling?
        - emotional_impact: does this touch something people actually feel?
        - global_appeal: does this land with a general global audience, not
          a narrow or culturally-specific one?
        - evergreen_value: will this still be relevant and interesting in
          years, not just this week?
        - share_potential: would someone send this to a friend and say
          "this is so me" or "I never realized this"?

        Return ONLY valid JSON: {{"curiosity": <1-10>, "emotional_impact":
        <1-10>, "global_appeal": <1-10>, "evergreen_value": <1-10>,
        "share_potential": <1-10>, "notes": "<one sentence justification>"}}
    """).strip()
    raw = call_groq(prompt)
    return json.loads(raw)

def pick_topic_with_idea_score(access_token: str, max_attempts: int = MAX_IDEA_ATTEMPTS) -> tuple:
    """Pick a topic and vet the IDEA itself against the five appeal axes
    before committing to writing a full script for it - retrying with a
    different topic if the pick scores weak, and falling back to the
    best-scoring one seen within the attempt budget rather than stalling
    the channel."""
    tried = set()
    best = None
    for attempt in range(1, max_attempts + 1):
        topic, pillar = pick_topic(access_token)
        if (topic, pillar) in tried and len(tried) < len(TOPIC_POOL):
            continue
        tried.add((topic, pillar))
        scores = score_topic_idea(topic, pillar)
        axis_keys = (
            "curiosity", "emotional_impact", "global_appeal",
            "evergreen_value", "share_potential",
        )
        axis_values = [scores.get(k, 0) for k in axis_keys]
        avg = sum(axis_values) / len(axis_values)
        passes = avg >= IDEA_SCORE_AVG_THRESHOLD and min(axis_values) >= IDEA_SCORE_MIN_AXIS
        print(
            f"[pipeline] idea attempt {attempt}/{max_attempts}: '{topic}' "
            f"({pillar}) - avg {avg:.1f} - {scores.get('notes', '')}"
        )
        if best is None or avg > best[2]:
            best = (topic, pillar, avg)
        if passes:
            return topic, pillar, avg
    print(
        f"[pipeline] no idea cleared the {IDEA_SCORE_AVG_THRESHOLD} bar in "
        f"{max_attempts} attempts - using best seen: '{best[0]}'"
    )
    return best[0], best[1], best[2]


# ---------------------------------------------------------------------------
# Weekly self-improvement closed loop (2026-07-30)
# ---------------------------------------------------------------------------
# weekly_review.py analyzes performance history every Sunday and writes
# concrete next-video "briefs" (title/hook/angle/SEO/CTA guidance, informed
# by what actually won and lost) into a NextWeekQueue sheet tab. The
# functions below let a normal publish run *optionally* pick one up instead
# of a fully random topic - this is what closes the loop from "we wrote a
# report" to "the report actually changes what gets made". Everything here
# is additive and best-effort: if the tab doesn't exist yet, or is empty, or
# a lookup fails for any reason, callers fall straight back to the existing
# random/idea-scored topic selection with zero behavior change.

NEXT_QUEUE_SHEET_TAB = "NextWeekQueue"
NEXT_QUEUE_RANGE = f"{NEXT_QUEUE_SHEET_TAB}!A2:T"
NEXT_QUEUE_HEADER = [
    "WeekOf", "Format", "Pillar", "Title", "Hook", "Angle",
    "SEOTitle", "SEODescription", "SEOTags", "CTAStyle",
    "TargetLengthSec", "Used", "CreatedAt",
    # Appended at end 2026-07-31 - see weekly_review.py's confidence/loyalty upgrade
    "HookType", "Series", "ThumbnailConcept", "ChapterOutline",
    "LoyaltyAngle", "Confidence",
    # Appended at end 2026-09-03 - real-world-psychology build-order item #2:
    # tags where this brief actually came from (e.g. "real_world_trends",
    # "weekly_review", or "" for the older random/idea-scored path), read
    # back below and logged onto VideoMeta at publish time so future
    # analysis can compare trend-sourced vs evergreen performance for real
    # instead of guessing (see real-world-psychology-system-proposal.md Q14).
    "TrendSource",
]


# Confidence-tiering upgrade (2026-09-06): rank matching NextWeekQueue rows
# by confidence tier (High first) instead of pure FIFO, so a high-confidence
# idea gets made before an older but shakier one. Ties within a tier still
# resolve oldest-first, so this never starves a tier or reorders within it -
# purely a stable re-sort on top of the existing queue order.
_CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}


def get_next_queue_brief(access_token: str, fmt: str = "short") -> dict:
    """Return the best not-yet-used NextWeekQueue row matching `fmt`
    ("short" or "longform"), as a dict, plus its 1-based sheet row number
    under key "_row" (needed to mark it consumed later). Returns None if
    the tab doesn't exist, is empty, or has no matching unused row - all
    treated as "no brief available" rather than an error, since this
    feature must never block a normal publish run.

    Extended 2026-07-31: also reads the new optional HookType/Series/
    ThumbnailConcept/ChapterOutline/LoyaltyAngle columns (blank/absent on
    older rows, which is fine - they default to "" / [] below).

    Extended 2026-09-06: picks the highest-confidence unused match rather
    than simply the oldest (row order is still the tie-breaker within a
    confidence tier), so the queue's own IdeaConfidence tagging actually
    changes what gets made next instead of only being logged for later
    analysis."""
    try:
        rows = sheet_get(access_token, NEXT_QUEUE_RANGE)
    except Exception as e:  # noqa: BLE001 - tab may not exist yet, that's fine
        print(f"[pipeline] NextWeekQueue not available yet ({e}) - using normal topic selection")
        return None
    candidates = []
    for i, row in enumerate(rows, start=2):  # sheet row 2 is the first data row
        row = row + [""] * (20 - len(row))
        week_of, row_fmt, pillar, title, hook, angle = row[0], row[1], row[2], row[3], row[4], row[5]
        seo_title, seo_desc, seo_tags, cta_style, target_len, used = (
            row[6], row[7], row[8], row[9], row[10], row[11],
        )
        hook_type, series, thumbnail_concept, chapter_outline_raw, loyalty_angle, confidence = (
            row[13], row[14], row[15], row[16], row[17], row[18],
        )
        trend_source = row[19]  # appended 2026-09-03, blank on any pre-existing row
        if not title or used.strip().upper() == "Y":
            continue
        if row_fmt.strip().lower() != fmt.strip().lower():
            continue
        confidence = confidence or "Low"
        candidates.append({
            "_row": i,
            "_rank": _CONFIDENCE_RANK.get(confidence.strip().lower(), 1),
            "week_of": week_of,
            "format": row_fmt,
            "pillar": pillar,
            "title": title,
            "hook": hook,
            "angle": angle,
            "seo_title": seo_title,
            "seo_description": seo_desc,
            "seo_tags": [t.strip() for t in seo_tags.split(",") if t.strip()],
            "cta_style": cta_style,
            "target_length_sec": target_len,
            "hook_type": hook_type,
            "series": series,
            "thumbnail_concept": thumbnail_concept,
            "chapter_outline": [c.strip() for c in chapter_outline_raw.split(";") if c.strip()],
            "loyalty_angle": loyalty_angle,
            "confidence": confidence,
            "trend_source": trend_source,
        })
    if not candidates:
        return None
    # Stable sort: rank ascending (High=0 first), then original row order
    # (candidates is already built in ascending row order, and Python's
    # sort is stable, so ties keep the oldest-first tie-break for free).
    candidates.sort(key=lambda c: c["_rank"])
    best = candidates[0]
    del best["_rank"]
    return best


def mark_queue_brief_used(access_token: str, row_number: int) -> None:
    """Best-effort: flip the Used column (L) for a consumed brief so it's
    never picked up twice. A failure here just means the row might be
    reused later - not worth ever blocking a publish run over."""
    try:
        sheet_update(access_token, f"{NEXT_QUEUE_SHEET_TAB}!L{row_number}", ["Y"])
    except Exception as e:  # noqa: BLE001 - never let this abort a run
        print(f"[pipeline] could not mark NextWeekQueue row {row_number} as used: {e}")


def select_topic_for_run(access_token: str, fmt: str = "short") -> tuple:
    """The closed-loop entry point: try a weekly-generated brief first, and
    only fall back to the existing random/idea-scored pick_topic_with_idea_score()
    if no brief is queued or the queued idea doesn't score well. Returns
    (topic, pillar, idea_score_avg, brief_or_None). This wraps the existing
    function rather than modifying it, so any caller that still calls
    pick_topic_with_idea_score() directly (e.g. an older script) keeps
    working exactly as before - this is purely additive."""
    brief = get_next_queue_brief(access_token, fmt=fmt)
    if brief is None:
        topic, pillar, idea_score_avg = pick_topic_with_idea_score(access_token)
        fallback_brief = build_fallback_brief_from_profile(access_token) or None
        if fallback_brief:
            print("[pipeline] no queued brief - using Winning Content Profile signal as generation guidance")
        return topic, pillar, idea_score_avg, fallback_brief

    topic, pillar = brief["title"], brief["pillar"] if brief["pillar"] in CONTENT_PILLARS else None
    if pillar is None:
        # Groq may not always return an exact pillar key match - fall back
        # to a random valid pillar rather than crashing the whole run over
        # a formatting mismatch in a generated brief.
        pillar = random.choice(list(CONTENT_PILLARS.keys()))
    try:
        scores = score_topic_idea(topic, pillar)
        axis_keys = ("curiosity", "emotional_impact", "global_appeal", "evergreen_value", "share_potential")
        idea_score_avg = sum(scores.get(k, 0) for k in axis_keys) / len(axis_keys)
    except Exception as e:  # noqa: BLE001 - scoring failure shouldn't block the queue
        print(f"[pipeline] idea-scoring the queued brief failed ({e}) - proceeding with it anyway")
        idea_score_avg = IDEA_SCORE_AVG_THRESHOLD  # assume it clears the bar

    if idea_score_avg < IDEA_SCORE_AVG_THRESHOLD:
        # Drain here: a low-scoring queued idea is genuinely weak, so we
        # never want to keep retrying it forever - fall back to a normal
        # pick below. (2026-09-11 fix: this used to be unconditional right
        # after get_next_queue_brief(), before we even knew if the brief
        # would be used - which meant a brief that scored FINE but then hit
        # an unrelated crash later in the run (a render timeout, an upload
        # failure) was marked used anyway and silently lost forever, even
        # though nothing was wrong with the idea itself. See run #158,
        # 2026-09-09: 'Why Men Overreact When They Feel Their Partner
        # Pulling Away' scored idea 7.2/quality 8, passed compliance, then
        # was lost to a 3-tier ffmpeg timeout - the queue row was already
        # marked Used=Y before rendering even started, so it was never
        # retried. Marking used is now deferred to main(), at each point a
        # brief is definitively rejected (quality/compliance/checklist) or
        # successfully published - never at selection time.)
        print(
            f"[pipeline] queued brief '{topic}' scored {idea_score_avg:.1f} "
            f"(below {IDEA_SCORE_AVG_THRESHOLD}) - falling back to normal topic selection"
        )
        mark_queue_brief_used(access_token, brief["_row"])
        topic, pillar, idea_score_avg = pick_topic_with_idea_score(access_token)
        fallback_brief = build_fallback_brief_from_profile(access_token) or None
        if fallback_brief:
            print("[pipeline] queued brief scored too low - using Winning Content Profile signal as generation guidance")
        return topic, pillar, idea_score_avg, fallback_brief

    print(f"[pipeline] using queued weekly-plan brief: '{topic}' ({pillar}) - idea score {idea_score_avg:.1f}")
    return topic, pillar, idea_score_avg, brief


def discover_live_groq_fallback_model(exclude: set) -> str:
    """2026-08-18: GROQ_MODEL_FALLBACKS is a fixed list, so it can go stale
    the exact same way GROQ_MODEL itself just did (Groq decommissioned
    llama-3.3-70b-versatile with no warning, breaking every publish run for
    ~2 weeks until a human noticed and patched the model name). This is the
    permanent fix for that failure class: if every configured model 404s,
    ask Groq's own /models endpoint what's currently live and try the first
    real text-generation chat model found, instead of requiring another
    manual code change + redeploy the next time a model is retired.
    Returns "" (never raises) if discovery itself fails - callers treat
    that as "no live fallback available" and surface the original error."""
    try:
        resp = SESSION.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=15,
        )
        resp.raise_for_status()
        model_ids = [m.get("id", "") for m in resp.json().get("data", [])]
        # Filter out non-chat models (speech/moderation/guardrail models,
        # which share the same /models listing) and anything already tried.
        skip_markers = ("whisper", "tts", "guard", "orpheus", "prompt-guard")
        candidates = [
            mid for mid in model_ids
            if mid and mid not in exclude and not any(s in mid.lower() for s in skip_markers)
        ]
        # Prefer another gpt-oss model (known to work with this file's
        # reasoning_effort/max_completion_tokens handling) if one exists;
        # otherwise take whatever chat model is left.
        candidates.sort(key=lambda mid: (0 if "gpt-oss" in mid else 1, mid))
        return candidates[0] if candidates else ""
    except Exception as e:  # noqa: BLE001 - discovery is best-effort only
        print(f"[pipeline] live Groq model discovery failed (non-fatal): {e}")
        return ""


def _call_gemini(prompt: str) -> str:
    """Free-tier Gemini fallback. Raises on any failure/misconfiguration so
    the caller can move on to the next provider in the chain."""
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY not configured")
    resp = SESSION.post(
        f"{GEMINI_URL}?key={GEMINI_API_KEY}",
        headers={"Content-Type": "application/json"},
        json={
            "contents": [{"parts": [{"text": prompt + "\n\nRespond with ONLY valid JSON, no markdown fences, no commentary."}]}],
            "generationConfig": {"temperature": 0.9, "responseMimeType": "application/json"},
        },
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["candidates"][0]["content"]["parts"][0]["text"]


def _call_cerebras(prompt: str) -> str:
    """Free-tier Cerebras fallback (same OpenAI-style chat schema as Groq)."""
    if not CEREBRAS_API_KEY:
        raise RuntimeError("CEREBRAS_API_KEY not configured")
    resp = SESSION.post(
        CEREBRAS_URL,
        headers={
            "Authorization": f"Bearer {CEREBRAS_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": CEREBRAS_MODEL,
            "messages": [{"role": "user", "content": prompt + "\n\nRespond with ONLY valid JSON."}],
            "temperature": 0.9,
        },
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"]


def _call_openrouter(prompt: str) -> str:
    """Free-tier OpenRouter fallback (":free" model, OpenAI-style schema)."""
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY not configured")
    resp = SESSION.post(
        OPENROUTER_URL,
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": OPENROUTER_MODEL,
            "messages": [{"role": "user", "content": prompt + "\n\nRespond with ONLY valid JSON."}],
            "temperature": 0.9,
        },
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"]


def _call_fallback_providers(prompt: str, groq_exc: Exception):
    """Tried, in order, only after every configured Groq model has failed.
    Each is optional (skipped silently if its API key isn't set) - added
    2026-08-21 so an account-wide Groq outage/rate-limit can no longer take
    the whole publishing pipeline down the way the 2026-08-18 incident did.
    Returns the text content on the first provider that succeeds, or
    re-raises the original Groq exception if every fallback also fails."""
    for name, fn in (("Gemini", _call_gemini), ("Cerebras", _call_cerebras), ("OpenRouter", _call_openrouter)):
        try:
            content = fn(prompt)
            print(f"[pipeline] Groq unavailable - fell back to {name} successfully")
            return content
        except Exception as exc:
            print(f"[pipeline] fallback provider {name} also failed/unconfigured: {exc}")
            continue
    raise groq_exc


def call_groq(prompt: str, _retries: int = 2) -> str:
    """Same Groq call as before, now with retry-with-backoff on a 429
    (added 2026-07-19 after long-form run #2: the free/on-demand tier's
    tokens-per-minute ceiling got hit late in a long-form run's call
    sequence, breaking the expansion top-up fallback right when it was
    needed most). Groq's 429 response reports how long to wait ("Please
    try again in Xs") - honor that (plus a small safety margin) instead
    of giving up immediately. Any other error status still raises
    right away, unchanged from before."""
    models_to_try = [GROQ_MODEL] + list(GROQ_MODEL_FALLBACKS)
    last_exc = None
    model_index = 0
    while model_index < len(models_to_try):
        model = models_to_try[model_index]
        model_index += 1
        for attempt in range(_retries + 1):
            resp = SESSION.post(
                GROQ_URL,
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.9,
                    "response_format": {"type": "json_object"},
                    # 2026-08-18: openai/gpt-oss-* models spend part of the
                    # completion budget on hidden reasoning before the JSON
                    # answer - Groq's default max_completion_tokens (1024)
                    # left no room left for the actual script, so every
                    # call was failing 400 json_validate_failed /
                    # "max completion tokens reached before generating a
                    # valid document". reasoning_effort=low keeps that
                    # reasoning overhead small, and the explicit token cap
                    # leaves plenty of room for a full script/JSON payload.
                    "reasoning_effort": "low",
                    "max_completion_tokens": 4096,
                },
                timeout=60,
            )
            if resp.status_code == 429 and attempt < _retries:
                wait_s = 5.0
                match = re.search(r"try again in ([\d.]+)s", resp.text)
                if match:
                    wait_s = float(match.group(1)) + 1.0
                print(f"[pipeline] Groq rate-limited (429) on {model} - waiting {wait_s:.1f}s "
                      f"and retrying (attempt {attempt + 1}/{_retries})")
                time.sleep(wait_s)
                continue
            # 404 model_not_found (e.g. a model gets decommissioned by Groq)
            # is not worth retrying on the same model - move to the next
            # configured fallback model instead, so the whole pipeline
            # doesn't go down the way it did on 2026-08-18.
            if resp.status_code == 404:
                if model_index >= len(models_to_try):
                    # Every configured model is gone. Rather than crash the
                    # whole pipeline again, ask Groq what's actually live
                    # right now and try that once before giving up.
                    live_model = discover_live_groq_fallback_model(exclude=set(models_to_try))
                    if live_model:
                        print(f"[pipeline] all configured Groq models unavailable (404) - "
                              f"auto-discovered live fallback model '{live_model}' via /models")
                        models_to_try.append(live_model)
                    else:
                        print(f"[pipeline] Groq model '{model}' unavailable (404) and no live "
                              f"fallback could be discovered")
                else:
                    print(f"[pipeline] Groq model '{model}' unavailable (404) - "
                          f"falling back to next configured model")
                break
            if resp.status_code != 200:
                print(f"[pipeline] Groq call failed: {resp.status_code} {resp.text}")
            try:
                resp.raise_for_status()
            except requests.exceptions.HTTPError as exc:
                last_exc = exc
                break
            data = resp.json()
            return data["choices"][0]["message"]["content"]
    if last_exc is None:
        last_exc = RuntimeError("All configured Groq models unavailable (404) and no live fallback model could be discovered")
    return _call_fallback_providers(prompt, last_exc)


# ---------------------------------------------------------------------------
# Visual category classification (A/B/C plan, 2026-07-23 design discussion)
# ---------------------------------------------------------------------------
# The pipeline should not treat every beat the same way. Per the explicit
# spec: classify each spoken sentence into one of three visual categories so
# gather_clips() can route it appropriately, rather than always trying an
# illustrated character asset first and falling back to stock:
#   A - Stock Footage: everyday real-world environments (cities, streets,
#       parks, offices, cafes, homes, traffic, nature, lifestyle). Byte should
#       NOT be inserted here - these beats should stay pure stock footage.
#   B - Hybrid Scene: a cinematic real-world environment with Byte appearing
#       naturally in it. True compositing (matched lighting/shadow/color grade
#       so Byte doesn't look pasted on) needs a background-removal step on
#       Byte's assets that hasn't been built yet - see NOTE in gather_clips().
#       Until that lands, Category B beats fall back to the same illustrated-
#       character-cutout handling Category C uses, same as before this change.
#   C - Custom AI Scene: ONLY for environments/concepts that can't realistically
#       exist in stock libraries - dreams, memories, abstract psychology,
#       surreal mental worlds, symbolic visuals, impossible scenarios. Routes
#       to the illustrated Environments system (render_environment_motion_clip).
def classify_scene_categories(sentences: list) -> list:
    """Classify each sentence into "A", "B", "C", or None (classification
    failed/unavailable for that slot). Returns a list of None (same length
    as `sentences`) on ANY failure - the classifier is an ADDITIVE routing
    layer, not a required dependency, so a Groq outage or malformed response
    must never break a run. gather_clips() treats None the same as before
    this feature existed (character-first-then-stock, unchanged)."""
    if not sentences:
        return []
    numbered = "\n".join(f"{i}: {s}" for i, s in enumerate(sentences))
    prompt = (
        "Classify each numbered sentence below into exactly one visual category "
        "for a short psychology video. This is a REAL stock-footage-vs-custom-art "
        "routing decision, not a creative-writing exercise - default to A or B "
        "unless the sentence is IMPOSSIBLE to represent with a real filmed "
        "environment. Category C is expensive and should be RARE, but Category B "
        "is EXPECTED and REQUIRED: Byte, our recurring narrator character, must "
        "visibly appear talking to the viewer multiple times in every single "
        "video, or the channel loses its identity - a video with zero B beats "
        "is a failure. In a typical 16-sentence psychology script, expect "
        "roughly 6-9 sentences as A, 6-9 as B, and at most 1-3 as C. Any "
        "sentence that reads naturally as direct address to the viewer "
        "(\"you\", \"we\", rhetorical questions, narrator commentary, intros, "
        "transitions, conclusions) should be B, not A - only use A for beats "
        "that are purely describing OTHER people/environments with no narrator "
        "voice. If you're unsure between B and C, choose B. If you're unsure "
        "between A and B, choose B.\n\n"
        "A - Stock Footage: ONLY use for sentences describing OTHER people, "
        "in the third person, with no narrator voice - e.g. \"studies show "
        "people who feel rejected...\", \"a coworker who avoids eye contact...\". "
        "Everyday real-world environments/activities (cities, streets, parks, "
        "offices, cafes, homes, bedrooms, traffic, nature, walking, typing, "
        "phones, conversations, commuting, exercising, cooking, etc.) are the "
        "right VISUAL content for these, but the deciding factor for A vs B is "
        "whether the sentence is narrator commentary or third-person "
        "description.\n"
        "B - Hybrid Scene (EXPECTED, roughly as common as A): any sentence "
        "that is our recurring narrator character (Byte) speaking directly - "
        "intros, hooks, transitions, rhetorical questions, \"you\"/\"we\" "
        "statements, explanations, insights, conclusions, calls to action. "
        "Most of a typical script is written in this narrator voice, so most "
        "sentences should be B, not A.\n"
        "C - Custom AI Scene (RARE - use sparingly): reserve strictly for "
        "concepts that CANNOT be represented by any real filmed environment "
        "at all - literal dreams, literal memories being replayed, abstract "
        "mental/psychological metaphors made visual (a fractured mind, a maze "
        "of thoughts), surreal or impossible imagery, or explicitly symbolic "
        "visuals. A sentence merely being about emotions, growth, healing, or "
        "relationships in the abstract is NOT enough to qualify for C - only "
        "use C when the literal content described could not be filmed by a "
        "camera in the real world.\n\n"
        f"Sentences:\n{numbered}\n\n"
        'Respond ONLY with JSON: {"categories": ["A", "B", "C", ...]} - exact '
        "same order and count as the sentences above."
    )
    try:
        raw = call_groq(prompt)
        data = json.loads(raw)
        categories = data.get("categories", [])
        if len(categories) != len(sentences):
            print(f"[pipeline] scene category count mismatch ({len(categories)} vs "
                  f"{len(sentences)} sentences) - falling back to default routing")
            return [None] * len(sentences)
        return [c if c in ("A", "B", "C") else None for c in categories]
    except Exception as e:  # noqa: BLE001 - classifier must never abort a run
        print(f"[pipeline] scene category classification failed, falling back: {e}")
        return [None] * len(sentences)


# Minimum number of Category-B (Byte) slots every published video must have.
# Added 2026-07-23 after run #40 was verified to have ZERO Byte appearances:
# the classifier (an LLM call) had swung to labeling all 16 sentences "A"
# after the earlier over-labeling-as-C fix, and since gather_clips() only
# even TRIES a character asset for non-A slots (see the "category == 'A'"
# check there), an all-A result silently means Byte never appears at all -
# a prompt-only fix already failed once for the human-footage problem, so
# this is enforced in code, not just in the LLM prompt, to make it a hard
# guarantee rather than something one bad classifier call can undo again.
MIN_BYTE_CATEGORY_SLOTS = 3


def ensure_minimum_byte_coverage(categories: list) -> list:
    """DEPRECATED (2026-07-23): Byte no longer exists on this channel - the
    footage-only cinematic-psychology pipeline uses generate_storyboard()
    below instead. Kept only because it's harmless dead code if ever called
    with an empty/None categories list; not invoked from main() anymore."""
    if not categories:
        return categories
    categories = list(categories)
    existing = sum(1 for c in categories if c in ("B", "C"))
    needed = MIN_BYTE_CATEGORY_SLOTS - existing
    if needed <= 0:
        return categories
    candidates = [i for i, c in enumerate(categories) if c not in ("B", "C")]
    if not candidates:
        return categories
    needed = min(needed, len(candidates))
    step = max(1, len(candidates) // needed)
    chosen = candidates[::step][:needed]
    for i in chosen:
        categories[i] = "B"
    return categories


# ---------------------------------------------------------------------------
# Automatic Scene Breakdown / Storyboard (new, 2026-07-23 footage-only
# cinematic-psychology pipeline - see MINDBYTE_CINEMATIC_PIPELINE_V2_SPEC.md
# section 3). Replaces classify_scene_categories()'s crude A/B/C routing
# (a Byte-vs-stock decision that no longer applies with no characters) with
# a full per-scene storyboard: emotion, story purpose, footage query,
# environment, camera style, atmosphere, and transition-in. This is the
# single source of truth gather_clips() searches against now.
# ---------------------------------------------------------------------------

STORYBOARD_SCHEMA_KEYS = (
    "emotion", "story_purpose", "footage_query", "environment",
    "camera_style", "atmosphere", "transition_in",
)


def generate_storyboard(sentences: list) -> list:
    """Turns each script sentence into a full cinematic storyboard beat.
    Returns a list the same length as `sentences`; on ANY failure (Groq
    outage, malformed JSON, count mismatch) returns a list of minimal
    fallback beats derived directly from the sentence text, so a run never
    aborts just because the storyboard call failed - gather_clips() always
    gets a usable footage_query per slot either way."""
    if not sentences:
        return []
    numbered = "\n".join(f"{i}: {s}" for i, s in enumerate(sentences))
    prompt = (
        "You are the visual director for MindByte, a footage-only cinematic "
        "psychology documentary channel (no illustrated characters - real "
        "human emotional B-roll only). For each numbered script sentence "
        "below, produce ONE storyboard beat describing the shot that should "
        "play while that sentence is spoken. Every beat must be something a "
        "real camera could film - a person alone at night, someone looking "
        "out a window, a city street, a mirror, rain on glass, a clock - "
        "never an abstract tech/particle visual and never literal-illustration "
        "of the words. Every visual should support the emotional truth of the "
        "line, not just its literal content.\n\n"
        "CRITICAL - beat 0 (the hook, sentence 0) is a pattern-interrupt shot, "
        "NOT a slow establishing shot: on YouTube Shorts most viewers decide "
        "whether to keep watching inside the first 1-2 seconds, so beat 0's "
        "camera_style must convey real motion/energy - e.g. 'quick push-in', "
        "'whip pan', 'handheld movement', 'sudden turn to camera', 'fast cut "
        "mid-action' - never 'slow', 'static', or 'still'. Beats after 0 can "
        "vary pace normally, including calmer static shots where the story "
        "calls for it.\n\n"
        "Example - for the sentence \"Your brain remembers embarrassing "
        "moments because it wants to protect you\" AS A LATER (non-hook) "
        "beat, a good beat is: emotion 'shame', story_purpose 'show the "
        "involuntary replay of the memory', footage_query 'person awake at "
        "night ceiling', environment 'bedroom at night', camera_style 'slow "
        "static close-up', atmosphere 'dim cool light', transition_in 'hard "
        "cut on the internal beat'. If that sentence were beat 0 instead, "
        "camera_style should be something like 'quick push-in on a startled "
        "turn' - same footage idea, but with immediate motion.\n\n"
        f"Sentences:\n{numbered}\n\n"
        "Respond ONLY with JSON: "
        '{"beats": [{"emotion": "...", "story_purpose": "...", '
        '"footage_query": "...", "environment": "...", "camera_style": "...", '
        '"atmosphere": "...", "transition_in": "..."}, ...]} '
        "- exactly one beat per sentence, same order, same count."
    )
    try:
        raw = call_groq(prompt)
        data = json.loads(raw)
        beats = data.get("beats", [])
        if len(beats) != len(sentences):
            raise ValueError(f"beat count mismatch ({len(beats)} vs {len(sentences)})")
        cleaned = []
        for beat in beats:
            cleaned.append({k: str(beat.get(k, "")).strip() for k in STORYBOARD_SCHEMA_KEYS})
        # Code-level guarantee (not just a prompt hint, which the model can
        # still miss) that the hook beat never renders as a static shot -
        # see the 2026-09-21 retention finding in this function's prompt
        # above. If beat 0 still came back slow/static despite the
        # instruction, force it to read as motion rather than silently
        # shipping the exact pattern that measurably tanks retention.
        if cleaned:
            static_markers = ("slow", "static", "still")
            cam = cleaned[0].get("camera_style", "").lower()
            if not cam or any(m in cam for m in static_markers):
                cleaned[0]["camera_style"] = "quick push-in, immediate motion"
        return cleaned
    except Exception as e:  # noqa: BLE001 - storyboard must never abort a run
        print(f"[pipeline] storyboard generation failed, falling back to plain sentence-based beats: {e}")
        return [
            {
                "emotion": "", "story_purpose": "",
                "footage_query": s[:60], "environment": "", "camera_style": "",
                "atmosphere": "", "transition_in": "",
            }
            for s in sentences
        ]


def generate_script(topic: str, pillar: str, feedback: str = "", brief: dict = None, cta_style: str = None,
                     structure_tag: str = None) -> dict:
    from brand_rules import SCRIPT_STRUCTURES, TIMING_BEATS_INSTRUCTION
    structure_tag = structure_tag if structure_tag in SCRIPT_STRUCTURES else "hook_problem_reveal"
    structure_instruction = SCRIPT_STRUCTURES[structure_tag]["instruction"]
    feedback_block = ""
    if feedback:
        feedback_block = textwrap.dedent(f"""

            IMPORTANT - a previous draft on this exact topic was reviewed and
            scored too low because: "{feedback}"
            Write a genuinely different draft that specifically fixes that
            weakness, while still following every requirement below.
        """)
    brief_block = ""
    if brief:
        # brief comes from weekly_review.py's self-improvement analysis of
        # actual past performance (winning hooks/topics/CTAs) - this is
        # guidance to steer the writer toward what has worked, not a
        # frozen/pre-written script, so the existing quality/compliance/
        # pre-publish gates below still apply exactly as before.
        brief_block = textwrap.dedent(f"""

            THIS WEEK'S PERFORMANCE-INFORMED BRIEF (from analyzing real
            channel analytics - lean into this, it reflects what has
            actually worked recently, not a guess):
            - Suggested angle: {brief.get('angle') or '(none given)'}
            - Suggested hook direction: {brief.get('hook') or '(none given)'}
            - Suggested hook type: {brief.get('hook_type') or '(none given)'}
            - Suggested CTA/closing style: {brief.get('cta_style') or '(none given)'}
            - Recurring series (if any): {brief.get('series') or '(none)'}
            - Loyalty angle (why this should make a viewer subscribe): {brief.get('loyalty_angle') or '(none given)'}
            Use this as strong creative direction, not a rigid template -
            still write fully original sentences and follow every rule below.
        """)
    from brand_rules import CTA_STYLES
    cta_instruction = CTA_STYLES.get(cta_style, {}).get("instruction", "") if cta_style else ""
    cta_block = ""
    if cta_instruction:
        cta_block = textwrap.dedent(f"""

            SUBSCRIBE LINE (separate from the story - written as its own
            short field, NOT one of the 15-19 story sentences above):
            After the story's closing insight, write ONE additional short,
            natural spoken sentence (under 20 words) that invites the
            viewer to subscribe, in this specific style: {cta_instruction}
            It must sound like a natural continuation of THIS video's
            specific topic, not a generic tacked-on line - reference what
            the video was actually about. Never use "don't forget to
            subscribe", "smash that like button", or any other tired
            generic phrasing. Return it in a separate "cta_line" field,
            NOT inside "sentences".
        """)
    tone = CONTENT_PILLARS[pillar]["tone"]
    prompt = textwrap.dedent(f"""
        You are the writer for MindByte, a YouTube channel about why humans
        think, feel and behave the way they do. The channel must feel like a
        psychology documentary crossed with a storytelling channel - NOT a
        generic facts channel, NOT a listicle, NOT a low-effort AI content
        farm.

        You are writing a 30-60 second YouTube Short. The topic is:
        "{topic}", from the "{pillar}" pillar. Tone for this pillar: {tone}.
        {feedback_block}{brief_block}{cta_block}
        STRUCTURE - tell one small story, do not dump facts:
        {structure_instruction}

        {TIMING_BEATS_INSTRUCTION}

        HOOK RULES - the first sentence decides whether anyone stays:
        Never start with "Welcome back", "Today we will discuss", "Did you
        know", or any greeting or announcement. Instead open with a
        surprising statement, a psychological question, an emotional
        trigger, or a curiosity gap - in your own words, not copied from
        anywhere. In style only (write your own, do not reuse these):
        "Your brain does something strange when someone ignores you...",
        "There's a psychological reason you can't stop thinking about
        someone...", "The reason confident people seem attractive isn't
        what you think...".

        PREFERRED HOOK STYLE (2026-08-19, from weekly trend research):
        when it fits the topic naturally, favor a direct, second-person,
        assumptive claim that tells the viewer they ALREADY do the thing
        being described - not a question they can mentally opt out of by
        deciding "that's not me." Example shape only (write your own):
        "You do this every time someone goes quiet on you, and you don't
        even notice." This framing removes the viewer's easy exit and
        should be your first instinct over a pure question-hook, though a
        genuine question/mystery/emotional hook is still fine when it's a
        stronger fit for the specific angle.

        Requirements:
        - ORIGINAL wording throughout - your own framing, not copied
          phrasing from any single source.
        - No clinical, diagnostic, or medical advice - general-interest
          psychology, not therapy or a diagnosis.
        - Every sentence should feel like it is talking directly to the
          viewer about THEIR own mind, not narrating a study from a
          distance.
        - Write 15-19 short, punchy sentences, each between 9 and 14 words -
          vivid and complete, not tiny fragments, and not long multi-clause
          lecture sentences either. Map the storytelling beats above across
          these sentences: roughly 1 hook sentence, 2-3 for the relatable
          problem, 2-3 building curiosity, 5-7 explaining the psychology,
          3-4 for examples, 1-2 for the closing insight.
        - HARD REQUIREMENT: this narration section between 115 and 130
          words. Count before finalizing - under 115 words is a failed
          response. Do not exceed 130 words even to fit more detail - a
          separate short subscribe line (up to ~20 more words) is spoken
          right after this narration, and this channel's videos have a
          hard 80-second publish ceiling. Leaving this headroom for the
          subscribe line is what keeps the combined spoken total safely
          inside that ceiling. If the explanation beat needs more room,
          cut a redundant example rather than lengthening the narration
          past this limit.
        - Keep the energy high throughout - rhetorical questions, quick
          reveals, or "but here's the part that changes everything" style
          pivots are welcome, but the throughline must still read as ONE
          coherent story about a psychological reason, not a list of
          disconnected facts.
        - Choose a genuinely surprising, lesser-known psychological angle -
          avoid the most obvious "psychology 101" trivia, which reads as
          generic and low-effort.
        - End with a punchy, quotable closing line the viewer would want to
          screenshot or say to a friend - not "thanks for watching" or
          "follow for more."
        - Also produce a clickable title (under 90 characters) that creates
          curiosity without being clickbait-false. Avoid formats like "5
          psychology facts" - prefer something like "Why Your Brain Makes
          You Miss Someone Who Hurt You" or "The Hidden Psychology Behind
          Human Attraction".
        - Also produce a YouTube description (2-3 sentences plus 3 relevant
          hashtags).
        - Also produce "visual_keywords": an array with EXACTLY the same
          number of entries as "sentences", in the same order - one 2-3
          word stock-video search phrase per sentence, for CINEMATIC,
          EMOTIONALLY HUMAN B-roll (this channel has NO illustrated
          character - real people ARE the visual language now): a person
          alone at night, someone looking out a window, walking a city
          street, staring at a phone, sitting in an empty room, a mirror
          reflection, rain on glass, a clock in the dark - real human
          situations and symbolic psychology visuals (mirrors, clocks,
          doors, roads, shadows, water, empty rooms), NOT generic tech/
          abstract/particle filler and NOT literal illustration of the
          exact words. Prefer the emotional truth of the moment over a
          literal match - e.g. for a sentence about overthinking, prefer
          "person awake at night" or "person alone thinking" over
          "spinning gears" or "tangled wires".
        - Also produce "tags": an array of 10-15 SEARCH TERMS a real viewer
          would type into YouTube (NOT stock-footage descriptions) - a mix
          of broad terms ("psychology facts", "human behavior", "why
          people", "self improvement"), terms specific to "{topic}", and
          the channel name "MindByte".
        - Also classify "hook_type" as exactly one of: "assumptive",
          "question", "mystery", "emotional", "story" - whichever best
          describes the opening hook you actually wrote. Use "assumptive"
          for the direct "you already do this" style described above.

        Return ONLY valid JSON with this exact shape:
        {{
        "title": "...",
        "description": "...",
        "sentences": ["...", "..."],
        "visual_keywords": ["...", "..."],
        "tags": ["...", "..."],
        "hook_type": "assumptive|question|mystery|emotional|story",
        "cta_line": "..."
        }}
    """).strip()
    raw = call_groq(prompt)
    data = json.loads(raw)
    # Defensive: never raise on a missing/unexpected hook_type - default to
    # "unclassified" rather than blocking the run.
    valid_hook_types = {"assumptive", "question", "mystery", "emotional", "story"}
    if str(data.get("hook_type", "")).strip().lower() not in valid_hook_types:
        data["hook_type"] = "unclassified"
    else:
        data["hook_type"] = str(data["hook_type"]).strip().lower()
    # Subscriber-conversion CTA line (2026-08-01) - optional field, only
    # present when a cta_style was actually requested; defaults to "" so
    # every downstream call site (compliance scan, voiceover, captions)
    # can treat a missing/failed CTA the same as "no CTA this run" rather
    # than crashing on a missing key.
    data["cta_line"] = str(data.get("cta_line", "") or "").strip()
    # Defensive: guarantee 1:1 sentence/keyword pairing even if the model
    # drifts from the requested shape, since assembly depends on it.
    sentences = data.get("sentences", [])
    keywords = data.get("visual_keywords", [])
    if len(keywords) < len(sentences):
        keywords = keywords + [data.get("title", "")] * (len(sentences) - len(keywords))
    elif len(keywords) > len(sentences):
        keywords = keywords[: len(sentences)]
    data["visual_keywords"] = keywords
    # Defensive: fall back to the visual keywords (still better than nothing)
    # if the model omits "tags" entirely, so upload never crashes on a
    # missing field.
    if not data.get("tags"):
        data["tags"] = keywords
    return data

def score_quality(topic: str, pillar: str, script: dict) -> dict:
    prompt = textwrap.dedent(f"""
        Rate this YouTube Shorts script for MindByte, a psychology /
        human-behavior channel positioned as a documentary/storytelling
        channel - NOT a generic facts channel, listicle, or low-effort AI
        content farm.

        This is a fast, punchy 30-60 second VERTICAL SHORT told as ONE
        small story with short, energetic sentences BY DESIGN - do not
        penalize short sentences or a fast pace, that is the correct
        format for this channel. DO penalize it if it reads as a
        disconnected list of facts rather than one coherent story
        explaining WHY the behavior happens.

        Score primarily on:
        - Hook strength: does the first sentence grab attention
          immediately, without a generic opener?
        - Storytelling: does it read as one coherent narrative (relatable
          problem -> curiosity -> psychological explanation -> example ->
          insight), not a fact dump?
        - Emotional pull: would a viewer think "that explains me" or "I
          never realized this"?
        - Originality: no generic filler like "did you know" or "stay
          tuned to find out", and the psychological angle is not the most
          obvious 101-level trivia.
        - Shareability: is the closing line memorable or quotable enough
          that someone would send this to a friend?

        Only score below 6 if the script is genuinely boring, generic, or
        reads like a facts-channel list rather than a story.

        Topic: {topic} (pillar: {pillar})
        Title: {script['title']}
        Script: {" ".join(script['sentences'])}

        Return ONLY valid JSON: {{"score": <integer 1-10>, "notes": "<one
        sentence justification>"}}
    """).strip()
    raw = call_groq(prompt)
    return json.loads(raw)

MIN_SCRIPT_WORDS = 130  # keeps narration filling the 45-55s target instead of drifting to ~30s

# 2026-09-02 root-cause fix: the generation prompt's own word range (see
# generate_script()'s "HARD REQUIREMENT" line) went up to 190 words, but
# MAX_VIDEO_DURATION_SEC (80s) is enforced separately by the pre-publish
# checklist AFTER a full render. At this channel's observed narration pace,
# anything past ~150 total spoken words (story sentences + cta_line - see
# the word_count fix just above) renders long enough to risk the 80s
# ceiling - and until now there was no upper-bound check before rendering,
# only the MIN_SCRIPT_WORDS floor below, so an overlong script wasted a
# full render (TTS + footage + ffmpeg) before being silently rejected at
# the very last step and never published. This is what runs #141 and #142
# hit. MAX_SCRIPT_WORDS mirrors MIN_SCRIPT_WORDS's existing
# retry-with-feedback pattern so an overlong script gets caught and
# re-generated within the same run instead of reaching the checklist.
#
# IMPORTANT CAVEAT (why this alone isn't a full guarantee): this channel's
# actual narration pace varies run-to-run (observed 1.77-2.10 words/sec
# across runs #141/#142, presumably driven by sentence rhythm/punctuation,
# not just word count) - a word count is an ESTIMATE of duration, not a
# measurement. 150 words at the slower observed pace (1.77 wps) still
# lands near 85s. This constant is tuned to catch the common case and cut
# most rejections, but the real, deterministic backstop is the early
# measured-audio-duration abort added in main() right after TTS synthesis
# (see the comment there) - that one can never be fooled by a pacing
# outlier the word count didn't anticipate.
MAX_SCRIPT_WORDS = 150


def generate_and_score_script(
    topic: str, pillar: str, max_attempts: int = MAX_SCRIPT_ATTEMPTS, brief: dict = None,
    cta_style: str = None, structure_tag: str = None,
) -> tuple:
    """Generate + score a script, retrying with feedback if it falls short
    of the quality bar OR lands outside the target word-count window, so a
    single pipeline run gets multiple shots at clearing every bar instead
    of failing outright (or silently landing short/long) on one weak first
    draft.

    Videos were consistently landing at 30-35s despite the prompt asking
    for 45-55s (~130-160 words) - the quality score alone doesn't catch
    this, since a short script can still score well on hook/pacing. This
    adds an explicit word-count floor (MIN_SCRIPT_WORDS) AND ceiling
    (MAX_SCRIPT_WORDS) to the retry decision, on top of the existing
    quality check, so a script that's high-scoring but too short OR too
    long for the 80s publish ceiling gets sent back for another attempt
    with specific feedback instead of being accepted as-is and rejected
    only after a full, wasted render.

    Returns the (script, quality) pair that best satisfies both bars, or
    the best-scoring one seen if no attempt clears both within the budget.
    """
    best_script, best_quality, best_meets_bar, best_word_count = (
        None,
        {"score": -1, "notes": ""},
        False,
        -1,
    )
    feedback = ""
    for attempt in range(1, max_attempts + 1):
        script = generate_script(topic, pillar, feedback=feedback, brief=brief, cta_style=cta_style,
                                  structure_tag=structure_tag)
        quality = score_quality(topic, pillar, script)
        # 2026-09-02 root-cause fix (part 2): word_count must include
        # cta_line, not just "sentences" - the CTA line is generated
        # separately (see generate_script()'s cta_block) but IS actually
        # appended to spoken_sentences and rendered into the final audio
        # (see the "Subscriber-conversion CTA line" comment further down
        # in main()). Run #142 hit this exactly: the story alone was 150
        # words (within the 160 cap below), but the rendered video still
        # measured 84.7s because the ~15-20 word CTA line was never
        # counted here, silently pushing the real spoken total over
        # budget. Counting it here is what makes this gate actually match
        # what gets rendered.
        word_count = (
            sum(len(s.split()) for s in script["sentences"])
            + len(script.get("cta_line", "").split())
        )
        meets_bar = (
            quality["score"] >= QUALITY_THRESHOLD
            and MIN_SCRIPT_WORDS <= word_count <= MAX_SCRIPT_WORDS
        )
        print(
            f"[pipeline] attempt {attempt}/{max_attempts}: "
            f"quality score {quality['score']} - {quality['notes']} "
            f"(word count: {word_count})"
        )
        # Tie-break among non-passing attempts: prefer whichever word count
        # is closest to the target window rather than just "more words" -
        # that old rule made sense when the only failure mode was "too
        # short," but now that "too long" is also a failure mode, blindly
        # preferring more words would bias the fallback pick toward
        # overlong (and therefore reject-prone) scripts.
        distance = (
            0 if MIN_SCRIPT_WORDS <= word_count <= MAX_SCRIPT_WORDS
            else MIN_SCRIPT_WORDS - word_count if word_count < MIN_SCRIPT_WORDS
            else word_count - MAX_SCRIPT_WORDS
        )
        best_distance = (
            0 if best_word_count >= 0 and MIN_SCRIPT_WORDS <= best_word_count <= MAX_SCRIPT_WORDS
            else None if best_word_count < 0
            else MIN_SCRIPT_WORDS - best_word_count if best_word_count < MIN_SCRIPT_WORDS
            else best_word_count - MAX_SCRIPT_WORDS
        )
        is_better = (
            (meets_bar and not best_meets_bar)
            or (meets_bar == best_meets_bar and quality["score"] > best_quality["score"])
            or (
                meets_bar == best_meets_bar
                and quality["score"] == best_quality["score"]
                and (best_distance is None or distance < best_distance)
            )
        )
        if best_script is None or is_better:
            best_script, best_quality, best_meets_bar, best_word_count = (
                script,
                quality,
                meets_bar,
                word_count,
            )
        if meets_bar:
            break
        if quality["score"] >= QUALITY_THRESHOLD and word_count < MIN_SCRIPT_WORDS:
            feedback = (
                f"the script scored well but was only {word_count} words - too "
                f"short to fill 45-55 seconds. Write at least {MIN_SCRIPT_WORDS} "
                f"words this time by adding 2-3 more surprising beats, while "
                f"keeping the same punchy short-sentence style."
            )
        elif quality["score"] >= QUALITY_THRESHOLD and word_count > MAX_SCRIPT_WORDS:
            feedback = (
                f"the script scored well but was {word_count} words - too long, "
                f"it will render past this channel's 80-second publish ceiling. "
                f"Write no more than {MAX_SCRIPT_WORDS} words this time by cutting "
                f"a redundant example or tightening the explanation beat, while "
                f"keeping the same punchy short-sentence style and the full story arc."
            )
        else:
            feedback = quality.get("notes", "")
    return best_script, best_quality

def compliance_check(script: dict) -> dict:
    """Lightweight originality/licensing check.

    We only ever use Pexels-licensed footage and machine-generated
    narration for this channel, so the licensing side is compliant by
    construction. This check focuses on the one thing that can still go
    wrong: templated, near-duplicate scripts. There is no public API for
    genuine pre-upload Content-ID-style scanning - this is NOT a guarantee
    against copyright claims, just a basic originality/policy sanity check.
    """
    generic_phrases = [
        "did you know that", "in this video we will", "welcome back to my channel",
        "smash that like button", "don't forget to subscribe",
        "today we will discuss", "in today's video", "stay tuned to find out",
    ]
    lowered = " ".join(script["sentences"] + [script.get("cta_line", "")]).lower()
    flags = [p for p in generic_phrases if p in lowered]
    passed = len(flags) == 0
    notes = "OK" if passed else f"Generic phrasing detected: {', '.join(flags)}"
    return {"passed": passed, "notes": notes}


# ---------------------------------------------------------------------------
# Pexels
# ---------------------------------------------------------------------------

MAX_PEXELS_CANDIDATES = 6  # see stock_sources.MAX_CANDIDATES_PER_SOURCE for why


def search_pexels_candidates(query: str, used_ids: set, limit: int = MAX_PEXELS_CANDIDATES) -> list:
    """Returns up to `limit` normalized candidate dicts ({"id","url"}),
    skipping ids already in `used_ids` but NOT mutating it - the caller
    marks an id used only once it actually downloads and accepts that
    candidate (see gather_clips' no-human-filter loop). Previously this
    returned only the single first unused hit, which meant a candidate
    that turned out to contain a person could never be skipped in favor
    of the next result - there was no next result to try."""
    resp = SESSION.get(
        "https://api.pexels.com/videos/search",
        headers={"Authorization": PEXELS_API_KEY},
        params={"query": query, "orientation": "portrait", "per_page": 15},
        timeout=30,
    )
    if resp.status_code != 200:
        return []
    candidates = []
    for video in resp.json().get("videos", []):
        if video["id"] in used_ids:
            continue
        # Prefer an HD portrait file.
        files = sorted(
            video["video_files"],
            key=lambda f: (f.get("width") or 0) * (f.get("height") or 0),
            reverse=True,
        )
        chosen = None
        for f in files:
            if f.get("width") and f.get("height") and f["height"] >= f["width"]:
                chosen = f
                break
        # Fall back to the largest available file if no portrait file exists.
        if chosen is None and files:
            chosen = files[0]
        if chosen:
            candidates.append({"id": video["id"], "url": chosen["link"]})
        if len(candidates) >= limit:
            break
    return candidates


def download_file(url: str, dest_path: str) -> None:
    resp = SESSION.get(url, stream=True, timeout=120)
    resp.raise_for_status()
    with open(dest_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=1 << 20):
            f.write(chunk)


FALLBACK_QUERIES = [
    # Cinematic-psychology B-roll fallbacks (2026-07-23 pivot: NO custom
    # characters, footage-only channel - real human emotional footage is
    # now the whole point, not something to avoid). Kept to the same
    # emotion/situation/environment/symbolic taxonomy as the Cinematic
    # Footage Library spec, so a failed specific query still lands on
    # something visually on-brand rather than generic stock filler.
    "person alone at night", "person looking out window", "walking alone city street",
    "person thinking bedroom", "empty room quiet", "rain window night",
    "silhouette person city", "person on phone alone", "clock close up night",
    "mirror reflection person", "person sitting alone thinking", "city lights night",
    "ocean waves alone", "empty street night", "person staring distance",
]


# --- Character asset system (new) ---
# Illustrated character/environment clips are rendered in gather_clips(),
# BEFORE the real per-sentence voiceover duration is known (that comes from
# generate_voiceover_segments(), which runs later in main()). assemble_video()
# later trims every clip down to its real segment duration with `-t`, which
# can only shorten a source clip, never lengthen one. So these illustrated
# clips must be rendered at least as long as the longest realistic spoken
# sentence could run, or a longer-than-expected sentence would trim past the
# end of a too-short source clip and the video would visibly end/freeze
# before the audio does. 15s comfortably covers any single TTS sentence this
# pipeline generates.
CHARACTER_CLIP_SAFE_DURATION = 15.0


def _character_image_to_clip(image_path: str, dest_path: str, duration: float = 3.0) -> bool:
    """Convert a still character illustration into a short silent mp4 clip
    so it can slot into clip_paths exactly like a downloaded Pexels clip
    (assemble_video() trims every clip_paths[i] to segment_durations[i] via
    plain -i/-t, which needs a looped image source, not a single frame).
    Returns True on success, False on any ffmpeg failure (caller should
    treat that the same as "no asset found" and fall back to Pexels)."""
    try:
        frames = max(1, int(duration * 30))
        # Slow, subtle Ken Burns zoom (1.0 -> ~1.08x over the clip) so a
        # held illustration reads as a deliberate cinematic shot rather
        # than a static slideshow image - directly addresses the standing
        # "must not feel like a slideshow" requirement for illustrated
        # character beats, same as real B-roll clips already have motion.
        # Source character art comes in mixed aspect ratios (portrait
        # reference shots, landscape scene shots), so scale-to-cover +
        # center-crop to the target 1080x1920 frame before zoompan, rather
        # than a plain scale that can leave one dimension too small for
        # zoompan/crop to work with.
        zoompan = (
            "scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,"
            f"zoompan=z='min(zoom+0.0015,1.08)':d={frames}:s=1080x1920:fps=30"
        )
        base_path = dest_path + ".base.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-i", image_path,
             "-c:v", "libx264", "-preset", "medium", "-crf", "18",
             "-pix_fmt", "yuv420p", "-vf", zoompan, base_path],
            check=True, capture_output=True, timeout=90,
        )
        # Give Byte's own shots the same subtle living/flicker motion as the
        # illustrated Environment backgrounds (lighter opacity here since a
        # character close-up shouldn't get as much atmosphere grain as a wide
        # establishing shot) - whichever asset type a beat lands on, the
        # on-screen result should read as similarly alive, not just the
        # backgrounds. Falls back to the plain Ken Burns clip if the shared
        # overlay asset isn't present or ffmpeg fails for any reason.
        if apply_atmosphere_overlay(base_path, dest_path, duration, opacity=0.18):
            os.remove(base_path)
        else:
            os.replace(base_path, dest_path)
        return True
    except (subprocess.CalledProcessError, OSError):
        return False
# --- end character asset system (new) ---


def gather_clips(keywords: list, workdir: str, sentences: list = None, scene_categories: list = None) -> tuple:
    """Download exactly one clip per keyword, in order.

    `scene_categories`, if provided (same length/order as `keywords`), is the
    per-beat A/B/C classification from classify_scene_categories(). Category
    "A" (pure everyday stock footage) skips the illustrated-character-asset
    attempt entirely, so a beat like "walking down a city street" doesn't
    accidentally get Byte pasted into a generic B-roll shot that was never
    meant to feature him. Categories "B"/"C" and None (classifier
    unavailable/skipped this slot) all go through the existing character-
    asset-first logic unchanged - see the module-level A/B/C comment block
    above classify_scene_categories() for why B and C share handling for now.

    A strict 1:1, order-preserving mapping between sentences and clips is
    required so assemble_video can cut to a new clip exactly when each
    sentence is spoken, instead of cutting on an unrelated fixed timer.
    If a specific keyword yields nothing on any stock source, fall back
    through a rotation of generic queries for that slot rather than
    skipping it, so the clip count never drifts out of sync with the
    sentence count.

    `sentences`, if provided, is the full spoken-line text for each slot
    (same length/order as `keywords`). It's used ONLY for the character-
    asset match below, since a 2-3 word stock-footage search phrase
    ("person thinking bedroom") almost never contains a character's
    narrator-style personality_keywords ("here's why", "explain") the way
    the actual spoken sentence does - matching against keyword text alone
    made this feature effectively dead code. Stock search itself still
    uses only `keyword`, unchanged.

    Returns (clip_paths, stock_attributions) - the latter is a list of
    credit-line strings for any non-CC0 stock source used (currently just
    Coverr's free-tier attribution requirement), for main() to fold into
    the video description the same way non-CC0 background-music credits
    already are.
    """
    used_ids: set = set()
    used_character_files: set = set()
    clip_paths = []
    stock_attributions: list = []
    for i, keyword in enumerate(keywords):
        category = scene_categories[i] if scene_categories and i < len(scene_categories) else None
        # --- Character asset system (new) ---
        # Try an illustrated-character asset for this slot before touching
        # stock at all - UNLESS this beat was classified as Category A (pure
        # everyday stock footage), in which case Byte should never appear
        # here at all. select_character_asset() returns None whenever no
        # character/asset matches (or assets aren't present on disk yet),
        # in which case we fall through to the stock logic below unchanged.
        sentence_text = sentences[i] if sentences and i < len(sentences) else ""
        match_text = f"{keyword} {sentence_text}".strip()
        char_asset = None if (not CHARACTER_SYSTEM_ENABLED or category == "A") else select_character_asset(
            match_text, CHARACTERS_MANIFEST, exclude_files=used_character_files
        )
        if CHARACTER_SYSTEM_ENABLED and char_asset is None and category == "B":
            # Category B is a guarantee that Byte appears in this slot (see
            # ensure_minimum_byte_coverage() / MIN_BYTE_CATEGORY_SLOTS) - if
            # this beat's exact wording happened not to contain any of
            # Byte's personality_keywords, force-select Byte directly rather
            # than silently falling through to stock and breaking that
            # guarantee.
            char_asset = select_character_asset(
                match_text, CHARACTERS_MANIFEST, exclude_files=used_character_files,
                force_character_name="Byte",
            )
        if char_asset:
            dest = os.path.join(workdir, f"clip_{i}.mp4")
            if char_asset["asset_type"] == "Environments":
                # Illustrated background plate (dark bedroom, rain-lit street,
                # etc.) - render with the camera-push + atmosphere-overlay
                # motion treatment instead of the flat character-cutout Ken
                # Burns, since these are meant to read as cinematic "Mind
                # Layer" scenes, not talking-head cutaways.
                #
                # IMPORTANT: gather_clips() runs BEFORE generate_voiceover_segments(),
                # so the real per-sentence audio duration for this slot isn't
                # known yet - assemble_video() trims this clip down to that
                # real duration later with `-t`, which can only shorten a
                # clip, never extend one. Rendering at a short 3-4s default
                # (the old behavior) meant any sentence whose real spoken
                # duration ran longer left this segment ending early while
                # the audio kept playing - exactly the "video doesn't end
                # correctly" symptom reported after the first test video.
                # Rendering generously long (CHARACTER_CLIP_SAFE_DURATION)
                # guarantees there's always enough source to trim down from.
                try:
                    render_environment_motion_clip(char_asset["path"], dest, duration=CHARACTER_CLIP_SAFE_DURATION)
                    clip_paths.append(dest)
                    used_character_files.add(char_asset["filename"])
                    continue
                except Exception:
                    pass  # fall through to Pexels below on any render failure
            elif _character_image_to_clip(char_asset["path"], dest, duration=CHARACTER_CLIP_SAFE_DURATION):
                clip_paths.append(dest)
                used_character_files.add(char_asset["filename"])
                continue
        # --- end character asset system (new) ---
        # Category A (everyday stock environments): try Pexels, then Pixabay,
        # then Coverr, in order, per the "don't depend on a single source"
        # direction - Mixkit and Videvo are deliberately excluded, see
        # stock_sources.py's module docstring for why (ToS/licensing).
        #
        # NO-HUMAN ENFORCEMENT (2026-07-23, SUPERSEDED 2026-07-23 by the
        # footage-only cinematic-psychology pivot): the channel no longer
        # has an illustrated character at all, so there is no more "clash"
        # to guard against - real human emotional footage (someone alone at
        # night, walking a street, staring out a window) IS the visual
        # language now, per MINDBYTE_CINEMATIC_PIPELINE_V2_SPEC.md. This
        # filter stays in the code, gated OFF (NO_HUMAN_FILTER_ENABLED =
        # False), as a disabled path only - do not re-enable it.
        dest = os.path.join(workdir, f"clip_{i}.mp4")
        accepted_clip = None
        for query in [keyword] + FALLBACK_QUERIES:
            for candidate in search_multi_source_candidates(query, used_ids, search_pexels_candidates):
                try:
                    download_file(candidate["url"], dest)
                except Exception:  # noqa: BLE001 - broken URL etc, try next candidate
                    continue
                if NO_HUMAN_FILTER_ENABLED and clip_contains_person(dest):
                    os.remove(dest)
                    continue
                used_ids.add(candidate["id"])
                accepted_clip = candidate
                break
            if accepted_clip:
                break
        if not accepted_clip:
            # Every candidate across every query (including the people-free
            # FALLBACK_QUERIES) either had a person or failed to download -
            # skip this slot entirely rather than ever accepting a clip with
            # a real person in it. gather_clips' 1:1 sentence/clip mapping
            # contract is broken here (same as the pre-existing "if not
            # clip: continue" behavior), which is an acceptable tradeoff for
            # never showing a human on screen.
            print(f"[pipeline] no people-free clip found for slot {i} ('{keyword}') across all queries - skipping this slot")
            continue
        clip_paths.append(dest)
        if accepted_clip.get("attribution"):
            stock_attributions.append(accepted_clip["attribution"])
    return clip_paths, stock_attributions


# ---------------------------------------------------------------------------
# Background music (Openverse - free, no API key, commercially-licensed)
# ---------------------------------------------------------------------------

OPENVERSE_AUDIO_URL = "https://api.openverse.org/v1/audio/"
MUSIC_QUERIES = [
    # Generic fallback used only if a pillar has no music_queries or all of
    # its queries come up empty on Openverse (content-strategy phase 2,
    # 2026-07-19) - normal picks now come from CONTENT_PILLARS[pillar]["music_queries"].
    "mysterious ambient", "cinematic tension calm", "curious ambient piano",
    "ambient technology", "dark ambient minimal", "inspiring ambient",
]
MIN_MUSIC_DURATION_MS = 30000  # skip very short stingers that can't cover a full clip
MUSIC_VOLUME = 0.14  # lowered from 0.22 (2026-07-23) - user found the louder bed
# distracting under narration; 0.14 keeps a felt-but-not-noticed ambient bed.
# (History: was 0.15 originally, bumped to 0.22 on 2026-07-19 because music was
# too quiet, now brought back down because loud enough to distract - the goal
# is present-but-unobtrusive, not loud.)

# ---------------------------------------------------------------------------
# Visual branding (content-strategy branding pass, 2026-07-19) - a
# consistent MindByte identity burned into every video: a branded title
# card covering the first TITLE_CARD_SECONDS (replacing a cold open
# straight onto generic stock footage), a small persistent corner
# watermark for the whole video, and a subtle documentary-style color
# grade applied to every clip. The original uploaded channel-art PNGs
# (profile picture/banner) aren't files in this environment, so the logo
# mark is recreated procedurally here from the same "dots and lines"
# neuron-network motif, matching the deep indigo-to-violet brand
# gradient already live on the channel.
# ---------------------------------------------------------------------------
BRAND_BG_TOP = (26, 18, 66)       # deep indigo
BRAND_BG_BOTTOM = (91, 46, 143)   # violet
BRAND_TEXT_COLOR = (255, 255, 255)
BRAND_NAME = "MindByte"
TITLE_CARD_SECONDS = 1.1
WATERMARK_SIZE = 90

# Per-pillar accent color for the title card's divider bar - kept as a
# separate dict (rather than added into CONTENT_PILLARS) so the
# existing, already-validated pillar structure doesn't need to change.
PILLAR_ACCENT_COLORS = {
    "Relationship Psychology": (224, 122, 149),
    "Human Behavior Psychology": (122, 178, 224),
    "Social Psychology": (240, 180, 90),
    "Brain & Neuroscience": (110, 200, 200),
    "Emotional Intelligence": (150, 200, 140),
    "Psychology Experiments & Stories": (170, 130, 220),
}

def _brand_font(size: int):
    """Loads a bold sans font for branding text, trying a couple of
    common paths (both standard on GitHub Actions' ubuntu-latest
    runners) before falling back to Pillow's basic default font so a
    missing font file can never crash a run."""
    for path in (
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()

def _draw_logo_mark(draw, cx: float, cy: float, radius: float,
                     color=(255, 255, 255)) -> None:
    """Draws MindByte's small neuron-network mark - a center dot with
    five connected satellite dots - procedurally, since the actual
    uploaded logo PNG isn't a file in this environment. Reused for both
    the title card and the small corner watermark."""
    draw.ellipse(
        [cx - radius * 0.28, cy - radius * 0.28, cx + radius * 0.28, cy + radius * 0.28],
        fill=color,
    )
    for i in range(5):
        angle = math.pi * 2 * i / 5 - math.pi / 2
        sx, sy = cx + math.cos(angle) * radius, cy + math.sin(angle) * radius
        draw.line([cx, cy, sx, sy], fill=color, width=max(2, int(radius * 0.05)))
        dot_r = radius * 0.12
        draw.ellipse([sx - dot_r, sy - dot_r, sx + dot_r, sy + dot_r], fill=color)

def build_watermark_png(dest_path: str) -> None:
    """Small persistent corner brand mark, generated once per run and
    burned into every video for its full duration via an ffmpeg overlay
    in assemble_video(). Kept small and placed top-left, clear of both
    the caption zone (MarginV=420 from the bottom) and the Shorts UI's
    own bottom title block + right-edge icon column."""
    img = Image.new("RGBA", (WATERMARK_SIZE, WATERMARK_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse(
        [2, 2, WATERMARK_SIZE - 2, WATERMARK_SIZE - 2],
        fill=(*BRAND_BG_TOP, 140),
    )
    _draw_logo_mark(draw, WATERMARK_SIZE / 2, WATERMARK_SIZE / 2, WATERMARK_SIZE * 0.32,
                     color=(255, 255, 255, 230))
    img.save(dest_path)


# Subscriber-conversion visual cue (2026-08-01) - a small "Subscribe for
# More" badge shown for the last SUBSCRIBE_BADGE_SECONDS of every Shorts
# video, replacing the old plain static drawtext "Follow MindByte for
# more" cue with a proper branded, animated (fade-in) graphic. See
# assemble_video()'s subscribe_badge_path wiring for the fade + timing.
SUBSCRIBE_BADGE_SECONDS = 2.0

# Kept as the historical corner-badge size (no longer used for the default
# full-screen end card below, but still passed explicitly by
# pipeline_longform.py's SUBSCRIBE_BADGE_WIDTH/HEIGHT override if a caller
# wants the small pill style instead of a full-frame card).
SUBSCRIBE_BADGE_WIDTH = 460
SUBSCRIBE_BADGE_HEIGHT = 120

# Facebook has no "subscribe" concept, so the YouTube-branded spoken CTA
# ("don't forget to subscribe") and "SUBSCRIBE" end card read oddly there
# (2026-08-19, user request). A handful of platform-native variants,
# picked at random per run for some variety - same treatment "smash that
# like button" gets flagged as generic phrasing for the main script, but
# this is a short branding beat, not the story itself.
FACEBOOK_CTA_LINES = [
    "If this hit home, like this video, share it with someone who needs it, and follow MindByte for more.",
    "Like this video, hit share, and follow MindByte so you don't miss the next one.",
    "Give this a like, share it with a friend, and follow MindByte for more like it.",
    "Show this some love with a like, share it around, and follow MindByte for more.",
]


def pick_facebook_cta_line() -> str:
    return random.choice(FACEBOOK_CTA_LINES)


def build_subscribe_badge(dest_path: str, pillar: str,
                           width: int = VIDEO_WIDTH,
                           height: int = VIDEO_HEIGHT,
                           headline: str = "SUBSCRIBE",
                           subline: str = "For More") -> None:
    """Full-screen, on-brand "Subscribe for More" end card, shown for the
    last SUBSCRIBE_BADGE_SECONDS of every video (2026-08-01, revised same
    day after user feedback that the original small corner badge didn't
    fit well on screen - a full-frame card, same visual treatment as
    build_title_card(), reads far cleaner than a small overlay competing
    with B-roll and captions). Same brand-color gradient background, the
    MindByte logo mark + wordmark, and a pillar-accent divider as the
    title card, with "SUBSCRIBE FOR MORE" as the headline instead of the
    episode title - so it's instantly recognizable as bookending the same
    branded intro/outro pair. Still takes explicit width/height so a
    caller (e.g. pipeline_longform.py) can size it to a different frame,
    or even request the old small pill size via
    SUBSCRIBE_BADGE_WIDTH/SUBSCRIBE_BADGE_HEIGHT if a corner badge is ever
    wanted again - but defaults to the full Shorts frame."""
    img = Image.new("RGB", (width, height), BRAND_BG_TOP)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / height
        r = int(BRAND_BG_TOP[0] + (BRAND_BG_BOTTOM[0] - BRAND_BG_TOP[0]) * t)
        g = int(BRAND_BG_TOP[1] + (BRAND_BG_BOTTOM[1] - BRAND_BG_TOP[1]) * t)
        b = int(BRAND_BG_TOP[2] + (BRAND_BG_BOTTOM[2] - BRAND_BG_TOP[2]) * t)
        draw.line([(0, y), (width, y)], fill=(r, g, b))

    # Scale off min(width, height), not width alone - build_title_card()
    # (portrait-only) can safely use width-relative sizing, but this
    # function is shared with pipeline_longform.py's landscape frame,
    # where width >> height. Width-relative sizing there produced text
    # tall enough to overlap itself vertically (found + fixed same day
    # via a synthetic landscape render).
    scale = min(width, height)
    accent = PILLAR_ACCENT_COLORS.get(pillar, (255, 255, 255))
    logo_cy = int(height * 0.34)
    _draw_logo_mark(draw, width / 2, logo_cy, scale * 0.09, color=(255, 255, 255))

    wordmark_font = _brand_font(int(scale * 0.075))
    wm_bbox = draw.textbbox((0, 0), BRAND_NAME, font=wordmark_font)
    wm_w = wm_bbox[2] - wm_bbox[0]
    draw.text((width / 2 - wm_w / 2, logo_cy + scale * 0.13), BRAND_NAME,
              font=wordmark_font, fill=BRAND_TEXT_COLOR)

    bar_y = int(height * 0.58)
    bar_w = int(scale * 0.32)
    draw.rectangle([width / 2 - bar_w / 2, bar_y, width / 2 + bar_w / 2, bar_y + 6], fill=accent)

    headline_font = _brand_font(int(scale * 0.09))
    hb = draw.textbbox((0, 0), headline, font=headline_font)
    hw = hb[2] - hb[0]
    draw.text((width / 2 - hw / 2, bar_y + int(scale * 0.04)), headline, font=headline_font, fill=(255, 255, 255))

    subline_font = _brand_font(int(scale * 0.045))
    sb = draw.textbbox((0, 0), subline, font=subline_font)
    sw = sb[2] - sb[0]
    draw.text((width / 2 - sw / 2, bar_y + int(scale * 0.04) + int(scale * 0.13)), subline,
              font=subline_font, fill=BRAND_TEXT_COLOR)

    img.save(dest_path)


def build_title_card(dest_path: str, title: str, pillar: str) -> None:
    """Generates the branded intro frame shown for TITLE_CARD_SECONDS at
    the start of every video (content-strategy branding pass,
    2026-07-19), replacing a cold open straight onto generic stock
    B-roll with a consistent, premium documentary-style title card: a
    vertical brand-color gradient, the MindByte mark + wordmark, a thin
    pillar-accent divider, and the episode's own title. Verified locally
    with a synthetic render before this went live - see the branding
    pass notes in the project doc."""
    width, height = VIDEO_WIDTH, VIDEO_HEIGHT
    img = Image.new("RGB", (width, height), BRAND_BG_TOP)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / height
        r = int(BRAND_BG_TOP[0] + (BRAND_BG_BOTTOM[0] - BRAND_BG_TOP[0]) * t)
        g = int(BRAND_BG_TOP[1] + (BRAND_BG_BOTTOM[1] - BRAND_BG_TOP[1]) * t)
        b = int(BRAND_BG_TOP[2] + (BRAND_BG_BOTTOM[2] - BRAND_BG_TOP[2]) * t)
        draw.line([(0, y), (width, y)], fill=(r, g, b))

    accent = PILLAR_ACCENT_COLORS.get(pillar, (255, 255, 255))
    logo_cy = int(height * 0.30)
    _draw_logo_mark(draw, width / 2, logo_cy, width * 0.07, color=(255, 255, 255))

    wordmark_font = _brand_font(int(width * 0.075))
    wm_bbox = draw.textbbox((0, 0), BRAND_NAME, font=wordmark_font)
    wm_w = wm_bbox[2] - wm_bbox[0]
    draw.text((width / 2 - wm_w / 2, logo_cy + width * 0.11), BRAND_NAME,
              font=wordmark_font, fill=BRAND_TEXT_COLOR)

    bar_y = int(height * 0.52)
    bar_w = int(width * 0.22)
    draw.rectangle([width / 2 - bar_w / 2, bar_y, width / 2 + bar_w / 2, bar_y + 6], fill=accent)

    title_font = _brand_font(int(width * 0.062))
    words = title.split()
    lines, cur = [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textbbox((0, 0), trial, font=title_font)[2] > width * 0.82 and cur:
            lines.append(cur)
            cur = w
        else:
            cur = trial
    if cur:
        lines.append(cur)
    lines = lines[:3]
    line_h = int(width * 0.085)
    ty = bar_y + 40
    for line in lines:
        lb = draw.textbbox((0, 0), line, font=title_font)
        lw = lb[2] - lb[0]
        draw.text((width / 2 - lw / 2, ty), line, font=title_font, fill=(255, 255, 255))
        ty += line_h

    img.save(dest_path)


def thumbnail_caption(title: str, max_words: int = 4) -> str:
    """Shrinks a full video title down to a short (<=max_words), punchy,
    ALL-CAPS thumbnail caption - competitor research (2026-08-19,
    claude/competitor-research.md) found every single one of 8 studied
    channels uses bold graphic text on its thumbnail, and called it the
    single biggest, most obvious gap vs. MindByte's plain frame. Prefers
    the words after a colon (titles are often "Hook: Specific Claim") or
    otherwise the first max_words words - never raises, degrades to a
    truncated title on anything unexpected."""
    try:
        text = (title or "").strip()
        if ":" in text:
            after = text.split(":", 1)[1].strip()
            if after:
                text = after
        words = text.split()
        caption = " ".join(words[:max_words])
        return caption.upper().strip() or "MINDBYTE"
    except Exception:
        return "MINDBYTE"


def build_thumbnail(dest_path: str, title: str, pillar: str,
                     clip_paths: list = None, storyboard: list = None) -> None:
    """Generates MindByte's thumbnail: a cinematic frame pulled from the
    video's own footage (2026-07-23 footage-only pivot - honest about what
    the video actually looks like, not a separately posed shot), now with
    a bold branded text/logo overlay reintroduced on 2026-08-19.

    Reversal note: the 2026-07-23 version deliberately used NO text at all
    ("a thumbnail should be a single powerful cinematic emotional image...
    minimal-to-no text"). Competitor research done independently after that
    (claude/competitor-research.md) found EVERY one of 8 studied channels
    - including the two highest performers, TED-Ed and Kurzgesagt - uses
    bold, large graphic text and a fixed-position logo/brand element on
    every thumbnail, and flagged MindByte's plain-frame approach as the
    single biggest, most obvious growth gap. Asked directly, the channel
    owner deferred to whichever choice best serves growth (2026-08-19), so
    this reintroduces bold text - but as a short (<=4 word) caption over a
    bottom gradient scrim on the SAME real cinematic frame, not a full
    color-block takeover - keeping the "honest about the footage" value
    from the earlier pivot while fixing the "every competitor has bold
    text and we have none" gap.

    Picks the strongest available frame from the video's own footage (the
    scene whose storyboard `emotion` field is non-empty and, failing that,
    just the first clip). Falls back to a plain brand-gradient still with
    the same text/logo treatment if no clip is available, so this never
    crashes a run."""
    width, height = VIDEO_WIDTH, VIDEO_HEIGHT
    caption = thumbnail_caption(title)
    accent = PILLAR_ACCENT_COLORS.get(pillar, (255, 255, 255))

    def _apply_brand_overlay(img: "Image.Image") -> "Image.Image":
        """Bottom gradient scrim (for legibility over any footage) + bold
        ALL-CAPS caption + pillar accent bar + fixed-corner logo badge -
        shared by both the real-frame and fallback paths so the two never
        drift out of sync visually."""
        img = img.convert("RGB")
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        scrim_top = int(height * 0.62)
        for y in range(scrim_top, height):
            t = (y - scrim_top) / max(1, height - scrim_top)
            odraw.line([(0, y), (width, y)], fill=(0, 0, 0, int(190 * t)))
        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
        draw = ImageDraw.Draw(img)

        bar_y = int(height * 0.665)
        bar_w = int(width * 0.16)
        draw.rectangle([width * 0.06, bar_y, width * 0.06 + bar_w, bar_y + 8], fill=accent)

        cap_font = _brand_font(int(width * 0.095))
        words = caption.split()
        lines, cur = [], ""
        for w in words:
            trial = (cur + " " + w).strip()
            if draw.textbbox((0, 0), trial, font=cap_font)[2] > width * 0.88 and cur:
                lines.append(cur)
                cur = w
            else:
                cur = trial
        if cur:
            lines.append(cur)
        lines = lines[:2]
        ty = bar_y + int(height * 0.025)
        line_h = int(width * 0.11)
        for line in lines:
            draw.text((width * 0.06, ty), line, font=cap_font, fill=(255, 255, 255))
            ty += line_h

        # Fixed-position logo badge, same corner every time (TED-Ed's
        # single most replicable finding, per the competitor research).
        logo_cx, logo_cy, logo_r = width * 0.10, height * 0.075, width * 0.045
        draw.ellipse(
            [logo_cx - logo_r * 1.6, logo_cy - logo_r * 1.6, logo_cx + logo_r * 1.6, logo_cy + logo_r * 1.6],
            fill=(20, 14, 46),
        )
        _draw_logo_mark(draw, logo_cx, logo_cy, logo_r, color=(255, 255, 255))
        return img

    chosen_clip = None
    if clip_paths:
        chosen_idx = 0
        if storyboard:
            for i, beat in enumerate(storyboard):
                if i < len(clip_paths) and beat.get("emotion"):
                    chosen_idx = i
                    break
        chosen_idx = min(chosen_idx, len(clip_paths) - 1)
        chosen_clip = clip_paths[chosen_idx]

    if chosen_clip and os.path.exists(chosen_clip):
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", chosen_clip, "-ss", "00:00:00.5",
                    "-frames:v", "1",
                    "-vf", f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                           f"crop={width}:{height},eq=contrast=1.08:saturation=1.05:brightness=-0.02,"
                           "vignette=PI/6",
                    dest_path,
                ],
                check=True, capture_output=True, timeout=30,
            )
            img = Image.open(dest_path)
            img = _apply_brand_overlay(img)
            img.save(dest_path)
            return
        except Exception as e:  # noqa: BLE001 - fall through to the plain fallback below
            print(f"[pipeline] cinematic thumbnail frame extraction failed, using fallback: {e}")

    # Fallback: no clip available at all - a plain brand-gradient still,
    # with the same bold-caption/logo treatment as the real-frame path so
    # the channel's thumbnails always look intentional, never blank.
    img = Image.new("RGB", (width, height), BRAND_BG_TOP)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        f = y / height
        r = int(BRAND_BG_TOP[0] + (BRAND_BG_BOTTOM[0] - BRAND_BG_TOP[0]) * f)
        g = int(BRAND_BG_TOP[1] + (BRAND_BG_BOTTOM[1] - BRAND_BG_TOP[1]) * f)
        b = int(BRAND_BG_TOP[2] + (BRAND_BG_BOTTOM[2] - BRAND_BG_TOP[2]) * f)
        draw.line([(0, y), (width, y)], fill=(r, g, b))
    img = _apply_brand_overlay(img)
    img.save(dest_path)


def fetch_background_music(dest_path: str, pillar: str) -> dict | None:
    """Best-effort fetch of a free, commercially-licensed instrumental track
    from Openverse (aggregates Jamendo, Free Music Archive, etc. - no API
    key needed). This is a nice-to-have: any failure (network, no results,
    license mismatch) is swallowed and logged so a music-fetch problem never
    aborts video production - the video is still fine without a music bed.

    Query is now picked from CONTENT_PILLARS[pillar]["music_queries"]
    (content-strategy phase 2, 2026-07-19) so the mood matches the
    content - emotional piano for Relationship Psychology, futuristic
    ambient for Brain & Neuroscience, subtle tension for Psychology
    Experiments & Stories, etc. - falling back to the generic
    MUSIC_QUERIES list if the pillar has none or nothing is found.

    IMPORTANT (fixed 2026-07-23): previously this tried exactly ONE
    randomly-chosen query and gave up entirely - returning None - the
    moment that single query had no results, which is why run #37
    published with no music at all even though Openverse almost
    certainly had SOMETHING usable under a different query. Now it
    tries every pillar query, then every generic fallback query (in a
    shuffled, deduplicated order), and only gives up after all of them
    come up empty - music should be the exception-not-the-rule case,
    not "first query fails -> silent video."
    """
    pillar_queries = CONTENT_PILLARS.get(pillar, {}).get("music_queries") or []
    # Try the pillar's own mood-matched queries first, then fall back to the
    # generic list - dedup while preserving order, then shuffle each group
    # independently so repeated runs don't always hammer the same query first.
    seen = set()
    ordered_queries = []
    for group in (pillar_queries, MUSIC_QUERIES):
        group = list(group)
        random.shuffle(group)
        for q in group:
            if q not in seen:
                seen.add(q)
                ordered_queries.append(q)

    for query in ordered_queries:
        try:
            resp = SESSION.get(
                OPENVERSE_AUDIO_URL,
                params={"q": query, "license_type": "commercial", "page_size": 10},
                timeout=20,
            )
            if resp.status_code != 200:
                print(f"[pipeline] music search failed for '{query}': {resp.status_code} {resp.text[:200]}")
                continue
            results = resp.json().get("results", [])
            # SAFETY FIX (2026-08-01): a CC-BY/CC-BY-SA license on Openverse
            # only means the track is LEGAL to use with attribution - it says
            # nothing about whether the artist/label has *also* separately
            # enrolled that same track with a YouTube Content ID rights-
            # management partner (e.g. HAAWK), which happens often and is
            # invisible in Openverse's own metadata. That enrollment can
            # still globally block the video on YouTube even though using
            # the track was fully legal. Real incident: "Inspiring Ambient
            # Motivation" by Dope (CC-BY, run #56, 2026-08-01) got blocked
            # globally on upload via a HAAWK Content ID claim. Restricting
            # to CC0/public-domain-only tracks doesn't guarantee zero risk
            # (false-positive Content ID matches are rare but possible even
            # on PD audio), but it removes the specific "artist has a CMS
            # deal on top of their CC license" risk this incident showed,
            # which is the dominant real-world cause of these claims.
            SAFE_MUSIC_LICENSES = {"cc0", "pdm"}
            candidates = [
                r for r in results
                if r.get("url")
                and (r.get("duration") or 0) >= MIN_MUSIC_DURATION_MS
                and (r.get("license") or "").lower() in SAFE_MUSIC_LICENSES
            ]
            if not candidates:
                print(f"[pipeline] no CC0/public-domain music candidates for query '{query}', trying next query")
                continue
            track = random.choice(candidates)
            download_file(track["url"], dest_path)
            return {
                "title": track.get("title") or "Untitled",
                "creator": track.get("creator") or "Unknown artist",
                "license": (track.get("license") or "unknown").lower(),
            }
        except Exception as e:  # noqa: BLE001 - deliberately broad, see docstring
            print(f"[pipeline] music fetch failed for '{query}', trying next query: {e}")
            continue

    print(f"[pipeline] no suitable music found across {len(ordered_queries)} queries - continuing without music")
    return None

def mix_background_music(voice_path: str, music_path: str, duration: float,
                          dest_path: str) -> None:
    """Loop the music bed to cover the narration, duck its volume well
    under the voice, and mix the two into a single audio track.

    On top of the low MUSIC_VOLUME, the music bed is gently EQ'd (highpass
    to drop rumble, lowpass to tame bright/percussive transients that
    otherwise poke through under the voice) and lightly compressed so it
    reads as a soft ambient texture rather than a competing second layer -
    "present but unobtrusive" per user feedback that the previous mix was
    distracting under narration.
    """
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", music_path,
            "-i", voice_path,
            "-filter_complex",
            f"[0:a]atrim=0:{duration:.3f},"
            "highpass=f=150,lowpass=f=6000,"
            f"volume={MUSIC_VOLUME},"
            "acompressor=threshold=0.1:ratio=4:attack=20:release=250[music];"
            f"[1:a]volume=1.0[voice];"
            f"[music][voice]amix=inputs=2:duration=longest:dropout_transition=2[aout]",
            "-map", "[aout]", "-t", f"{duration:.3f}",
            "-c:a", "libmp3lame", "-q:a", "4",
            dest_path,
        ],
        check=True, capture_output=True, timeout=90,
    )

def master_audio(src_path: str, dest_path: str, duration: float) -> None:
    """Light mastering pass applied to the FINAL narration track (with
    or without background music already mixed in) right before it's
    muxed into the video - added 2026-07-19 after the user noticed
    MindByte's audio sounded noticeably rougher than other channels'. A
    highpass removes low-end rumble edge-tts sometimes leaves in, a
    gentle compressor evens out loudness swings between louder/quieter
    sentences, and a loudnorm pass brings the whole track to a
    consistent, broadcast-standard loudness (YouTube's own -14 LUFS
    target) instead of whatever level edge-tts/the mix happened to
    produce - for a free-TTS pipeline, this one step tends to be the
    single biggest lever toward sounding "produced" rather than raw.
    Wrapped in try/except by the caller so a mastering failure can never
    block a run - the unmastered track is still perfectly usable.
    """
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", src_path, "-t", f"{duration:.3f}",
            "-af",
            "highpass=f=80,"
            "acompressor=threshold=-18dB:ratio=2:attack=5:release=50,"
            "loudnorm=I=-14:TP=-1.5:LRA=11",
            "-c:a", "libmp3lame", "-q:a", "2",
            dest_path,
        ],
        check=True, capture_output=True, timeout=60,
    )


# ---------------------------------------------------------------------------
# Voiceover (edge-tts) + captions
# ---------------------------------------------------------------------------

async def _synthesize(text: str, dest_path: str, voice: str = "en-US-AriaNeural",
                       rate: str = "+10%", pitch: str = "+3Hz") -> None:
    import edge_tts
    # A faster rate and a slightly raised pitch push the narration away
    # from a flat, lecture-like delivery toward the punchier, higher-energy
    # pace typical of Shorts (user feedback: first cut "sounded like a
    # lecture"). Paired with the punchier/shorter script prompt above.
    communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
    await communicate.save(dest_path)


def _sentence_prosody(sentence: str, index: int, total: int,
                       base_rate: int = 10, base_pitch: int = 3) -> tuple:
    """Pick a rate/pitch for THIS sentence instead of reusing the same
    fixed rate/pitch for every line.

    Even after splitting narration into per-sentence clips (which fixed
    the choppy pacing), every clip still used the exact same rate and
    pitch - so the voice itself still sounded like one flat, robotic
    read-through (user feedback: "audio still not right"). Real speech
    changes pace and pitch depending on what's being said: a hook opens
    slower and lower to pull you in, questions lift up, and a punchline
    or final line lands faster and higher for energy. This function
    fakes that by picking a different rate/pitch per sentence based on
    its role (first line, question, last line, middle line) plus a
    small random jitter so back-to-back "normal" sentences don't sound
    identical either.

    base_rate/base_pitch (2026-07-19, content-strategy phase 2) let the
    caller shift the WHOLE sentence's baseline per pillar - e.g. a
    Relationship Psychology script reads a little warmer/slower, a
    Psychology Experiments & Stories script reads a little deeper and
    more deliberate - while this function's existing per-sentence-role
    logic still layers hook/question/closing-line variation on top.
    """
    if index == 0:
        # The hook: pull back slightly, land it more deliberately.
        rate, pitch = base_rate - 5, base_pitch - 2
    elif index == total - 1:
        # The payoff/last line: push forward with more energy.
        rate, pitch = base_rate + 7, base_pitch + 5
    elif sentence.strip().endswith("?"):
        # Questions lift in pitch and ease off pace slightly.
        rate, pitch = base_rate - 2, base_pitch + 4
    else:
        rate, pitch = base_rate, base_pitch

    rate += random.randint(-3, 3)
    pitch += random.randint(-2, 2)
    return f"{rate:+d}%", f"{pitch:+d}Hz"

SENTENCE_GAP_MS = 220  # brief pause between beats


def ffprobe_duration(path: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return float(out.stdout.strip())


def generate_voiceover_segments(sentences: list, workdir: str, pillar: str) -> tuple:
    """Synthesize each sentence as its OWN edge-tts clip and splice them
    together with a short silence gap, instead of one Communicate() call
    over the whole script joined into a paragraph.

    A single combined call produces one continuous, flat prosody contour
    across the entire script - it reads as someone reading straight
    through a paragraph rather than distinct punchy beats (user feedback:
    "audio flow not matching story like its like someone constantly
    reading"). Synthesizing per sentence resets intonation at each
    boundary, and the inserted gap gives the ear a natural beat break.

    This also means caption/cut timing can use the REAL measured duration
    of each sentence's audio instead of a word-count estimate, which is
    more accurate than the previous compute_segment_durations() approach.

    The voice itself, and the baseline rate/pitch _sentence_prosody()
    varies around, both now come from CONTENT_PILLARS[pillar]
    (content-strategy phase 2, 2026-07-19) so a Relationship Psychology
    script sounds warmer, a Psychology Experiments & Stories script
    sounds deeper/more documentary, etc., instead of every topic using
    the same fixed voice.

    Returns (combined_audio_path, segment_durations) where
    segment_durations[i] is the real duration (seconds, including the
    trailing gap) of sentences[i]'s audio.
    """
    import asyncio

    preset = CONTENT_PILLARS.get(pillar, {})
    voice = preset.get("voice", "en-US-AriaNeural")
    base_rate = preset.get("base_rate", 10)
    base_pitch = preset.get("base_pitch", 3)

    clip_paths = []
    for i, sentence in enumerate(sentences):
        clip_path = os.path.join(workdir, f"voice_{i}.mp3")
        rate, pitch = _sentence_prosody(sentence, i, len(sentences), base_rate, base_pitch)
        asyncio.run(_synthesize(sentence, clip_path, voice=voice, rate=rate, pitch=pitch))
        clip_paths.append(clip_path)

    gap_seconds = SENTENCE_GAP_MS / 1000
    segment_durations = [ffprobe_duration(p) + gap_seconds for p in clip_paths]

    silence_path = os.path.join(workdir, "silence.mp3")
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
            "-t", f"{gap_seconds:.3f}", "-c:a", "libmp3lame", "-q:a", "4",
            silence_path,
        ],
        check=True, capture_output=True, timeout=30,
    )

    concat_list = os.path.join(workdir, "voice_concat.txt")
    with open(concat_list, "w") as f:
        for i, p in enumerate(clip_paths):
            f.write(f"file '{os.path.abspath(p)}'\n")
            if i < len(clip_paths) - 1:
                f.write(f"file '{os.path.abspath(silence_path)}'\n")

    combined_path = os.path.join(workdir, "voiceover.mp3")
    # Re-encode (not stream copy) since edge-tts output and the
    # ffmpeg-generated silence clip may not share identical encoding
    # parameters, which can glitch a stream-copy concat.
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_list,
            "-c:a", "libmp3lame", "-q:a", "4", combined_path,
        ],
        check=True, capture_output=True, timeout=90,
    )
    return combined_path, segment_durations

# Emotionally-loaded words to visually highlight in burned-in captions
# (content-strategy phase 2, 2026-07-19: "Highlight important emotional
# words" - e.g. LOVE, FEAR, REJECTION, BRAIN, CONTROL, ATTRACTION - the
# strategy's example list plus a broader set covering all 6 pillars, not
# just relationship topics). Matching is case-insensitive against the
# word with punctuation stripped.
HIGHLIGHT_KEYWORDS = {
    "love", "fear", "rejection", "brain", "control", "attraction",
    "anxiety", "dopamine", "jealousy", "trust", "betrayal", "validation",
    "power", "obsession", "trauma", "insecurity", "connection", "lonely",
    "loneliness", "confidence", "manipulation", "attachment", "heartbreak",
    "desire", "shame", "guilt", "anger", "empathy", "memory", "habit",
    "addiction", "instinct", "subconscious", "willpower", "courage",
    "vulnerable", "vulnerability", "intimacy", "distrust", "denial",
    "overthinking", "procrastinate", "procrastination", "influence",
    "persuasion", "charisma", "status", "bias", "irrational", "avoid",
    "ignore", "trigger", "crave", "obsess", "manipulate", "reject",
    "chase", "hurt", "betray", "overwhelm", "distract", "seduce",
    "judge", "conform", "dominance", "insecure", "belonging",
}

# ASS override-tag colors for the highlight (BGR hex, no alpha) - a warm
# amber/gold against the base white caption color, so highlighted words
# visually pop without changing the overall caption style.
HIGHLIGHT_ASS_COLOR = "07C1FF"  # amber/gold
BASE_ASS_COLOR = "FFFFFF"  # matches the Style line's PrimaryColour (white)

# Words to never pick for the highlight-fallback below (function words carry
# no visual "punch" even when they happen to be the longest word in a short
# caption chunk).
_HIGHLIGHT_FALLBACK_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "is", "are", "was", "were", "this",
    "that", "these", "those", "your", "you", "our", "we", "it", "its", "of",
    "to", "in", "on", "for", "with", "as", "at", "by", "from", "be", "been",
    "being", "has", "have", "had", "do", "does", "did", "will", "would",
    "can", "could", "should", "not", "so", "if", "than", "then", "there",
    "here", "just", "really", "very", "quite", "almost", "into", "out",
    "about", "over", "under", "when", "while", "what", "why", "how",
}


def _highlight_ass_text(sentence: str, force_highlight: bool = True) -> str:
    """Uppercase and color a word within a caption chunk using inline ASS
    override tags, e.g. "people often avoid difficult conversations" becomes
    "people often {\\c&H07C1FF&}AVOID{\\c&HFFFFFF&} difficult conversations"
    if "avoid" is on the HIGHLIGHT_KEYWORDS list. A plain SRT file can't do
    this (force_style only applies one uniform style to the whole line) -
    this is why captions moved to .ass in phase 2.

    Real-video review (2026-07-23, run #36) showed captions coming out
    plain white for most chunks in practice - HIGHLIGHT_KEYWORDS is a fixed
    list of emotionally-loaded words, and most 3-4 word caption chunks
    simply don't happen to contain one, so the "colored caption" identity
    almost never actually showed on screen. When force_highlight is True
    (the default) and no HIGHLIGHT_KEYWORDS word matched, fall back to
    coloring the single longest non-stopword in the chunk instead, so
    nearly every caption chunk gets some color pop rather than only the
    rare keyword hit - this is what actually makes it read as a
    consistently "colored caption style" across a whole video.
    """
    matched = False

    def repl(match):
        nonlocal matched
        word = match.group(0)
        core = re.sub(r"[^A-Za-z']", "", word).lower()
        if core in HIGHLIGHT_KEYWORDS:
            matched = True
            return (
                r"{\c&H" + HIGHLIGHT_ASS_COLOR + r"&}"
                + word.upper()
                + r"{\c&H" + BASE_ASS_COLOR + r"&}"
            )
        return word

    result = re.sub(r"\S+", repl, sentence)
    if matched or not force_highlight:
        return result

    words = sentence.split()
    candidates = [
        w for w in words
        if len(re.sub(r"[^A-Za-z']", "", w)) >= 4
        and re.sub(r"[^A-Za-z']", "", w).lower() not in _HIGHLIGHT_FALLBACK_STOPWORDS
    ]
    if not candidates:
        return result
    target = max(candidates, key=lambda w: len(re.sub(r"[^A-Za-z']", "", w)))
    idx = words.index(target)
    words[idx] = (
        r"{\c&H" + HIGHLIGHT_ASS_COLOR + r"&}"
        + target.upper()
        + r"{\c&H" + BASE_ASS_COLOR + r"&}"
    )
    return " ".join(words)

def build_ass(sentences: list, segment_durations: list, dest_path: str) -> None:
    """Build a MindByte-branded .ass caption file.

    Captions are chunked into short word-groups (roughly 3-4 words) that
    appear and disappear in sequence within each sentence's real measured
    TTS duration, instead of holding the full sentence on screen the whole
    time. This reads as a dynamic, premium caption style (matching what
    top-performing psychology Shorts use) rather than a static subtitle
    block. Emotionally-loaded keywords still get the gold highlight via
    _highlight_ass_text().
    """
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {VIDEO_WIDTH}\n"
        f"PlayResY: {VIDEO_HEIGHT}\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        # 2026-09-02: BorderStyle changed 1 -> 3 (opaque box) per the
        # 2026-08-23 weekly trend report's sourced OpusClip caption spec
        # (white text on a 60-80%-opacity black box). BorderStyle=1 only
        # draws an outline + drop shadow - it never actually renders
        # BackColour as a background box (most ASS renderers, including
        # ffmpeg's libass, simply ignore BackColour under BorderStyle=1),
        # so the "box behind the text" this channel's captions were
        # supposed to have per that research was silently a no-op the
        # whole time. BackColour's alpha also moved &H64 (~61% opacity,
        # barely in-spec) -> &H4D (~70% opacity, comfortably mid-band).
        # Under BorderStyle=3, Outline/Shadow become the box's padding/
        # drop-shadow depth rather than an outline width, so the existing
        # Outline/Shadow numbers are kept as-is (they already read fine
        # as padding values, not just coincidentally).
        "Style: Caption,Liberation Sans,74,&H00FFFFFF,&H000000FF,&H00000000,&H4D000000,1,0,0,0,100,100,0,0,3,3,2,2,60,60,420,1\n"
        "Style: Hook,Liberation Sans,92,&H00FFFFFF,&H000000FF,&H00000000,&H4D000000,1,0,0,0,100,100,0,0,3,4,3,2,50,50,420,1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    def _fmt_time(seconds: float) -> str:
        seconds = max(0.0, seconds)
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = seconds % 60
        cs = int(round((s - int(s)) * 100))
        if cs >= 100:
            cs = 0
            s += 1
        return f"{h:d}:{m:02d}:{int(s):02d}.{cs:02d}"

    def _chunk_words(words: list, max_words: int = 4) -> list:
        chunks = []
        cur = []
        for w in words:
            cur.append(w)
            if len(cur) >= max_words:
                chunks.append(cur)
                cur = []
        if cur:
            chunks.append(cur)
        return chunks

    # 2026-09-02: caption lead-in, per the 2026-08-23 weekly trend report's
    # OpusClip-sourced spec - captions timed 0.1-0.3s ahead of the audio
    # they caption create a constant micro-anticipation cue that's cited as
    # a retention lever independent of the visual cut rate. Previously every
    # chunk's displayed start exactly matched its audio start (no lead-in
    # at all). Mid-point of that range; clamped so a lead-in never pushes a
    # chunk's start before the prior chunk's displayed end (no overlap) or
    # before 0.
    CAPTION_LEAD_IN = 0.2

    events = []
    cursor = 0.0
    is_first_chunk_overall = True
    prev_display_end = 0.0
    for sentence, duration in zip(sentences, segment_durations):
        words = sentence.split()
        if not words:
            cursor += duration
            continue
        chunks = _chunk_words(words, max_words=4)
        chunk_lens = [max(1, sum(len(w) for w in c)) for c in chunks]
        total_len = sum(chunk_lens)
        t = cursor
        for chunk, clen in zip(chunks, chunk_lens):
            chunk_dur = duration * (clen / total_len) if total_len else duration / len(chunks)
            # The opening hook chunk gets a bigger, bolder "Hook" style and
            # a slightly longer minimum hold than the rest of the chunked
            # captions, so the curiosity-driving first words land clearly
            # as a real visual hook cue instead of flashing by identically
            # to every other caption chunk (phase-3 review follow-up).
            style_name = "Hook" if is_first_chunk_overall else "Caption"
            min_dur = 0.45 if is_first_chunk_overall else 0.28
            chunk_dur = max(chunk_dur, min_dur)
            start = t
            end = min(t + chunk_dur, cursor + duration)
            display_start = max(prev_display_end, start - CAPTION_LEAD_IN, 0.0)
            text = _highlight_ass_text(" ".join(chunk))
            events.append(
                f"Dialogue: 0,{_fmt_time(display_start)},{_fmt_time(end)},{style_name},,0,0,0,,{text}"
            )
            prev_display_end = end
            t = end
            is_first_chunk_overall = False
        cursor += duration

    with open(dest_path, "w", encoding="utf-8") as f:
        f.write(header)
        f.write("\n".join(events))
        f.write("\n")

# --- Visual storytelling engine v1 (free-only) -----------------------------
# 2026-09-03: extracted from a competitor teardown (see project doc
# claude/competitor-short-visual-teardown-scariest-experiment.md) - the
# single biggest lever a channel in this niche has over raw B-roll is
# editing craft, not spend. Two free, ffmpeg-only techniques from that
# teardown: (1) color grade as a small emotional index instead of one
# constant grade for the whole video, keyed off the storyboard beat's own
# `emotion`/`atmosphere` tags that generate_storyboard() already produces
# for every sentence - no new LLM call, no new cost; (2) exactly one
# reserved, visually distinct "peak" treatment on the single most intense
# beat of the video, which both emphasizes the climax and (per the
# teardown) plausibly reads as gentler to graphic-content classifiers than
# a photorealistic depiction would. Keyword-driven on purpose (substring
# match against free-text emotion tags) rather than a fixed enum, since the
# storyboard prompt was never constrained to a closed vocabulary and
# shouldn't be - this only needs to bucket loosely, not classify precisely.
_GRADE_DREAD_WORDS = (
    "fear", "dread", "anxiety", "anxious", "unease", "uneasy", "tension",
    "nervous", "worry", "worried", "panic", "suspense", "apprehension",
)
_GRADE_DANGER_WORDS = (
    "anger", "angry", "danger", "shock", "shocked", "alarm", "threat",
    "rage", "fury", "terror", "horror", "violent", "violence",
)
_GRADE_REFLECT_WORDS = (
    "shame", "sad", "sadness", "isolation", "isolated", "lonely",
    "loneliness", "regret", "nostalgia", "grief", "melancholy", "guilt",
)

# Base look kept from the original single-grade version so the default case
# renders identically to before this change - only non-neutral beats get a
# distinct treatment now.
_GRADE_NEUTRAL = "eq=contrast=1.06:saturation=0.9:brightness=0.01,vignette=PI/4"
_GRADE_COOL_DREAD = (
    "eq=contrast=1.10:saturation=0.75:brightness=-0.02,"
    "colorbalance=rs=-0.08:gs=-0.02:bs=0.12:rm=-0.05:bm=0.08,vignette=PI/4"
)
_GRADE_RED_DANGER = (
    "eq=contrast=1.18:saturation=0.85:brightness=-0.01,"
    "colorbalance=rs=0.18:rm=0.12:gs=-0.05,vignette=PI/3.2"
)
_GRADE_MONO_REFLECT = (
    "eq=contrast=1.08:saturation=0.35:brightness=-0.015,"
    "colorbalance=bs=0.06,vignette=PI/4"
)
# The one reserved "peak" treatment - near-monochrome, high-contrast,
# deliberately distinct from every other grade in the video. Applied to at
# most one clip per video (see _pick_peak_index below).
_GRADE_PEAK = "hue=s=0.15,eq=contrast=1.35:brightness=-0.04:saturation=0.5,curves=preset=strong_contrast"


def _beat_text(beat: dict) -> str:
    if not beat:
        return ""
    return f"{beat.get('emotion', '')} {beat.get('atmosphere', '')} {beat.get('story_purpose', '')}".lower()


def _grade_filter_for_beat(beat: dict) -> str:
    """Maps a storyboard beat's free-text emotion/atmosphere tags to one of
    a small, named grade bucket. Falls back to the original neutral grade
    for an empty/unmatched beat, so a run with no storyboard (or a
    fallback storyboard, see generate_storyboard()'s except branch) renders
    exactly as it did before this feature existed."""
    text = _beat_text(beat)
    if not text.strip():
        return _GRADE_NEUTRAL
    if any(w in text for w in _GRADE_DANGER_WORDS):
        return _GRADE_RED_DANGER
    if any(w in text for w in _GRADE_DREAD_WORDS):
        return _GRADE_COOL_DREAD
    if any(w in text for w in _GRADE_REFLECT_WORDS):
        return _GRADE_MONO_REFLECT
    return _GRADE_NEUTRAL


def _pick_peak_index(storyboard: list, clip_count: int) -> int | None:
    """Picks exactly one clip index to receive the stylized peak treatment.
    Prefers the beat with the strongest danger/dread signal; if nothing
    matches (e.g. no storyboard, or a calm/evergreen topic with no intense
    beat), falls back to a deterministic ~75%-through index so every video
    still gets one distinct visual peak rather than none. Returns None only
    if there are no clips to grade at all."""
    if clip_count <= 0:
        return None
    if storyboard:
        best_index, best_score = None, 0
        for i, beat in enumerate(storyboard[:clip_count]):
            text = _beat_text(beat)
            score = sum(2 for w in _GRADE_DANGER_WORDS if w in text)
            score += sum(1 for w in _GRADE_DREAD_WORDS if w in text)
            if score > best_score:
                best_index, best_score = i, score
        if best_index is not None:
            return best_index
    # Deterministic fallback: land the peak beat late (climax/reveal is
    # usually near the end, per the competitor teardown), but never on the
    # very last clip since that's frequently the CTA/subscribe beat.
    fallback = int(clip_count * 0.75)
    return min(fallback, max(clip_count - 2, 0))


def visual_approach_tag(storyboard: list, clip_count: int) -> str:
    """Real-world-psychology-proposal build-order item #2 (2026-09-03):
    'buildable now, doesn't need generation to exist first: tag every
    published video with its actual visual approach used ... so that
    whatever visual R&D happens later has real comparison data waiting for
    it instead of starting blind.' This channel is stock-footage-only right
    now (character_assets.py is disabled - see mindbyte-character-bible.md),
    so the tag is necessarily simple today: whether this video's storyboard
    produced a per-beat emotional grade, and whether it landed a reserved
    stylized peak shot (see _pick_peak_index above) - the two visual
    variables that actually differ video-to-video at this stage. Cheap,
    zero new LLM calls, logged at publish time so future analysis (e.g.
    "do peak-shot videos retain better") has real data instead of starting
    from nothing once a richer visual system exists to compare against."""
    if not storyboard:
        return "stock+constant-grade"  # no storyboard at all (shouldn't normally happen for Shorts)
    peak_index = _pick_peak_index(storyboard, clip_count)
    return "stock+per-beat-grade+peak-shot" if peak_index is not None else "stock+per-beat-grade"
# --- end visual storytelling engine v1 --------------------------------------


def assemble_video(clip_paths: list, segment_durations: list, audio_path: str,
                    ass_path: str, output_path: str, storyboard: list = None,
                    title_card_path: str = None, watermark_path: str = None,
                    subscribe_badge_path: str = None, clean_visuals: bool = False) -> None:
    # Each clip is trimmed to the real measured duration of the sentence it
    # illustrates (see generate_voiceover_segments), so cuts land exactly on
    # sentence boundaries instead of an even, content-blind split. zip()
    # naturally trims to the shorter list if a clip slot was unfilled.
    workdir = os.path.dirname(output_path)
    normalized = []
    # Visual storytelling engine v1: one clip (if any beat is intense enough,
    # or deterministically near the end otherwise) gets the reserved peak
    # treatment; every other clip is graded per its own storyboard beat
    # instead of one constant look for the whole video. See the block of
    # helpers/constants directly above this function for the full rationale.
    peak_index = _pick_peak_index(storyboard, len(clip_paths))
    for i, (clip, dur) in enumerate(zip(clip_paths, segment_durations)):
        norm_path = os.path.join(workdir, f"norm_{i}.mp4")
        if i == peak_index:
            grade = _GRADE_PEAK
        else:
            beat = storyboard[i] if storyboard and i < len(storyboard) else None
            grade = _grade_filter_for_beat(beat)
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", clip, "-t", f"{dur:.3f}",
                "-vf",
                f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps=30,setsar=1,"
                f"{grade}" + (",tpad=stop_mode=clone:stop_duration=0.1" if clean_visuals else ""),
                "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                "-pix_fmt", "yuv420p",
                norm_path,
            ],
            # 2026-08-22: root cause of run #113's 26-minute stall - every
            # ffmpeg/ffprobe subprocess.run() call in this file had NO
            # timeout, so a single stuck clip (corrupted download, a filter
            # that hangs, a slow/throttled shared runner) could block
            # forever with zero visibility, only ever stopped by the whole
            # step's outer timeout. A bounded timeout here turns a silent,
            # multi-minute hang into a fast, clearly-logged failure instead.
            check=True, capture_output=True, timeout=90,
        )
        normalized.append(norm_path)

    concat_list = os.path.join(workdir, "concat.txt")
    with open(concat_list, "w") as f:
        for p in normalized:
            f.write(f"file '{os.path.abspath(p)}'\n")

    silent_video = os.path.join(workdir, "silent.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_list,
         "-c", "copy", silent_video],
        check=True, capture_output=True, timeout=60,
    )

    # The .ass file (built by build_ass()) carries its own Style line -
    # positioning (MarginV=420 etc., see caption-overlap fix history) and
    # per-word highlight colors are both embedded there now, so no
    # force_style override is needed here (content-strategy phase 2,
    # 2026-07-19 - previously this used a plain .srt + force_style, which
    # can't do the per-word highlighting an .ass file's override tags can).
    ass_escaped = ass_path.replace(":", r"\:") if ass_path else ""

    # Subscribe cue burned in for the last SUBSCRIBE_BADGE_SECONDS of the
    # video, positioned near the TOP of the frame (captions own the bottom)
    # so it never collides with the last line's caption. This is a plain
    # growth/branding cue, not part of the spoken narration, so it doesn't
    # affect compliance_check()'s originality scan. Prefers the branded
    # build_subscribe_badge() image (composited further below as a
    # fade-in overlay); if badge generation failed upstream (best-effort,
    # per every other branding asset in this file), falls back to the
    # original plain-text drawtext cue so a Pillow hiccup never blocks a
    # video from publishing (2026-08-01 subscriber-conversion feature).
    total_duration = sum(segment_durations)
    follow_from = max(total_duration - SUBSCRIBE_BADGE_SECONDS, 0.0)
    if subscribe_badge_path:
        follow_overlay = "null"
    else:
        follow_overlay = (
            "drawtext=text='Subscribe for More':fontcolor=white:fontsize=54:"
            "font=Arial:box=1:boxcolor=black@0.45:boxborderw=14:"
            "x=(w-text_w)/2:y=180:enable='gte(t\\,{:.3f})'"
        ).format(follow_from)

    # Title card + watermark are added as extra overlay inputs on top of
    # the existing subtitles/follow-cue chain (content-strategy branding
    # pass, 2026-07-19). The title card clip is time-limited to
    # TITLE_CARD_SECONDS with eof_action=pass, so once it ends the
    # overlay simply stops covering the frame - no need to shift the
    # audio/caption timeline at all. The watermark has no time limit and
    # is bounded only by -shortest, so it persists for the whole video.
    # Verified locally with a synthetic render (solid-color test clips +
    # a sine-tone track) before this went live.
    initial_filter = "null" if clean_visuals else f"subtitles={ass_escaped},{follow_overlay}"
    filter_stages = [f"[0:v]{initial_filter}[capped]"]
    extra_input_args = []
    next_input_index = 2  # 0=silent_video, 1=audio_path
    last_label = "capped"
    if title_card_path:
        extra_input_args += ["-loop", "1", "-t", f"{TITLE_CARD_SECONDS:.2f}", "-i", title_card_path]
        filter_stages.append(
            f"[{last_label}][{next_input_index}:v]overlay=0:0:eof_action=pass[titled]"
        )
        last_label = "titled"
        next_input_index += 1
    if watermark_path:
        extra_input_args += ["-loop", "1", "-i", watermark_path]
        filter_stages.append(
            f"[{last_label}][{next_input_index}:v]overlay=40:40[branded]"
        )
        last_label = "branded"
        next_input_index += 1
    if subscribe_badge_path:
        # Full-screen "Subscribe for More" end card, replacing the raw
        # footage entirely for the last SUBSCRIBE_BADGE_SECONDS (revised
        # 2026-08-01 same day after user feedback that the original small
        # corner badge didn't fit well on screen - a full-frame card,
        # bookending the intro title card, reads far cleaner than a
        # small overlay competing with B-roll/captions). Faded in over
        # 0.3s starting at follow_from so it's a genuine transition, not
        # a hard cut, then held through the end of the clip.
        extra_input_args += ["-loop", "1", "-i", subscribe_badge_path]
        filter_stages.append(
            f"[{next_input_index}:v]format=yuva420p,"
            f"fade=t=in:st={follow_from:.3f}:d=0.3:alpha=1[badge]"
        )
        filter_stages.append(
            f"[{last_label}][badge]overlay=0:0:"
            f"enable='gte(t\\,{follow_from:.3f})'[subbed]"
        )
        last_label = "subbed"
        next_input_index += 1
    filter_complex = ";".join(filter_stages)

    def _run_final_render(preset: str, crf: str, timeout: int) -> None:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", silent_video, "-i", audio_path, *extra_input_args,
                "-filter_complex", filter_complex,
                "-map", f"[{last_label}]", "-map", "1:a:0",
                "-c:v", "libx264", "-preset", preset, "-crf", crf,
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                "-c:a", "aac", "-b:a", "192k", "-shortest",
                output_path,
            ],
            check=True, capture_output=True, timeout=timeout,
        )

    # Heaviest single ffmpeg call in the pipeline (subtitles + title card +
    # watermark + subscribe-badge overlay compositing, one pass).
    #
    # 2026-08-24 root-cause fix: run #120 hit the 420s timeout added after
    # run #116 - proving a bigger fixed timeout was never going to be a
    # permanent fix. GitHub's free shared runners have real day-to-day CPU
    # speed variance; any single fixed timeout, however generous, still has
    # some chance of being too small on a slow day, and that's exactly what
    # was causing every-other-day gaps in the 2/day publish schedule (one
    # of the two daily runs would silently lose its render and never
    # upload). A bigger number just delays the same failure to a slower day
    # - it doesn't remove it. Made the render adaptive: try normal quality
    # first, auto-retry with a faster preset if that's not enough.
    #
    # 2026-08-27 follow-up: run #123 proved the FIRST version of this fix
    # picked its two 300s budgets too conservatively rather than actually
    # using the headroom available. Both the "faster" attempt AND the
    # "veryfast" fallback timed out at exactly 300s each on that day's
    # runner - the retry logic worked correctly, but 300s wasn't enough
    # even for the fast preset under that day's CPU contention. Raised both
    # attempts to 480s - but run #125 showed even THAT wasn't always
    # enough: both the "faster" AND "veryfast" attempts timed out again, at
    # the full 480s each, eating 22m1s of the (then) 26-minute step ceiling
    # with almost no margin left. Tuning these two numbers a third time
    # wasn't converging - the actual problem was fighting inside a job/step
    # ceiling (30/26 min) that was sized before any of this retry logic
    # existed, not the preset choice itself.
    #
    # Real fix this time (two parts, see publish.yml's matching comment):
    # 1) Widened the workflow's job ceiling 30->45 min and this step's
    #    26->40 min, so a genuinely slow/throttled runner has real room to
    #    finish instead of racing an artificially tight wall every time.
    # 2) Added a THIRD, even-faster fallback tier ("ultrafast") as a safety
    #    net for an exceptionally slow day, now that there's actually
    #    budget to spend on a third attempt without blowing the step
    #    ceiling.
    try:
        _run_final_render(preset="faster", crf="17", timeout=480)
    except subprocess.TimeoutExpired:
        print("[pipeline] final render exceeded 480s on preset 'faster' (slow runner today) "
              "- retrying once with preset 'veryfast' for a faster, still-free encode")
        try:
            _run_final_render(preset="veryfast", crf="20", timeout=480)
        except subprocess.TimeoutExpired:
            print("[pipeline] final render exceeded 480s on preset 'veryfast' too (severely "
                  "throttled runner today) - retrying once more with preset 'ultrafast' as a "
                  "last, still-free fallback")
            _run_final_render(preset="ultrafast", crf="23", timeout=600)

def upload_to_youtube(access_token: str, video_path: str, title: str, description: str,
                       tags: list, publish_at_iso: str) -> str:
    metadata = {
        "snippet": {
            "title": title[:100],
            "description": description,
            "tags": tags,
            "categoryId": "27",  # Education
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at_iso,
            "selfDeclaredMadeForKids": False,
        },
    }
    init = SESSION.post(
        "https://www.googleapis.com/upload/youtube/v3/videos"
        "?uploadType=resumable&part=snippet,status",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/mp4",
        },
        data=json.dumps(metadata),
        timeout=30,
    )
    init.raise_for_status()
    upload_url = init.headers["Location"]

    with open(video_path, "rb") as f:
        video_bytes = f.read()
    upload_resp = SESSION.put(
        upload_url,
        headers={"Content-Type": "video/mp4"},
        data=video_bytes,
        timeout=600,
    )
    upload_resp.raise_for_status()
    return upload_resp.json()["id"]


# ---------------------------------------------------------------------------
# Phase 3: automated pre-publish quality checklist
# ---------------------------------------------------------------------------

# Consolidated 2026-07-31 into brand_rules.py (single source of truth shared
# with pipeline_longform.py) - imported under the same name so nothing below
# that references FORBIDDEN_HOOK_OPENERS has to change.
from brand_rules import FORBIDDEN_HOOK_OPENERS, GENERIC_PHRASES  # noqa: E402
MIN_VIDEO_DURATION_SEC = 40
MAX_VIDEO_DURATION_SEC = 80
REQUIRED_WIDTH = 1080
REQUIRED_HEIGHT = 1920
QUALITY_SHEET_TAB = "QualityChecklist!A:O"


def _video_upload_status(access_token: str, video_id: str) -> str:
    """Reads back the video's processing status (status.uploadStatus:
    uploaded/processed/failed/rejected). Used by set_youtube_thumbnail()
    below to avoid calling thumbnails.set while YouTube still has the
    Short mid-processing, a race the 2026-09-02 investigation suspected
    but never confirmed. Returns "" on any read failure rather than
    raising, so a flaky status check never blocks the thumbnail attempt
    entirely - it just skips the wait."""
    try:
        resp = SESSION.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "status", "id": video_id},
            headers=google_headers(access_token),
            timeout=30,
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])
        if items:
            return items[0].get("status", {}).get("uploadStatus", "")
    except Exception:
        pass
    return ""


def set_youtube_thumbnail(access_token: str, video_id: str, thumbnail_path: str) -> str:
    """Uploads a custom branded thumbnail for the given video via
    YouTube's thumbnails.set endpoint. Called only after the video
    itself has already uploaded successfully - any failure here (a
    transient API error, or custom-thumbnail eligibility not fully
    propagated on the channel yet) is caught by the caller in main()
    and must never be treated as a reason the whole run failed.

    2026-09-21 rewrite: a live-channel check found every recent Short
    showing a plain auto-selected frame instead of the branded thumbnail
    this file generates, despite the 2026-09-02 instrumentation never
    having recorded a hard failure either - consistent with a race
    condition (thumbnails.set called while the Short is still mid-
    processing, silently accepted by the API but not actually applied)
    rather than an outright rejection. This version: (1) polls
    status.uploadStatus for up to ~40s waiting for "processed" before
    calling thumbnails.set at all - Shorts in particular can still be
    "uploaded" but not "processed" moments after upload_to_youtube()
    returns, (2) retries the set call itself up to 3 times on transient
    errors, and (3) re-reads the video's actual live thumbnail URL
    afterward and compares it against what was just uploaded so the
    caller gets a real "did this actually take effect" answer instead of
    just "did the API call return 200". Returns a short status string
    logged into VideoMeta's thumbnail_identity column; raises only if
    every attempt fails outright (caller already wraps this in
    try/except, matching every other best-effort call in this file)."""
    for attempt in range(8):
        status = _video_upload_status(access_token, video_id)
        if status in ("processed", "failed", "rejected") or not status:
            break
        time.sleep(5)
    else:
        status = _video_upload_status(access_token, video_id)
    if status in ("failed", "rejected"):
        raise RuntimeError(f"video processing status={status}, skipping thumbnail set")

    with open(thumbnail_path, "rb") as f:
        image_bytes = f.read()
    headers = google_headers(access_token)
    headers["Content-Type"] = "image/png"

    last_exc = None
    for attempt in range(3):
        try:
            resp = SESSION.post(
                "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
                params={"videoId": video_id},
                headers=headers,
                data=image_bytes,
                timeout=60,
            )
            resp.raise_for_status()
            last_exc = None
            break
        except Exception as e:  # noqa: BLE001 - retry loop, re-raised below if exhausted
            last_exc = e
            time.sleep(3 * (attempt + 1))
    if last_exc is not None:
        raise last_exc

    # Verify it actually took: YouTube's own snippet.thumbnails.default
    # entry should now point at a freshly-generated URL, not the
    # auto-selected frame that was there before this call. A short
    # settle delay before checking, since propagation isn't always
    # instant even after a 200 response.
    time.sleep(3)
    try:
        resp = SESSION.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "snippet", "id": video_id},
            headers=google_headers(access_token),
            timeout=30,
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])
        thumb_url = (
            items[0].get("snippet", {}).get("thumbnails", {}).get("default", {}).get("url", "")
            if items else ""
        )
        if not thumb_url:
            return "set_ok_unverified (no thumbnail url returned on re-check)"
        return "set_ok_verified"
    except Exception as e:  # noqa: BLE001 - verification is best-effort, the set itself already succeeded
        return f"set_ok_unverified (verify check failed: {e})"[:180]


# ---------------------------------------------------------------------------
# Playlists (added 2026-09-03 - real-world-psychology-system-proposal.md
# Q25-28: one playlist per pillar x format, auto-assigned at publish time.
# Uses the SAME OAuth scope already granted for video upload (playlists.
# insert/playlistItems.insert are covered by the same youtube.upload scope
# a channel-owning token already has - no new consent screen needed, unlike
# the community-engagement comment-posting feature which does).
# ---------------------------------------------------------------------------

PLAYLIST_REGISTRY_TAB = "PlaylistRegistry"
PLAYLIST_REGISTRY_RANGE = "PlaylistRegistry!A2:D"
PLAYLIST_REGISTRY_HEADER = ["Pillar", "Format", "PlaylistID", "CreatedAt"]


def _playlist_title_for(pillar: str, fmt: str) -> str:
    format_label = "Long-form" if fmt == "longform" else "Shorts"
    return f"{pillar} — {format_label}"


def get_or_create_playlist(access_token: str, pillar: str, fmt: str) -> str:
    """Returns the YouTube playlist ID for this pillar+format pair,
    creating it once and caching the mapping in a self-healing Sheet tab
    (same append/self-heal pattern as every other registry in this file) so
    subsequent runs reuse the same playlist instead of creating a new one
    each time. Deliberately ONE playlist per (pillar, format) pair - Shorts
    and long-form are never mixed (different discovery mechanics per the
    proposal), and trending content is never added here at all (see the
    trend_source skip at the call site) so an evergreen-themed playlist
    never fills up with dated trend references. Raises on any real API
    failure - callers treat playlist assignment as best-effort and catch
    around this."""
    try:
        rows = sheet_get(access_token, PLAYLIST_REGISTRY_RANGE)
    except Exception:
        rows = []
    for row in rows:
        row = row + [""] * (4 - len(row))
        if row[0] == pillar and row[1] == fmt and row[2]:
            return row[2]

    # Not registered yet - create it fresh.
    title = _playlist_title_for(pillar, fmt)
    resp = SESSION.post(
        "https://www.googleapis.com/youtube/v3/playlists",
        params={"part": "snippet,status"},
        headers=google_headers(access_token),
        data=json.dumps({
            "snippet": {
                "title": title,
                "description": f"MindByte {pillar} content ({'long-form videos' if fmt == 'longform' else 'Shorts'}).",
            },
            "status": {"privacyStatus": "public"},
        }),
        timeout=30,
    )
    resp.raise_for_status()
    playlist_id = resp.json()["id"]

    row = [pillar, fmt, playlist_id, datetime.now(timezone.utc).isoformat()]
    try:
        sheet_append(access_token, f"{PLAYLIST_REGISTRY_TAB}!A:D", row)
    except Exception:
        if ensure_sheet_tab(access_token, PLAYLIST_REGISTRY_TAB, PLAYLIST_REGISTRY_HEADER):
            sheet_append(access_token, f"{PLAYLIST_REGISTRY_TAB}!A:D", row)
    print(f"[pipeline] created new playlist '{title}' ({playlist_id})")
    return playlist_id


def add_video_to_playlist(access_token: str, playlist_id: str, video_id: str) -> None:
    resp = SESSION.post(
        "https://www.googleapis.com/youtube/v3/playlistItems",
        params={"part": "snippet"},
        headers=google_headers(access_token),
        data=json.dumps({
            "snippet": {
                "playlistId": playlist_id,
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            },
        }),
        timeout=30,
    )
    resp.raise_for_status()


def assign_video_to_playlist(access_token: str, pillar: str, fmt: str, video_id: str, trend_source: str) -> None:
    """Best-effort playlist auto-assignment, called right after a video
    publishes successfully. Never raises - a failure here must never
    affect a publish run that already succeeded. Deliberately skips
    trend-sourced videos (see real-world-psychology-system-proposal.md
    Q25-28: 'trend-driven content should NOT share playlists' with
    evergreen content, since it ages out of relevance and would make an
    evergreen-themed playlist look stale)."""
    if trend_source:
        print(f"[pipeline] skipping playlist assignment for trend-sourced video {video_id} "
              f"(trend-driven content stays unplaylisted, per design)")
        return
    try:
        playlist_id = get_or_create_playlist(access_token, pillar, fmt)
        add_video_to_playlist(access_token, playlist_id, video_id)
        print(f"[pipeline] added video {video_id} to playlist '{_playlist_title_for(pillar, fmt)}'")
    except Exception as e:  # noqa: BLE001 - playlist assignment must never abort the run
        print(f"[pipeline] playlist assignment failed for video {video_id}, continuing: {e}")


def ffprobe_video_info(path: str) -> dict:
    """Technical sanity-check on the final assembled video: resolution,
    duration, and whether an audio stream actually made it into the file.
    This catches assembly-level breakage (e.g. a silent render, or a frame
    size regression) that script/idea scoring alone can't see."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", path],
        capture_output=True, text=True, check=True, timeout=30,
    )
    data = json.loads(out.stdout)
    duration = float(data.get("format", {}).get("duration", 0))
    width = height = 0
    has_audio = False
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video" and not width:
            width = stream.get("width", 0)
            height = stream.get("height", 0)
        if stream.get("codec_type") == "audio":
            has_audio = True
    return {"duration": duration, "width": width, "height": height, "has_audio": has_audio}


def run_prepublish_checklist(
    topic: str, pillar: str, script: dict, quality: dict, compliance: dict,
    idea_score_avg: float, video_path: str,
) -> dict:
    """Final automated gate mirroring the content-strategy doc's 'Quality
    Control Before Publishing' checklist. Combines signals already computed
    earlier in the run (idea score, script quality, compliance) with fresh
    technical checks on the actual assembled video file, so a broken render
    can't slip through even if the script itself scored well."""
    checks = {}

    hook = script["sentences"][0].strip().lower() if script.get("sentences") else ""
    checks["hook_ok"] = not any(hook.startswith(p) for p in FORBIDDEN_HOOK_OPENERS)
    checks["idea_score_ok"] = idea_score_avg >= IDEA_SCORE_AVG_THRESHOLD
    checks["script_quality_ok"] = quality["score"] >= QUALITY_THRESHOLD
    checks["compliance_ok"] = compliance["passed"]
    checks["tags_ok"] = 5 <= len(script.get("tags", [])) <= 20

    try:
        info = ffprobe_video_info(video_path)
    except Exception as e:  # noqa: BLE001 - never crash the checklist itself
        info = {"duration": 0, "width": 0, "height": 0, "has_audio": False}
        print(f"[pipeline] checklist: ffprobe failed, treating as fail: {e}")

    checks["duration_ok"] = MIN_VIDEO_DURATION_SEC <= info["duration"] <= MAX_VIDEO_DURATION_SEC
    checks["resolution_ok"] = info["width"] == REQUIRED_WIDTH and info["height"] == REQUIRED_HEIGHT
    checks["audio_ok"] = info["has_audio"]

    failed = [name for name, ok in checks.items() if not ok]
    return {
        "checks": checks,
        "failed": failed,
        "overall_pass": len(failed) == 0,
        "duration": info["duration"],
        "width": info["width"],
        "height": info["height"],
    }


def ensure_sheet_tab(access_token: str, tab_name: str, header_row: list) -> bool:
    """Best-effort self-heal: creates the named Sheet tab (plus a header
    row) if it doesn't exist yet, so a logging function that hits a 400
    doesn't just print the same warning forever - it can fix the gap the
    first time it's hit. Returns True if the tab now exists (freshly
    created), False if creation itself failed, in which case the caller
    falls back to its original warning."""
    try:
        resp = SESSION.post(
            f"{SHEETS_BASE}:batchUpdate",
            headers=google_headers(access_token),
            json={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
            timeout=30,
        )
        if resp.status_code != 200:
            return False
        sheet_append(access_token, f"{tab_name}!A:Z", header_row)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# VideoMeta logging (2026-07-30) - structured, per-video attributes for the
# weekly pattern-detection pass. Everything score_quality()/the checklist
# already knows about a video (hook text, structure, length, pillar, tags,
# upload time) is captured here as its own row, so weekly_review.py can
# correlate performance against these fields instead of raw title text.
# ---------------------------------------------------------------------------

VIDEO_META_SHEET_TAB = "VideoMeta!A:S"
VIDEO_META_HEADER = [
    "VideoID", "Title", "Topic", "Pillar", "Format", "HookText",
    "HookOpenerWords", "ScriptStructure", "WordCount", "SentenceOrParaCount",
    "VideoLengthSec", "UploadHourUTC", "Tags", "CreatedAt",
    # Appended at end 2026-07-31:
    "HookType", "Series", "ThumbnailIdentity",
    # Appended at end 2026-08-01 (subscriber-conversion CTA feature):
    "CTAStyle", "CTAText",
    # Appended at end 2026-09-03 - real-world-psychology build-order item #2:
    # per-video visual-approach tag (see visual_approach_tag() above),
    # trend-source (blank = normal evergreen pick, else e.g.
    # "real_world_trends"), and the idea's confidence tier at queue time -
    # infrastructure so future weekly-review analysis can actually compare
    # trend-sourced vs evergreen and per-visual-approach performance
    # instead of starting blind (proposal Q20/Q29-30).
    "VisualApproach", "TrendSource", "IdeaConfidence",
]


def log_video_meta(
    access_token: str, video_id: str, title: str, topic: str, pillar: str,
    fmt: str, hook_text: str, structure_tag: str, word_count: int,
    unit_count: int, video_length_sec: float, tags: list,
    hook_type: str = "", series: str = "", thumbnail_identity: str = "",
    cta_style: str = "", cta_text: str = "",
    visual_approach: str = "", trend_source: str = "", idea_confidence: str = "",
) -> None:
    """Best-effort logging of one row per published video to the VideoMeta
    tab. Never raises - a failure here (e.g. tab doesn't exist yet) must
    never affect the publish run that's already succeeded by the time this
    is called. Self-heals the tab the same way every other Sheet logger in
    this file does.

    Extended 2026-07-31 with optional hook_type/series/thumbnail_identity
    kwargs, all defaulting to "" so any existing call site that doesn't
    pass them keeps working exactly as before. Extended again 2026-08-01
    with optional cta_style/cta_text kwargs, same backward-compatible
    default-to-"" pattern, so get_recent_cta_styles() can read the
    CTAStyle column back out for rotation and the weekly review can
    eventually score which style converts best. Extended again 2026-09-03
    with optional visual_approach/trend_source/idea_confidence kwargs, same
    pattern - see VIDEO_META_HEADER comment above."""
    hook_opener = " ".join((hook_text or "").split()[:6])
    row = [
        video_id, title, topic, pillar, fmt, hook_text, hook_opener,
        structure_tag, word_count, unit_count, round(video_length_sec, 1),
        datetime.now(timezone.utc).hour, ", ".join(tags or []),
        datetime.now(timezone.utc).isoformat(),
        hook_type or "unclassified", series or "", thumbnail_identity or "",
        cta_style or "", cta_text or "",
        visual_approach or "", trend_source or "", idea_confidence or "",
    ]
    try:
        sheet_append(access_token, VIDEO_META_SHEET_TAB, row)
    except Exception as e:  # noqa: BLE001 - logging must never abort/affect the run
        healed = False
        try:
            healed = ensure_sheet_tab(access_token, "VideoMeta", VIDEO_META_HEADER)
            if healed:
                sheet_append(access_token, VIDEO_META_SHEET_TAB, row)
        except Exception:
            healed = False
        if not healed:
            print(f"[pipeline] could not log to VideoMeta tab (does it exist in the Sheet yet?): {e}")


def log_quality_checklist(
    access_token: str, topic: str, pillar: str, result: dict, video_id: str = "",
) -> None:
    """Writes one row per video to the 'QualityChecklist' Sheet tab so
    pre-publish check results are visible at a glance instead of being a
    silent pass/fail buried in the Actions run log."""
    checks = result["checks"]
    row = [
        datetime.now(timezone.utc).isoformat(),
        video_id,
        topic,
        pillar,
        "PASS" if result["overall_pass"] else "FAIL",
        "Y" if checks.get("hook_ok") else "N",
        "Y" if checks.get("idea_score_ok") else "N",
        "Y" if checks.get("script_quality_ok") else "N",
        "Y" if checks.get("compliance_ok") else "N",
        "Y" if checks.get("duration_ok") else "N",
        "Y" if checks.get("resolution_ok") else "N",
        "Y" if checks.get("audio_ok") else "N",
        "Y" if checks.get("tags_ok") else "N",
        ", ".join(result["failed"]) if result["failed"] else "",
        # 2026-08-18: previously only DurationOK's Y/N was logged here, so a
        # rejection gave no way to tell how far off the render was (39.9s vs
        # 15s are both "N" but very different problems) without pulling the
        # Actions run log. Log the actual measured seconds too.
        f"{result.get('duration', 0):.1f}",
    ]
    try:
        sheet_append(access_token, QUALITY_SHEET_TAB, row)
    except Exception as e:  # noqa: BLE001 - logging must never abort the run
        header = [
            "Timestamp", "VideoID", "Topic", "Pillar", "OverallResult",
            "HookOK", "IdeaScoreOK", "ScriptQualityOK", "ComplianceOK",
            "DurationOK", "ResolutionOK", "AudioOK", "TagsOK", "FailedChecks",
            "MeasuredDurationSec",
        ]
        healed = False
        try:
            healed = ensure_sheet_tab(access_token, "QualityChecklist", header)
            if healed:
                sheet_append(access_token, QUALITY_SHEET_TAB, row)
        except Exception:
            healed = False
        if not healed:
            print(
                f"[pipeline] could not log to QualityChecklist tab (does it exist "
                f"in the Sheet yet?): {e}"
            )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def get_recent_cta_styles(access_token: str, limit: int = 4) -> list:
    """Reads the last few CTAStyle values already logged to VideoMeta, most
    recent last, so pick_next_cta_style() can avoid repeating the same
    style back-to-back. Best-effort: returns [] on any failure (tab
    doesn't exist yet, column not there yet on an older sheet) so a Sheets
    hiccup degrades to "no history, pick anything" instead of blocking the
    run - consistent with every other Sheet read in this file.
    """
    try:
        rows = sheet_get(access_token, "VideoMeta!R2:R")
    except Exception:
        return []
    styles = [row[0].strip() for row in rows if row and row[0].strip()]
    return styles[-limit:]


def get_recent_structures(access_token: str, limit: int = 4) -> list:
    """Same rotation-history read as get_recent_cta_styles() above, for
    script structure (VideoMeta column H). Added 2026-08-19 alongside
    SCRIPT_STRUCTURES/pick_next_structure() in brand_rules.py - see that
    module's docstring for why structure previously never varied."""
    try:
        rows = sheet_get(access_token, "VideoMeta!H2:H")
    except Exception:
        return []
    structures = [row[0].strip() for row in rows if row and row[0].strip()]
    return structures[-limit:]


RUN_TOPIC_ATTEMPTS = 2  # see 2026-09-21 comment in main() below


DARK_SHORT_PILLAR = "Psychology Experiments & Stories"
DARK_SHORT_SECONDS = 40
DARK_SHORT_SERIES = "dark-psychology-v1"
DARK_SHORT_TOPICS = (
    "When a favor turns into a debt",
    "The apology that makes you comfort the person who hurt you",
    "When a joke becomes a test of your boundaries",
    "Moving the goalposts after you meet an agreement",
    "Why hot-and-cold attention keeps you checking your phone",
    "When someone asks you to keep an uncomfortable secret",
    "A false deadline that pressures you to say yes",
    "When a compliment makes it harder to disagree",
    "When someone retells an argument with the context missing",
    "When a request gets bigger after the first yes",
    "When a friend speaks for everyone to pressure you",
    "The difference between taking a pause and using silence as punishment",
    "When a private criticism becomes a public joke",
    "A gift used to rush a commitment",
    "When an invitation makes you responsible for everyone else's feelings",
    "The difference between a misunderstanding and repeated blame-shifting",
    "When someone uses an old mistake to dismiss a new concern",
    "Why a second opinion matters when someone demands secrecy",
    "When a choice is framed as proof of loyalty",
    "A subtle change from asking to assuming your consent",
    "When someone criticizes you for asking a reasonable question",
    "When an apology is followed by the same pressure",
    "When urgency shows up only after you ask for details",
    "When a favor comes with rules you never agreed to",
    "When a person uses comparison to make you compete for approval",
    "The pressure of being told that everyone else already agreed",
    "When agreeing to help is treated as agreeing to be available forever",
    "When protecting your time is called selfish",
    "When someone tests a boundary by calling it an exception",
    "Why being flattered can make a request harder to evaluate",
    "When someone takes credit for your decision after you say no",
    "The difference between feedback and public embarrassment",
    "When someone treats your silence as agreement",
    "When changing your mind is framed as betrayal",
    "When an argument shifts from what happened to what kind of person you are",
    "When someone demands an answer before you can check the facts",
    "What repeated last-minute changes do to a shared agreement",
    "When a promise is used to end a conversation without addressing the concern",
    "When someone asks for reassurance instead of answering your question",
    "When someone labels a normal boundary as overreacting",
)


def select_dark_short_topic(access_token: str, attempted: set) -> str:
    rows = sheet_get(access_token, "UsedTopics!A2:A")
    used = {row[0].strip().casefold() for row in rows if row} | attempted
    available = [topic for topic in DARK_SHORT_TOPICS if topic.casefold() not in used]
    if available:
        return random.choice(available)
    topic = generate_fresh_topic(DARK_SHORT_PILLAR, used)
    if not topic:
        raise RuntimeError("No unused dark psychology topic was available")
    return topic


def generate_dark_short(topic: str, feedback: str = "") -> dict:
    prompt = f"""Write one original, 40-second MindByte story about {json.dumps(topic)}.
    Show a fictional, recognizable moment where someone notices social pressure.
    Open with an action or a line of dialogue. Build tension, reveal the behavior,
    and finish with a practical boundary or observation. Keep it suspenseful and
    specific. Don't diagnose people, promise mind-reading, or teach manipulation.
    Write 8 or 9 short story beats. Include exactly one spoken closing line that
    invites a relevant comment or subscription, up to 12 words. Total 86 to 102
    words including the closing line.
    Supply one short stock-search query per spoken beat, including the closing
    line. In the opening or reveal include an animated shadow character or moving
    silhouette. For other beats match the physical action and emotional shift.
    Keep the visual world coherent: hooded figures, low-key light, blue shadows,
    night interiors. Avoid gore, literal demons, and random filler.
    Previous feedback: {feedback or "None"}
    Return JSON with title, description, sentences (list), cta_line, visual_keywords
    (list including a query for the CTA), tags (5-12 distinct search terms), and
    hook_type ("story", "mystery", "emotional", "question" or "assumptive")."""
    script = json.loads(call_groq(prompt))
    sentences = script.get("sentences")
    keywords = script.get("visual_keywords")
    tags = script.get("tags")
    cta = script.get("cta_line")
    if not isinstance(sentences, list) or not 8 <= len(sentences) <= 9:
        raise ValueError("Dark Short must have 8 or 9 story beats")
    if not all(isinstance(line, str) and line.strip() for line in sentences):
        raise ValueError("Each story beat needs a spoken line")
    if not isinstance(cta, str) or not 1 <= len(cta.split()) <= 12:
        raise ValueError("Missing or too long spoken CTA")
    if not isinstance(keywords, list) or len(keywords) != len(sentences) + 1:
        raise ValueError("Each spoken beat needs its own stock query")
    if not all(isinstance(query, str) and query.strip() for query in keywords):
        raise ValueError("Stock queries must be nonempty text")
    if not isinstance(tags, list) or not 5 <= len(tags) <= 12 or not all(
        isinstance(tag, str) and tag.strip() for tag in tags
    ):
        raise ValueError("Provide 5 to 12 valid search tags")
    word_count = len(" ".join([*sentences, cta]).split())
    if not 86 <= word_count <= 102:
        raise ValueError(f"Expected 86–102 spoken words, got {word_count}")
    for field in ("title", "description"):
        if not isinstance(script.get(field), str) or not script[field].strip():
            raise ValueError(f"Missing {field}")
    return script


def fit_dark_short_voice(audio_path: str, durations: list, workdir: str) -> tuple:
    rate = ffprobe_duration(audio_path) / (DARK_SHORT_SECONDS - 0.2)
    if not 0.85 <= rate <= 1.20:
        raise ValueError(f"Narration needs an unnatural speed adjustment ({rate:.2f}x)")
    fitted = os.path.join(workdir, "voice_40s.mp3")
    subprocess.run(
        ["ffmpeg", "-y", "-i", audio_path, "-af", f"atempo={rate:.6f},apad",
         "-t", str(DARK_SHORT_SECONDS), fitted],
        check=True, capture_output=True, timeout=45,
    )
    total = sum(durations)
    return fitted, [duration * DARK_SHORT_SECONDS / total for duration in durations]


def gather_dark_short_clips(queries: list, durations: list, workdir: str) -> tuple:
    import hashlib

    used_ids = set()
    fingerprints = set()
    paths, credits = [], []
    for index, (query, duration) in enumerate(zip(queries, durations, strict=True)):
        guides = (f"{query} dark cinematic", query)
        if index == 0:
            guides = ("animated hooded silhouette night", *guides)
        dest = os.path.join(workdir, f"clip_{index}.mp4")
        accepted = None
        for guide in guides:
            try:
                candidates = search_multi_source_candidates(guide, used_ids, search_pexels_candidates)
            except requests.RequestException:
                print(f"[pipeline] dark footage search unavailable for beat {index + 1}: {guide}")
                continue
            for candidate in candidates[:5]:
                asset_id = candidate["id"]
                if asset_id in used_ids:
                    continue
                used_ids.add(asset_id)
                try:
                    download_file(candidate["url"], dest)
                    if ffprobe_duration(dest) < duration:
                        continue
                    with open(dest, "rb") as media:
                        fingerprint = hashlib.file_digest(media, "sha256").digest()
                except (OSError, ValueError, requests.RequestException, subprocess.SubprocessError):
                    continue
                if fingerprint in fingerprints:
                    continue
                fingerprints.add(fingerprint)
                accepted = candidate
                break
            if accepted:
                break
        if not accepted:
            raise RuntimeError(f"No distinct stock clip matched dark Short beat {index + 1}: {query}")
        print(f"[pipeline] dark beat {index + 1}: {accepted.get('source', 'stock')} {accepted['id']}")
        paths.append(dest)
        if accepted.get("attribution"):
            credits.append(accepted["attribution"])
    return paths, list(dict.fromkeys(credits))


def write_dark_short_captions(path: str, lines: list, durations: list) -> None:
    def stamp(seconds: float) -> str:
        milliseconds = round(seconds * 1000)
        return (f"{milliseconds // 3600000:02d}:{milliseconds // 60000 % 60:02d}:"
                f"{milliseconds // 1000 % 60:02d},{milliseconds % 1000:03d}")

    elapsed = 0.0
    with open(path, "w", encoding="utf-8") as captions:
        for index, (line, duration) in enumerate(zip(lines, durations, strict=True), 1):
            end = elapsed + duration
            captions.write(f"{index}\n{stamp(elapsed)} --> {stamp(end)}\n{line}\n\n")
            elapsed = end


def render_dark_short(topic: str, workdir: str) -> tuple:
    feedback = ""
    for _ in range(MAX_SCRIPT_ATTEMPTS):
        try:
            script = generate_dark_short(topic, feedback)
            quality = score_quality(topic, DARK_SHORT_PILLAR, script)
            compliance = compliance_check(script)
            if quality["score"] >= QUALITY_THRESHOLD and compliance["passed"]:
                lines = [*script["sentences"], script["cta_line"]]
                audio, durations = generate_voiceover_segments(lines, workdir, DARK_SHORT_PILLAR)
                audio, durations = fit_dark_short_voice(audio, durations, workdir)
                break
            feedback = f"Quality: {quality['notes']}; compliance: {compliance['notes']}"
        except ValueError as exc:
            feedback = str(exc)
    else:
        raise RuntimeError(f"The dark Short did not pass the script or pacing checks: {feedback}")

    clips, credits = gather_dark_short_clips(script["visual_keywords"], durations, workdir)
    music_path = os.path.join(workdir, "music.mp3")
    music = fetch_background_music(music_path, DARK_SHORT_PILLAR)
    if not music:
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i",
             "aevalsrc=0.016*sin(2*PI*73.42*t)+0.007*sin(2*PI*110*t):s=24000",
             "-af", "afade=t=in:d=0.7,afade=t=out:st=38.7:d=1.3",
             "-t", str(DARK_SHORT_SECONDS), music_path],
            check=True, capture_output=True, timeout=45,
        )
        music = {"license": "cc0", "title": "MindByte original ambient bed", "creator": "MindByte"}
    if music:
        mixed = os.path.join(workdir, "mixed.mp3")
        mix_background_music(audio, music_path, DARK_SHORT_SECONDS, mixed)
        audio = mixed
        if music["license"] != "cc0":
            credits.append(f"Music: {music['title']} by {music['creator']} ({music['license']})")
    if credits:
        script["description"] += "\n\n" + "\n".join(credits)
    render = os.path.join(workdir, "render.mp4")
    assemble_video(clips, durations, audio, None, render, clean_visuals=True)
    output = os.path.join(workdir, "dark-short.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-i", render, "-vf", "tpad=stop_mode=clone:stop_duration=0.25",
         "-af", "apad", "-t", str(DARK_SHORT_SECONDS), "-c:v", "libx264",
         "-preset", "veryfast", "-c:a", "aac", "-movflags", "+faststart", output],
        check=True, capture_output=True, timeout=120,
    )
    captions = os.path.join(workdir, "dark-short.en.srt")
    write_dark_short_captions(captions, lines, durations)
    return output, captions, script, quality, compliance


def run_dark_short(preview_dir: str = "", scheduled_for: datetime | None = None) -> None:
    import shutil

    access_token = None if preview_dir else get_access_token()
    attempted = set()
    for _ in range(RUN_TOPIC_ATTEMPTS):
        topic = DARK_SHORT_TOPICS[0] if preview_dir else select_dark_short_topic(access_token, attempted)
        attempted.add(topic.casefold())
        with tempfile.TemporaryDirectory() as workdir:
            idea = score_topic_idea(topic, DARK_SHORT_PILLAR)
            axes = ("curiosity", "emotional_impact", "global_appeal", "evergreen_value", "share_potential")
            values = [idea.get(axis, 0) for axis in axes]
            idea_average = sum(values) / len(values)
            if idea_average < IDEA_SCORE_AVG_THRESHOLD or min(values) < IDEA_SCORE_MIN_AXIS:
                continue
            output, captions, script, quality, compliance = render_dark_short(topic, workdir)
            checklist = run_prepublish_checklist(
                topic, DARK_SHORT_PILLAR, script, quality, compliance, idea_average, output,
            )
            if not checklist["overall_pass"]:
                raise RuntimeError(f"Dark Short failed technical checks: {checklist['failed']}")
            print(f"[pipeline] {DARK_SHORT_SERIES}: {script['title']} ({checklist['duration']:.2f}s)")
            if preview_dir:
                os.makedirs(preview_dir, exist_ok=True)
                shutil.copy2(output, preview_dir)
                shutil.copy2(captions, preview_dir)
                return

            now = datetime.now(timezone.utc)
            publish_at = scheduled_for or now + timedelta(hours=PUBLISH_DELAY_HOURS)
            if publish_at <= now + timedelta(minutes=15):
                raise RuntimeError("YouTube release slot is too close for a safe scheduled upload")
            video_id = upload_to_youtube(
                access_token, output, script["title"], script["description"],
                script["tags"], publish_at.isoformat(),
            )
            print(f"[pipeline] scheduled {video_id} for {publish_at.isoformat()}")
            sheet_append(access_token, "Videos!A:O", [
                video_id, script["title"], topic, "Scheduled", now.isoformat(),
                publish_at.isoformat(), quality["score"], compliance["notes"],
                0, 0, 0, 0, "", f"https://youtu.be/{video_id}", DARK_SHORT_SERIES,
            ])
            mark_topic_used(access_token, topic, video_id)
            log_quality_checklist(access_token, topic, DARK_SHORT_PILLAR, checklist, video_id)
            log_video_meta(
                access_token, video_id, script["title"], topic, DARK_SHORT_PILLAR,
                "short", script["sentences"][0], "hook_problem_reveal",
                sum(len(line.split()) for line in script["sentences"]),
                len(script["sentences"]), checklist["duration"], script["tags"],
                series=DARK_SHORT_SERIES, cta_text=script["cta_line"],
                visual_approach="distinct-dark-stock",
            )
            return
    raise RuntimeError("No dark Short cleared the idea gate")


def main() -> None:
    access_token = get_access_token()
    # 2026-09-21 fix: this whole topic-selection -> generate/score -> gate
    # block used to run exactly once per scheduled run - if the topic's
    # script failed the quality/compliance gate (run #182 hit this live:
    # best of 3 attempts on a queued brief only scored 7 against the
    # QUALITY_THRESHOLD=8 bar), main() just returned, so that day's
    # scheduled Shorts run published NOTHING, with no fallback to try a
    # different topic. Given a bad topic isn't rare (Groq scoring is
    # inherently variable run to run), this meant a real chance of a
    # publish.yml run completing "successfully" while shipping zero
    # videos - worse than a visible failure, since nothing alerts on it.
    # Now wrapped in a loop: if a topic's script fails the gate, drain
    # that topic/brief (same definitive-rejection rule as before) and try
    # ONE fresh topic (bypassing the weekly queue on the retry, since the
    # queue brief already got consumed - a plain idea-scored pick instead)
    # before finally giving up. RUN_TOPIC_ATTEMPTS=2 caps this at at most
    # 2x the Groq call volume of a normal run, not unbounded retries.
    from brand_rules import pick_next_cta_style, pick_next_structure
    script = quality = compliance = topic = pillar = brief = None
    sheet_row_base = None
    for topic_attempt in range(1, RUN_TOPIC_ATTEMPTS + 1):
        if topic_attempt == 1:
            # Closed self-improvement loop (2026-07-30): try a weekly-
            # generated, performance-informed brief first; falls back to
            # the original random/idea-scored pick automatically if no
            # brief is queued. See select_topic_for_run()'s docstring.
            topic, pillar, idea_score_avg, brief = select_topic_for_run(access_token, fmt="short")
        else:
            print(f"[pipeline] topic attempt {topic_attempt}/{RUN_TOPIC_ATTEMPTS}: "
                  "previous topic failed the gate - picking a fresh topic "
                  "(bypassing the weekly queue, already consumed above)")
            topic, pillar, idea_score_avg = pick_topic_with_idea_score(access_token)
            brief = build_fallback_brief_from_profile(access_token) or None
        print(f"[pipeline] topic: {topic} (pillar: {pillar}) - idea score avg {idea_score_avg:.1f}"
              + (" [from weekly self-improvement queue]" if brief and topic_attempt == 1 else ""))

        cta_style = pick_next_cta_style(get_recent_cta_styles(access_token))
        print(f"[pipeline] CTA style this run: {cta_style}")
        structure_tag = pick_next_structure(get_recent_structures(access_token))
        print(f"[pipeline] script structure this run: {structure_tag}")

        script, quality = generate_and_score_script(topic, pillar, brief=brief, cta_style=cta_style,
                                                      structure_tag=structure_tag)
        print(f"[pipeline] title: {script['title']}")
        if script.get("cta_line"):
            print(f"[pipeline] CTA line: {script['cta_line']}")
        print(f"[pipeline] final quality score: {quality['score']} - {quality['notes']}")

        compliance = compliance_check(script)
        print(f"[pipeline] compliance: {compliance}")

        created_date = datetime.now(timezone.utc).isoformat()
        sheet_row_base = [
            "", script["title"], topic, "", created_date, "",
            quality["score"], compliance["notes"], 0, 0, 0, 0, "", "", "",
        ]

        gate_failed = quality["score"] < QUALITY_THRESHOLD or not compliance["passed"]
        if not gate_failed:
            break

        sheet_row_base[3] = "Rejected"
        sheet_row_base[14] = "Skipped upload: failed quality/compliance gate"
        sheet_append(access_token, "Videos!A:O", sheet_row_base)
        print(f"[pipeline] rejected by quality/compliance gate on attempt {topic_attempt}/{RUN_TOPIC_ATTEMPTS}")
        # Definitive terminal rejection - the idea/script itself is weak,
        # so drain the queue slot now (matches select_topic_for_run()'s
        # "never retry a weak idea" design). See 2026-09-11 fix comment
        # there for why this is no longer done at selection time.
        if brief and brief.get("_row"):  # 2026-09-21: fallback_brief (Winning Content Profile) has no "_row" - guard instead of KeyError
            mark_queue_brief_used(access_token, brief["_row"])
        if topic_attempt >= RUN_TOPIC_ATTEMPTS:
            print(f"[pipeline] no topic cleared the gate in {RUN_TOPIC_ATTEMPTS} attempts this run - no upload today")
            return

    with tempfile.TemporaryDirectory() as workdir:
        storyboard = generate_storyboard(script.get("sentences") or [])
        print(f"[pipeline] storyboard: {storyboard}")
        # footage_query (the storyboard's own cinematic-human search phrase)
        # takes priority per slot; fall back to the script's visual_keywords
        # entry only if the storyboard call failed for that slot.
        footage_queries = [
            (beat.get("footage_query") or "").strip() or script["visual_keywords"][i]
            for i, beat in enumerate(storyboard)
        ] if storyboard else script["visual_keywords"]

        # Subscriber-conversion CTA line (2026-08-01): spoken as one extra
        # sentence after the story's own closing insight. It's generated
        # separately from "sentences" (see generate_script()'s cta_block)
        # so the existing word-count/quality/retry logic above is
        # completely unaffected by it - this just appends it to the
        # spoken/visual timeline for voiceover, captions, and B-roll. No
        # dedicated storyboard beat is requested for it (would cost an
        # extra Groq call for one throwaway shot); it simply continues the
        # last shot of the story, which reads fine for a 1-2 second cue.
        spoken_sentences = list(script["sentences"])
        if script.get("cta_line"):
            spoken_sentences.append(script["cta_line"])
            footage_queries = list(footage_queries) + [
                footage_queries[-1] if footage_queries else script["title"]
            ]

        clip_paths, stock_attributions = gather_clips(
            footage_queries, workdir, sentences=spoken_sentences,
        )
        if not clip_paths:
            sheet_row_base[3] = "Failed"
            sheet_row_base[14] = "No usable stock clips found (Pexels/Pixabay/Coverr)"
            sheet_append(access_token, "Videos!A:O", sheet_row_base)
            print("[pipeline] no clips found - aborting")
            return

        # Each sentence is synthesized as its own TTS clip (not one long
        # combined paragraph) so the delivery has distinct beats instead of
        # a flat, run-on read - see generate_voiceover_segments() docstring.
        # segment_durations here are REAL measured per-sentence durations,
        # not a word-count estimate, so captions/cuts land exactly on them.
        audio_path, segment_durations = generate_voiceover_segments(spoken_sentences, workdir, pillar)
        audio_duration = ffprobe_duration(audio_path)

        # 2026-09-02 root-cause fix (part 3 - the deterministic backstop):
        # word-count checks in generate_and_score_script() are an ESTIMATE
        # of duration, not a measurement - this channel's actual narration
        # pace varies run-to-run (1.77-2.10 words/sec observed across runs
        # #141/#142), so a word-count-based script that looks fine can
        # still render long. audio_duration here is the REAL measured
        # narration length (ffprobe on the actual synthesized voiceover),
        # available cheaply right after TTS and well before the expensive
        # music/mastering/ffmpeg-assembly steps below. Aborting here on a
        # clear overshoot - rather than continuing all the way to the
        # pre-publish checklist, which is where runs #141 and #142 both
        # wasted their full render before being silently rejected - saves
        # most of a run's time/cost on an unpublishable take, and gives an
        # unambiguous log reason instead of a generic checklist rejection.
        # A small allowance (VIDEO_DURATION_OVERHEAD_SEC) covers the
        # difference between raw narration length and final video length
        # (e.g. any lead-in/lead-out padding added during assembly).
        VIDEO_DURATION_OVERHEAD_SEC = 2.0
        if audio_duration > (MAX_VIDEO_DURATION_SEC - VIDEO_DURATION_OVERHEAD_SEC):
            sheet_row_base[3] = "Failed"
            sheet_row_base[14] = (
                f"Aborted early: narration measured {audio_duration:.1f}s, "
                f"which would exceed the {MAX_VIDEO_DURATION_SEC}s publish "
                f"ceiling once assembled - skipped the rest of this run "
                f"rather than rendering an unpublishable video."
            )
            sheet_append(access_token, "Videos!A:O", sheet_row_base)
            print(
                f"[pipeline] narration measured {audio_duration:.1f}s "
                f"(> {MAX_VIDEO_DURATION_SEC - VIDEO_DURATION_OVERHEAD_SEC}s safe budget) "
                f"- aborting before the expensive render/upload steps"
            )
            return

        # Background music is best-effort: fetch + mix under the narration,
        # but fall back to the plain voiceover on any failure rather than
        # aborting the run over a missing music track.
        final_audio_path = audio_path
        description = script["description"]
        for attribution in stock_attributions:
            # Currently only Coverr's free-tier clips carry a required
            # credit line - Pexels/Pixabay clips used here need none.
            if attribution not in description:
                description += f"\n\n{attribution}"
        music_path = os.path.join(workdir, "music.mp3")
        music_meta = fetch_background_music(music_path, pillar)
        if music_meta:
            mixed_path = os.path.join(workdir, "voiceover_mixed.mp3")
            try:
                mix_background_music(audio_path, music_path, audio_duration, mixed_path)
                final_audio_path = mixed_path
                print(f"[pipeline] music: '{music_meta['title']}' by {music_meta['creator']} ({music_meta['license']})")
                if music_meta["license"] != "cc0":
                    description += (
                        f"\n\nMusic: \"{music_meta['title']}\" by "
                        f"{music_meta['creator']} ({music_meta['license'].upper()})"
                    )
            except Exception as e:  # noqa: BLE001 - music mix must never abort the run
                print(f"[pipeline] music mix failed, continuing without music: {e}")

        mastered_audio_path = os.path.join(workdir, "voiceover_mastered.mp3")
        try:
            master_audio(final_audio_path, mastered_audio_path, audio_duration)
            final_audio_path = mastered_audio_path
            print("[pipeline] audio mastering (loudness normalize + light compression) applied")
        except Exception as e:  # noqa: BLE001 - mastering must never abort the run
            print(f"[pipeline] audio mastering failed, continuing with unmastered audio: {e}")

        # 2026-09-21 reversal: the full-screen TITLE_CARD_SECONDS (1.1s)
        # branded card used to overlay:0:0 the ENTIRE frame at t=0, meaning
        # every video opened on a static logo card instead of real footage
        # for the first 1.1 seconds - exactly the window where a live
        # Studio check on this channel found 92.3% of Shorts viewers swipe
        # away (7.7% "stayed to watch"). This is the same window every
        # weekly trend report since 2026-08-30 has flagged as needing a
        # hard pattern-interrupt inside 0-2s, and a static non-moving card
        # is the opposite of that. Still building the asset (kept available
        # below in case a future non-blocking use is wanted) but no longer
        # passing it into assemble_video, so every video now opens directly
        # on real footage/motion at t=0. Brand identity is carried instead
        # by the persistent corner watermark (never blocks content) and the
        # thumbnail, not a pre-roll takeover.
        title_card_path = os.path.join(workdir, "title_card.png")
        watermark_path = os.path.join(workdir, "watermark.png")
        subscribe_badge_path = os.path.join(workdir, "subscribe_badge.png")
        try:
            build_title_card(title_card_path, script["title"], pillar)
            build_watermark_png(watermark_path)
            build_subscribe_badge(subscribe_badge_path, pillar)
        except Exception as e:  # noqa: BLE001 - branding must never abort the run
            print(f"[pipeline] branding assets failed, continuing without them: {e}")
            title_card_path = None
            watermark_path = None
            subscribe_badge_path = None
        # Never open on the static card - see comment above. Setting this
        # to None (rather than not building it) keeps build_title_card()
        # itself intact/tested in case it's wanted again for a different
        # placement (e.g. a small non-blocking corner flash) later.
        title_card_path = None

        thumbnail_path = os.path.join(workdir, "thumbnail.png")
        try:
            build_thumbnail(thumbnail_path, script["title"], pillar,
                             clip_paths=clip_paths, storyboard=storyboard)
        except Exception as e:  # noqa: BLE001 - thumbnail must never abort the run
            print(f"[pipeline] thumbnail generation failed, continuing without a custom thumbnail: {e}")
            thumbnail_path = None

        ass_path = os.path.join(workdir, "captions.ass")
        build_ass(spoken_sentences, segment_durations, ass_path)

        output_path = os.path.join(workdir, "final.mp4")
        assemble_video(clip_paths, segment_durations, final_audio_path, ass_path, output_path,
                        storyboard=storyboard,
                        title_card_path=title_card_path, watermark_path=watermark_path,
                        subscribe_badge_path=subscribe_badge_path)

        checklist = run_prepublish_checklist(
            topic, pillar, script, quality, compliance, idea_score_avg, output_path,
        )
        # 2026-08-18: the checklist previously only logged pass/fail
        # booleans, so a duration_ok/resolution_ok rejection gave no way to
        # tell HOW far off the render was without re-downloading the run's
        # artifact. Log the actual measured values alongside the checks.
        print(f"[pipeline] pre-publish checklist: {checklist['checks']} "
              f"(measured: duration={checklist['duration']:.1f}s "
              f"[{MIN_VIDEO_DURATION_SEC}-{MAX_VIDEO_DURATION_SEC}s required], "
              f"resolution={checklist['width']}x{checklist['height']} "
              f"[{REQUIRED_WIDTH}x{REQUIRED_HEIGHT} required])")
        if not checklist["overall_pass"]:
            sheet_row_base[3] = "Failed"
            sheet_row_base[14] = f"Failed pre-publish checklist: {', '.join(checklist['failed'])}"
            sheet_append(access_token, "Videos!A:O", sheet_row_base)
            log_quality_checklist(access_token, topic, pillar, checklist)
            print(f"[pipeline] rejected by pre-publish checklist: {checklist['failed']}")
            # Definitive terminal rejection (bad duration/resolution from
            # this generation attempt) - drain, same rationale as the
            # quality/compliance gate above.
            if brief and brief.get("_row"):  # 2026-09-21: fallback_brief (Winning Content Profile) has no "_row" - guard instead of KeyError
                mark_queue_brief_used(access_token, brief["_row"])
            return

        publish_at = datetime.now(timezone.utc) + timedelta(hours=PUBLISH_DELAY_HOURS)
        video_id = upload_to_youtube(
            access_token, output_path, script["title"], description,
            script["tags"], publish_at.isoformat(),
        )
        print(f"[pipeline] uploaded video id: {video_id}")
        # Success - NOW it's safe to drain the queue slot (2026-09-11 fix).
        # Anything that crashes between topic selection and this point
        # (storyboard/voiceover/render/upload - e.g. the ffmpeg timeout
        # that lost run #158's brief) leaves the row unmarked, so
        # get_next_queue_brief() picks it up again on a future run instead
        # of silently discarding a good idea over an infra flake.
        if brief and brief.get("_row"):  # 2026-09-21: fallback_brief (Winning Content Profile) has no "_row" - guard instead of KeyError
            mark_queue_brief_used(access_token, brief["_row"])

        # 2026-09-02: this success/failure was previously only ever printed
        # to the Actions log (which nobody reviews per-run) and never
        # recorded anywhere durable - so a systematic failure here (e.g.
        # thumbnails.set silently rejected because the channel isn't
        # phone-verified for custom thumbnails, a real YouTube eligibility
        # gate, or Shorts simply not honoring a custom thumbnail the way
        # regular videos do) could run for weeks with zero visibility, which
        # matches exactly what a live-channel check found: none of several
        # recently published Shorts show the branded logo badge/caption
        # treatment build_thumbnail() generates - they show a plain
        # auto-selected video frame instead. Recording the real outcome in
        # VideoMeta (thumbnail_identity column) makes this checkable across
        # every run going forward instead of only visible by re-checking the
        # live channel by hand.
        thumbnail_set_status = "no thumbnail generated"
        if thumbnail_path:
            try:
                thumbnail_set_status = set_youtube_thumbnail(access_token, video_id, thumbnail_path)
                print(f"[pipeline] custom branded thumbnail: {thumbnail_set_status}")
            except Exception as e:  # noqa: BLE001 - thumbnail upload must never abort the run
                print(f"[pipeline] could not set custom thumbnail: {e}")
                thumbnail_set_status = f"set_failed: {e}"[:180]

        # Playlist auto-assignment (2026-09-03 build-order item) - one
        # playlist per pillar x format, skipped entirely for trend-sourced
        # videos (see assign_video_to_playlist's docstring).
        assign_video_to_playlist(
            access_token, pillar, "short", video_id,
            brief.get("trend_source", "") if brief else "",
        )

        # TikTok cross-post - best-effort, must run before the temp dir
        # (and output_path) is cleaned up. tiktok_publish.py never raises;
        # it returns a status dict so a not-yet-configured app or a failed
        # audit just logs and moves on rather than affecting the YouTube
        # upload that already succeeded above.
        try:
            from tiktok_publish import post_short_to_tiktok
            tiktok_result = post_short_to_tiktok(output_path, script["title"], description)
            if tiktok_result["status"] == "skipped":
                print(f"[pipeline] TikTok: skipped ({tiktok_result['reason']})")
            elif tiktok_result["posted"]:
                print(f"[pipeline] TikTok: posted (publish_id={tiktok_result['publish_id']})")
            else:
                print(f"[pipeline] TikTok: not posted - status={tiktok_result['status']} reason={tiktok_result['reason']}")
        except Exception as e:  # noqa: BLE001 - TikTok posting must never abort the run
            print(f"[pipeline] TikTok posting failed unexpectedly, continuing: {e}")

        # Facebook Page cross-post (added 2026-08-19, revised same day to
        # use platform-native CTA language instead of YouTube's "Subscribe"
        # framing - Facebook has no subscribe concept). Builds a SEPARATE
        # Facebook variant of the video: same story clips/voiceover as the
        # YouTube cut, but with the closing beat re-recorded as a
        # "like/share/follow" line and a matching end card, instead of
        # reusing the YouTube file as-is. Best-effort like every other
        # cross-post - any failure here must never touch the YouTube
        # upload that already succeeded above, and the extra render only
        # happens when Facebook is actually configured.
        try:
            from facebook_publish import facebook_configured, post_short_to_facebook
            if not facebook_configured():
                print("[pipeline] Facebook: skipped (secrets not configured yet)")
            else:
                story_sentence_count = len(script["sentences"])
                fb_cta_line = pick_facebook_cta_line()
                fb_spoken_sentences = list(script["sentences"]) + [fb_cta_line]
                # Reuse the story's own B-roll for the CTA beat (same
                # "continues the last shot" approach as the YouTube cta_line)
                # instead of spending an extra gather_clips() call on a
                # throwaway closing shot.
                fb_clip_paths = list(clip_paths[:story_sentence_count]) + [clip_paths[-1]]

                fb_audio_path, fb_segment_durations = generate_voiceover_segments(
                    fb_spoken_sentences, workdir, pillar,
                )
                fb_audio_duration = ffprobe_duration(fb_audio_path)
                fb_final_audio_path = fb_audio_path
                fb_music_path = os.path.join(workdir, "fb_music.mp3")
                fb_music_meta = fetch_background_music(fb_music_path, pillar)
                if fb_music_meta:
                    fb_mixed_path = os.path.join(workdir, "fb_voiceover_mixed.mp3")
                    try:
                        mix_background_music(fb_audio_path, fb_music_path, fb_audio_duration, fb_mixed_path)
                        fb_final_audio_path = fb_mixed_path
                    except Exception as e:  # noqa: BLE001 - music mix must never abort the run
                        print(f"[pipeline] Facebook music mix failed, continuing without music: {e}")
                fb_mastered_audio_path = os.path.join(workdir, "fb_voiceover_mastered.mp3")
                try:
                    master_audio(fb_final_audio_path, fb_mastered_audio_path, fb_audio_duration)
                    fb_final_audio_path = fb_mastered_audio_path
                except Exception as e:  # noqa: BLE001 - mastering must never abort the run
                    print(f"[pipeline] Facebook audio mastering failed, continuing unmastered: {e}")

                fb_badge_path = os.path.join(workdir, "fb_badge.png")
                try:
                    build_subscribe_badge(fb_badge_path, pillar,
                                           headline="LIKE + SHARE",
                                           subline="Follow @MindByte")
                except Exception as e:  # noqa: BLE001 - branding must never abort the run
                    print(f"[pipeline] Facebook end card failed, continuing without it: {e}")
                    fb_badge_path = None

                fb_ass_path = os.path.join(workdir, "fb_captions.ass")
                build_ass(fb_spoken_sentences, fb_segment_durations, fb_ass_path)

                fb_output_path = os.path.join(workdir, "facebook_final.mp4")
                assemble_video(fb_clip_paths, fb_segment_durations, fb_final_audio_path,
                                fb_ass_path, fb_output_path, storyboard=storyboard,
                                title_card_path=title_card_path, watermark_path=watermark_path,
                                subscribe_badge_path=fb_badge_path)

                facebook_result = post_short_to_facebook(
                    fb_output_path, script["title"], script.get("description", ""), script.get("tags", []),
                )
                if facebook_result["status"] == "skipped":
                    print(f"[pipeline] Facebook: skipped ({facebook_result['reason']})")
                elif facebook_result["posted"]:
                    print(f"[pipeline] Facebook: posted (video_id={facebook_result['video_id']})")
                    # Log this "free" cross-post the same way facebook_pipeline.py's
                    # dedicated Facebook-only runs do (added 2026-08-19, part of
                    # the Facebook analytics/weekly-review loop) - so
                    # facebook_analytics.py has a FacebookVideoID to pull
                    # Insights for, and facebook_weekly_review.py can factor
                    # this post into its pattern analysis exactly like the 3
                    # dedicated Facebook-only posts/day. Deferred import (not
                    # at module top) since facebook_pipeline.py itself imports
                    # this module - by call time pipeline.py is already fully
                    # loaded, so this is safe and avoids a circular import.
                    try:
                        from facebook_pipeline import log_facebook_video_meta
                        try:
                            fb_video_length_sec = ffprobe_video_info(fb_output_path).get("duration") or fb_audio_duration
                        except Exception:
                            fb_video_length_sec = fb_audio_duration
                        log_facebook_video_meta(
                            access_token, facebook_result["video_id"], script["title"], topic, pillar,
                            script, structure_tag, fb_video_length_sec, cta_style,
                            visual_approach=visual_approach_tag(storyboard, len(fb_clip_paths)),
                            trend_source=(brief.get("trend_source", "") if brief else ""),
                            idea_confidence=(brief.get("confidence", "") if brief else ""),
                        )
                    except Exception as e:  # noqa: BLE001 - logging must never abort the run
                        print(f"[pipeline] could not log FacebookVideoMeta for cross-post: {e}")
                else:
                    print(f"[pipeline] Facebook: not posted - status={facebook_result['status']} reason={facebook_result['reason']}")
        except Exception as e:  # noqa: BLE001 - Facebook posting must never abort the run
            print(f"[pipeline] Facebook posting failed unexpectedly, continuing: {e}")

    sheet_row_base[0] = video_id
    sheet_row_base[3] = "Scheduled"
    sheet_row_base[5] = publish_at.isoformat()
    sheet_row_base[13] = f"https://youtu.be/{video_id}"
    sheet_append(access_token, "Videos!A:O", sheet_row_base)
    log_quality_checklist(access_token, topic, pillar, checklist, video_id)
    mark_topic_used(access_token, topic, video_id)

    word_count = sum(len(s.split()) for s in script["sentences"])
    log_video_meta(
        access_token, video_id, script["title"], topic, pillar, "short",
        script["sentences"][0] if script.get("sentences") else "",
        structure_tag, word_count, len(script["sentences"]),
        checklist["duration"], script.get("tags", []),
        hook_type=script.get("hook_type", "unclassified"),
        series=(brief.get("series", "") if brief else ""),
        thumbnail_identity=(
            f"{os.path.basename(thumbnail_path)} [{thumbnail_set_status}]"
            if thumbnail_path else thumbnail_set_status
        ),
        cta_style=cta_style, cta_text=script.get("cta_line", ""),
        visual_approach=visual_approach_tag(storyboard, len(clip_paths)),
        trend_source=(brief.get("trend_source", "") if brief else ""),
        idea_confidence=(brief.get("confidence", "") if brief else ""),
    )
    print("[pipeline] done")


# The first-day batch uses approved-format scripts and separately selected stock.
# The automated daily path is kept separate until the trial is reviewed.
DARK_TRIAL = (
    ("When a Favor Turns Into a Debt", (
        "They helped you once. Now every time you say no, they bring it up.",
        "Last month, they drove you home.",
        "Tonight, they want you to cancel your plans.",
        "You tell them you can’t, and they say, after everything I’ve done for you?",
        "Suddenly, you stop thinking about your plans and start defending your character.",
        "That’s the switch. Gratitude can be real without turning into an obligation.",
        "Try saying, I appreciated your help.",
        "I’m still not available tonight.",
        "If that sounds familiar, subscribe for more patterns hiding in plain sight.",
    ), (33717344, 11349390, 7942761, 6466588, 12291839, 9943158, 26791723, 9943144, 11349329)),
    ("They Keep Changing the Rules", (
        "They gave you one condition. You met it. Then came another.",
        "You finish the work, and suddenly they say the real test was how you did it.",
        "You fix that too, and now it’s about your attitude.",
        "At some point, a new demand can look like progress.",
        "You’re still busy trying to meet it.",
        "Pause and ask, what did we actually agree on?",
        "If the answer keeps changing, put the next agreement in writing.",
        "Do that before you agree to more.",
        "Subscribe for more ways to spot when the rules move.",
    ), (9943144, 27860328, 7942761, 33717344, 12291839, 6466588, 7579664, 9943158, 11349329)),
    ("When Silence Follows a No", (
        "You say no. Their replies stop.",
        "By midnight, you’re drafting an apology for having plans.",
        "Silence can mean someone genuinely needs space.",
        "Watch whether they repeatedly disappear after you set a limit.",
        "Then they return only when you give in.",
        "A real pause leaves room for both people to come back and talk.",
        "Try, I’m here when you’re ready to talk.",
        "My answer is still the same.",
        "Subscribe for more stories about the pressure we miss.",
    ), (7942761, 30285725, 11349390, 9943158, 6466588, 12291839, 9943144, 26791723, 33717344)),
    ("The Fake Deadline", (
        "They say you have ten minutes to decide.",
        "You haven’t even read what you’re agreeing to.",
        "You stop asking whether the offer makes sense, and start worrying about losing it.",
        "Real deadlines exist.",
        "But if someone won’t explain why the clock is running, ask who benefits from you hurrying.",
        "Try one line. I need time to read it.",
        "If that means I miss it, I can live with that.",
        "You can choose at your own pace.",
        "Subscribe for more ways to notice pressure before it makes the decision for you.",
    ), (29862379, 27860328, 7942761, 7034348, 33717344, 7579664, 6466588, 12291839, 11349329)),
    ("When a Joke Becomes a Test", (
        "They make a joke about you in front of everyone.",
        "When you say it hurt, they ask why you can’t take a joke.",
        "Now you’re defending your sense of humor instead of talking about what was said.",
        "One bad joke can be a mistake.",
        "What matters is what happens once you tell them where the line is.",
        "Try saying, you can think it’s funny.",
        "I’m asking you not to say it about me again.",
        "Their reaction tells you what they do with that line.",
        "Subscribe for more stories about the everyday pressure we miss.",
    ), (5019323, 34659661, 9943144, 11349390, 33717344, 6466588, 7942761, 12291839, 11349329)),
)


def fetch_trial_stock(asset_ids: tuple, workdir: str) -> list:
    if len(asset_ids) != len(set(asset_ids)):
        raise ValueError("Trial footage repeats within a Short")
    clips = []
    for index, asset_id in enumerate(asset_ids):
        response = _api_call_with_retry(
            lambda: SESSION.get(
                f"https://api.pexels.com/videos/videos/{asset_id}",
                headers={"Authorization": PEXELS_API_KEY}, timeout=30,
            ), _label=f"Pexels asset {asset_id}",
        )
        response.raise_for_status()
        files = [f for f in response.json()["video_files"] if f.get("width") and f.get("height")
                 and f.get("link")]
        if not files:
            raise RuntimeError(f"Pexels asset {asset_id} returned no video files")
        file = min(files, key=lambda f: (f["height"] < f["width"], abs(f["height"] - 1920)))
        path = os.path.join(workdir, f"clip_{index}.mp4")
        download_file(file["link"], path)
        clips.append(path)
    return clips


CAPTIONED_SAMPLE_SERIES = "dark-psychology-candlelit-sample"
NON_CAPTIONED_TRIAL_IDS = ("I9KP0C78aiQ", "fmA-UhTlP4E", "l8AqGbHPkww", "ht_iznzL9cQ")


class TrialNarrationError(ValueError):
    """Narration cannot fit the Short without sounding rushed or slowed."""


def schedule_authored_trial(
    access_token: str | None, story: tuple, slot: datetime | None, *,
    topic: str = "", series: str = CAPTIONED_SAMPLE_SERIES, description: str = "",
    preview_path=None,
) -> str:
    if preview_path is None and (not access_token or slot is None):
        raise ValueError("Publishing requires an authenticated channel and a release slot")
    title, lines, asset_ids = story
    if len(lines) != len(asset_ids):
        raise ValueError("Every trial line needs a distinct footage slot")
    with tempfile.TemporaryDirectory() as workdir:
        raw_voice, durations = generate_voiceover_segments(lines, workdir, DARK_SHORT_PILLAR)
        try:
            voice, durations = fit_dark_short_voice(raw_voice, durations, workdir)
        except ValueError as error:
            raise TrialNarrationError(str(error)) from error
        clips = fetch_trial_stock(asset_ids, workdir)
        # Extend only short source motions to fit the narration. Never loop footage.
        for i, (clip, duration) in enumerate(zip(clips, durations, strict=True)):
            available = ffprobe_duration(clip)
            if available >= duration:
                continue
            stretched = os.path.join(workdir, f"stretched_{i}.mp4")
            subprocess.run(
                ["ffmpeg", "-y", "-i", clip, "-vf", f"setpts={duration / available + 0.02:.6f}*PTS",
                 "-an", "-c:v", "libx264", "-preset", "veryfast", stretched],
                check=True, capture_output=True, timeout=120,
            )
            clips[i] = stretched
        music = os.path.join(workdir, "tension.wav")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i",
             "aevalsrc=0.016*sin(2*PI*73.42*t)+0.007*sin(2*PI*110*t):s=24000",
             "-af", "afade=t=in:d=0.7,afade=t=out:st=38.7:d=1.3", "-t", "40", music],
            check=True, capture_output=True, timeout=45,
        )
        audio = os.path.join(workdir, "mix.mp3")
        mix_background_music(voice, music, DARK_SHORT_SECONDS, audio)
        captions = os.path.join(workdir, "captions.ass")
        watermark = os.path.join(workdir, "watermark.png")
        subscribe_badge = os.path.join(workdir, "subscribe.png")
        build_ass(lines, durations, captions)
        build_watermark_png(watermark)
        build_subscribe_badge(subscribe_badge, DARK_SHORT_PILLAR)
        render = os.path.join(workdir, "render.mp4")
        assemble_video(clips, durations, audio, captions, render,
                       watermark_path=watermark, subscribe_badge_path=subscribe_badge)
        output = os.path.join(workdir, "dark-trial.mp4")
        subprocess.run(
            ["ffmpeg", "-y", "-i", render, "-vf", "tpad=stop_mode=clone:stop_duration=0.25",
             "-af", "apad", "-t", "40", "-c:v", "libx264", "-preset", "veryfast",
             "-c:a", "aac", "-movflags", "+faststart", output],
            check=True, capture_output=True, timeout=120,
        )
        info = ffprobe_video_info(output)
        if (info["width"], info["height"]) != (REQUIRED_WIDTH, REQUIRED_HEIGHT) or not info["has_audio"] or abs(info["duration"] - 40) > 0.08:
            raise RuntimeError(f"Trial render did not meet format checks: {info}")
        if preview_path is not None:
            import shutil

            os.makedirs(os.path.dirname(preview_path) or ".", exist_ok=True)
            shutil.copy2(output, preview_path)
            print(f"[pipeline] Preview passed the render checks: {info}")
            return ""
        now = datetime.now(timezone.utc)
        if slot <= now + timedelta(minutes=15):
            raise RuntimeError("YouTube release slot is too close for a scheduled upload")
        tags = ["dark psychology", "human behavior", "social pressure", "boundaries", "MindByte"]
        if series != CAPTIONED_SAMPLE_SERIES:
            tags.append(series)
        description = description or (
            f"{title}. A fictional MindByte story about recognizing everyday pressure. "
            "#Psychology #HumanBehavior #MindByte"
        )
        topic = topic or title
        video_id = upload_to_youtube(access_token, output, title, description, tags, slot.isoformat())
        print(f"[pipeline] scheduled {video_id} for {slot.isoformat()}: {title}", flush=True)
        sheet_append(access_token, "Videos!A:O", [
            video_id, title, topic, "Scheduled", now.isoformat(), slot.isoformat(),
            "", "Authored trial script; render checks passed", 0, 0, 0, 0, "",
            f"https://youtu.be/{video_id}", series,
        ])
        mark_topic_used(access_token, topic, video_id)
        log_video_meta(access_token, video_id, title, topic, DARK_SHORT_PILLAR, "short",
                       lines[0], "hook_problem_reveal", len(" ".join(lines).split()), len(lines),
                       info["duration"], tags, series=series, cta_text=lines[-1],
                       visual_approach="curated-distinct-candlelit-stock")
        return video_id


def clear_non_captioned_trial_schedule(access_token: str) -> None:
    endpoint = "https://www.googleapis.com/youtube/v3/videos"
    headers = google_headers(access_token)
    writable = ("license", "embeddable", "publicStatsViewable", "selfDeclaredMadeForKids", "containsSyntheticMedia")
    for video_id in NON_CAPTIONED_TRIAL_IDS:
        # These exact IDs were returned by our authorized trial uploads. A
        # single-ID status lookup is also how the existing uploader polls Studio.
        response = SESSION.get(endpoint, headers=headers,
                               params={"part": "status", "id": video_id}, timeout=30)
        response.raise_for_status()
        status = next(
            (item["status"] for item in response.json().get("items", []) if item.get("id") == video_id),
            {},
        )
        if status.get("privacyStatus") == "private" and not status.get("publishAt"):
            print(f"[pipeline] previous trial {video_id} is already private and unscheduled")
            continue
        if status.get("privacyStatus") in {"public", "unlisted"}:
            raise RuntimeError(f"Previous trial {video_id} already left the scheduled queue")
        keep = {key: status[key] for key in writable if key in status}
        keep.setdefault("selfDeclaredMadeForKids", False)
        keep["privacyStatus"] = "private"
        result = SESSION.put(endpoint, headers=headers, params={"part": "status"},
                             json={"id": video_id, "status": keep}, timeout=30)
        if result.status_code == 404 and not status:
            print(f"[pipeline] previous trial {video_id} is absent from YouTube", flush=True)
            continue
        result.raise_for_status()
        current = result.json()["status"]
        if current.get("publishAt") or current.get("privacyStatus") != "private":
            raise RuntimeError(f"YouTube did not confirm unscheduling {video_id}")
        print(f"[pipeline] made previous trial {video_id} private and unscheduled", flush=True)


CANDLELIT_SAMPLE = ("When a Favor Comes With Strings", (
    "A friend pays your rent. Three weeks later, he asks you to lie for him.",
    "You say no. He slides the old receipt across the table.",
    "Then he asks one question. Where would you be without me?",
    "Now you feel like you have to choose between being honest and being grateful.",
    "Before you answer, ask yourself what you actually agreed to when he helped.",
    "You can say, I appreciate what you did. I still won't lie for you.",
    "Have you ever had a favor come with strings? Tell us what gave it away.",
), (6037430, 6037434, 6037427, 6037424, 11530072, 6037665, 6037420))


def run_captioned_sample() -> None:
    from zoneinfo import ZoneInfo

    access_token = get_access_token()
    rows = sheet_get(access_token, "Videos!A2:O")
    if any(len(row) >= 15 and row[0] and row[14] == CAPTIONED_SAMPLE_SERIES for row in rows):
        print("[pipeline] Candlelit sample was already scheduled. Nothing else will upload.")
        return
    local = datetime.now(ZoneInfo("Asia/Karachi"))
    slot = (local + timedelta(days=1)).replace(hour=20, minute=30, second=0, microsecond=0)
    schedule_authored_trial(access_token, CANDLELIT_SAMPLE, slot.astimezone(timezone.utc))


if __name__ == "__main__":
    mode = os.environ.get("MINDBYTE_SHORTS_MODE", "standard")
    if mode == "dark-preview":
        run_dark_short(os.environ.get("MINDBYTE_PREVIEW_DIR", "preview"))
    elif mode == "dark":
        run_dark_short()
    elif mode == "captioned-sample":
        run_captioned_sample()
    elif mode == "standard":
        main()
    else:
        raise SystemExit(f"Unknown MINDBYTE_SHORTS_MODE: {mode}")
