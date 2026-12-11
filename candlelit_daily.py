"""Daily candlelit Shorts. Uses the approved MindByte renderer and existing APIs."""
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import pipeline as mb


SERIES = "dark-psychology-candlelit-daily-v1"
KARACHI = ZoneInfo("Asia/Karachi")
FIRST_RELEASE_DAY = date(2026, 12, 7)
# Intended release times in Pakistan. Any scheduled run can fill missing slots.
RELEASE_TIMES = ((1, 0), (6, 0), (10, 30), (16, 0), (20, 30))
MIN_RELEASE_LEAD = timedelta(minutes=30)
HOOK_TEST_START = date(2026, 12, 13)
HOOK_TEST_DAYS = 7


STUDY = {
    6037430: "writer at a candlelit desk, wide",
    6037434: "writer working at the desk",
    6037427: "writer at the desk, portrait",
    6037424: "pen and notebook, close-up",
    6037665: "writer using a typewriter",
    6037937: "writer reflecting on the couch",
    11530072: "hands opening an old book",
    7977624: "quill and open book lit by candles",
}
BAR = {
    7266489: "trench-coat detective at the bar, portrait",
    7265907: "detective glances to the side",
    7265900: "detective seated in a dim room",
    7266478: "detective's hands taking notes",
    7266481: "detective observes the room, portrait",
    7266487: "detective writing at the bar",
    7265898: "detective holding a lighter",
    7265906: "detective sits with a glass",
}
OFFICE = {
    7319204: "detective enters the vintage office",
    7319203: "detective works at a typewriter",
    7319402: "detective seated at the desk",
    7319408: "detective's fingers, close-up",
    7319399: "detective studies the desk, alternate angle",
    7319407: "detective reflects in the office",
    7319505: "a visitor enters the detective's world",
}
READING_ROOM = {
    16820074: "man reads by a window in a dark room",
    16820070: "man reads by candlelight at a table",
    11530072: "hands open an old book",
    7977624: "candle and quill on an open book",
    4562416: "woman reads in a dim room lit by candles",
    4562412: "woman reads under a lamp",
    6041445: "two people seated with books",
    7001501: "person reflects over a vintage book",
}
SCENES = (
    ("a candlelit writer's study", STUDY),
    ("a vintage noir bar, with the detective as the observer", BAR),
    ("a noir detective's office", OFFICE),
    ("a dim reading room, using hands and objects to connect angles", READING_ROOM),
)


def release_slots(day: date) -> tuple[datetime, ...]:
    return tuple(datetime(day.year, day.month, day.day, hour, minute, tzinfo=KARACHI)
                 .astimezone(timezone.utc) for hour, minute in RELEASE_TIMES)


def read_slot(rows: list, slot: datetime) -> str | None:
    for row in rows:
        if len(row) < 15 or row[14] != SERIES or not row[0] or not row[5]:
            continue
        if datetime.fromisoformat(row[5].replace("Z", "+00:00")) == slot:
            return row[0]
    return None


def find_scheduled_upload(access_token: str, slot: datetime) -> str | None:
    # Includes recent owner-only uploads, so a lost Sheet write does not duplicate a slot.
    def get(resource: str, **params) -> list:
        response = mb._api_call_with_retry(
            lambda: mb.SESSION.get(
                f"https://www.googleapis.com/youtube/v3/{resource}",
                headers=mb.google_headers(access_token), params=params, timeout=30,
            ),
            _label=f"YouTube {resource}",
        )
        response.raise_for_status()
        return response.json().get("items", [])

    channels = get("channels", part="contentDetails", mine="true")
    if len(channels) != 1:
        raise RuntimeError("Could not verify the connected channel's uploads playlist")
    playlist = channels[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    uploads = get("playlistItems", part="contentDetails", playlistId=playlist, maxResults=20)
    ids = [item["contentDetails"]["videoId"] for item in uploads]
    if not ids:
        return None
    for item in get("videos", part="snippet,status", id=",".join(ids)):
        publish_at = item.get("status", {}).get("publishAt")
        if not publish_at or SERIES not in item.get("snippet", {}).get("tags", []):
            continue
        if datetime.fromisoformat(publish_at.replace("Z", "+00:00")) == slot:
            return item["id"]
    return None


def hook_test_variant(day: date, slot_number: int) -> str:
    day_offset = (day - HOOK_TEST_START).days
    if not 0 <= day_offset < HOOK_TEST_DAYS:
        return "baseline"
    # Move the three test positions two slots each day to balance release times.
    return "scene_first" if (slot_number - 2 * day_offset) % len(RELEASE_TIMES) < 3 else "control"


def build_story(topic: str, scene: str, assets: dict, feedback: str, *, scene_first: bool = False) -> tuple:
    opening_brief = ""
    if scene_first:
        opening_brief = """Use a plain-English title that names the everyday conflict.
Keep references to detectives, noir, candlelight and other scenery out of the title.
Make beat one one short line of dialogue (at most 12 words) someone would actually
say in that situation. Put straight double quote marks around the dialogue. Show
the conflict immediately. Make beat six give the viewer one specific calm reply
in direct speech they can use in the same situation."""

    prompt = f"""Write an original fictional 40-second English MindByte Short about {json.dumps(topic)}.
Use this visual world: {scene}. Write seven spoken beats totaling 88 to 98 words.
Open on a specific action or short line of dialogue. Build to a recognizable social
pressure pattern, end with a practical response, and make beat seven a natural
comment question or invitation to subscribe. Describe ordinary behavior without
diagnosing anyone or claiming that a single behavior proves intent.
Use the stock performer as the protagonist who notices or handles pressure. Prefer
one visible protagonist per video. Other people can stay off-camera. Do not claim
that a stock actor is manipulative or responsible for real wrongdoing.
Use a different stock ID from this scene for each beat. Match the spoken action or
emotion to each available shot. Treat close-ups as scene details and avoid inventing
visuals the shots cannot show. Pick the opening shot for the opening action.
{opening_brief}
Available shots: {json.dumps(assets)}
Feedback from the last attempt: {feedback or "none"}.
Return JSON with title (max 90 characters), description (one plain-language
sentence), sentences (exactly seven strings), and asset_ids (seven integers in order)."""
    story = json.loads(mb.call_groq(prompt))
    if not isinstance(story, dict):
        raise ValueError("Expected a story object")
    title, description = story.get("title"), story.get("description")
    lines, ids = story.get("sentences"), story.get("asset_ids")
    if not isinstance(title, str) or not title.strip() or len(title) > 90:
        raise ValueError("Use a clear, specific title under 91 characters")
    if not isinstance(description, str) or not description.strip() or len(description) > 500:
        raise ValueError("Supply one short description")
    if not isinstance(lines, list) or len(lines) != 7 or not all(
        isinstance(line, str) and line.strip() for line in lines
    ):
        raise ValueError("Supply seven distinct spoken beats")
    opening_line = lines[0].strip()
    if scene_first and (len(opening_line.split()) > 12
                        or not (opening_line.startswith('"') and opening_line.endswith('"'))):
        raise ValueError("Open with one quoted line of dialogue of at most 12 words")
    if len({line.strip().casefold() for line in lines}) != 7:
        raise ValueError("A spoken beat was repeated")
    if not 88 <= len(" ".join(lines).split()) <= 98:
        raise ValueError("Use 88 to 98 spoken words including the final CTA")
    if not isinstance(ids, list) or len(ids) != 7 or not all(
        type(asset_id) is int and asset_id in assets for asset_id in ids
    ) or len(set(ids)) != 7:
        raise ValueError("Use seven distinct approved footage IDs from the scene")

    script = {"title": title, "description": description, "sentences": lines}
    compliance = mb.compliance_check(script)
    if not compliance["passed"]:
        raise ValueError(f"Compliance review: {compliance['notes']}")
    return (title.strip(), tuple(line.strip() for line in lines), tuple(ids)), description.strip()


def publish_slot(access_token: str, slot: datetime, day_number: int, slot_number: int) -> None:
    rows = mb.sheet_get(access_token, "Videos!A2:O")
    existing = read_slot(rows, slot) or find_scheduled_upload(access_token, slot)
    if existing:
        print(f"[daily] {slot.isoformat()} already scheduled as {existing}", flush=True)
        return

    used = {row[0].strip().casefold() for row in mb.sheet_get(access_token, "UsedTopics!A2:A") if row}
    topics = mb.DARK_SHORT_TOPICS[1:]
    offset = (day_number * len(RELEASE_TIMES) + slot_number) % len(topics)
    topic = next((candidate for candidate in topics[offset:] + topics[:offset]
                  if candidate.casefold() not in used), None)
    if topic is None:
        topic = mb.select_dark_short_topic(access_token, {mb.DARK_SHORT_TOPICS[0].casefold()})
    print(f"[daily] Filling {slot.astimezone(KARACHI).isoformat()}", flush=True)
    variant = hook_test_variant(slot.astimezone(KARACHI).date(), slot_number)
    render_slot(topic, day_number, slot_number, access_token, slot, variant=variant)


def render_slot(topic, day_number, slot_number, access_token=None, slot=None, *, variant="baseline") -> None:
    preview = slot is None
    scene, assets = SCENES[(day_number + slot_number) % len(SCENES)]
    feedback = ""
    for _ in range(3):
        try:
            story, brief = build_story(topic, scene, assets, feedback, scene_first=variant == "scene_first")
        except ValueError as error:
            feedback = str(error)
            continue
        title, _, ids = story
        credits = "Pexels footage: " + ", ".join(f"https://www.pexels.com/video/{asset_id}/" for asset_id in ids)
        description = f"{brief}\n\nA fictional MindByte story.\n{credits}\n\n#Psychology #HumanBehavior #MindByte"
        preview_path = Path("preview", "mindbyte-candlelit.mp4") if preview else None
        try:
            video_id = mb.schedule_authored_trial(
                access_token, story, slot, topic=topic, series=SERIES,
                description=description, preview_path=preview_path,
            )
        except mb.TrialNarrationError as error:
            feedback = f"{error} Choose natural, short sentences near 90 words."
            continue
        if variant != "baseline":
            print(f"[hook-test] variant={variant} slot={slot.isoformat() if slot else 'preview'} "
                  f"video={video_id or 'preview'}", flush=True)
        print(f"[daily] {title} — scene: {scene}; distinct stock IDs: {list(ids)}")
        return
    raise RuntimeError(f"Story and narration checks did not pass: {feedback}")


def main() -> None:
    event = os.environ.get("GITHUB_EVENT_NAME", "workflow_dispatch")
    requested_day = os.environ.get("MINDBYTE_RELEASE_DAY", "").strip()
    if event != "schedule" and not requested_day:
        preview_variant = "scene_first" if os.environ.get("MINDBYTE_HOOK_PREVIEW") == "true" else "baseline"
        render_slot("When someone asks for secrecy before saying what they want", 0, 0, variant=preview_variant)
        return

    today = datetime.now(KARACHI).date()
    day = today + timedelta(days=1) if event == "schedule" else date.fromisoformat(requested_day)
    if not today <= day <= today + timedelta(days=1):
        raise ValueError("Choose today or tomorrow in Pakistan time")
    if day < FIRST_RELEASE_DAY:
        return

    access_token = mb.get_access_token()
    errors = []
    for slot_number, slot in enumerate(release_slots(day)):
        if slot <= datetime.now(timezone.utc) + MIN_RELEASE_LEAD:
            print(f"[daily] Skipping elapsed or imminent slot {slot.astimezone(KARACHI).isoformat()}", flush=True)
            continue
        try:
            publish_slot(access_token, slot, (day - FIRST_RELEASE_DAY).days, slot_number)
        except Exception as error:
            print(f"[daily] Slot {slot.astimezone(KARACHI).isoformat()} failed: {error}", flush=True)
            errors.append(slot)
    if errors:
        raise RuntimeError(f"{len(errors)} release slot(s) failed. Successful uploads are kept.")


if __name__ == "__main__":
    main()
