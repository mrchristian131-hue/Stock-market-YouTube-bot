import json, os, random, re, textwrap
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

import numpy as np
from openai import OpenAI
from PIL import Image, ImageDraw, ImageFont

W, H = 1280, 720
HISTORY_PATH = Path(os.environ.get("HISTORY_PATH", "/tmp/science_history.json"))
MODEL = os.environ.get("SCIENCE_MODEL", "gpt-4o-mini")

TOPIC_BANK = [
    {"q": "Why is the sky blue?", "cat": "physics", "wiki": ["Rayleigh scattering", "Diffuse sky radiation"]},
    {"q": "How do vaccines train the immune system?", "cat": "biology", "wiki": ["Vaccine", "Adaptive immune system"]},
    {"q": "Why do we have leap years?", "cat": "earth", "wiki": ["Leap year", "Tropical year"]},
    {"q": "How do black holes form?", "cat": "space", "wiki": ["Black hole", "Stellar black hole"]},
    {"q": "Why does ice float?", "cat": "chemistry", "wiki": ["Properties of water", "Hydrogen bond"]},
    {"q": "How does lightning start?", "cat": "earth", "wiki": ["Lightning", "Thunderstorm"]},
    {"q": "Why do cats purr?", "cat": "biology", "wiki": ["Purr"]},
    {"q": "What is dark matter?", "cat": "space", "wiki": ["Dark matter"]},
]

ANGLES = {
    "myth_vs_reality": "Open with a common misconception, then correct it step by step.",
    "mechanism": "Walk through the mechanism one step at a time, in order.",
    "what_if": "Frame the whole video around a 'what if this changed' scenario.",
    "scale": "Explain it through comparisons of scale, with real numbers.",
    "discovery": "Tell how scientists figured this out, in order of discovery.",
}


def _font(size):
    for candidate in ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                      "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def load_history():
    try:
        return json.loads(HISTORY_PATH.read_text())
    except Exception:
        return []


def save_history(entry):
    hist = load_history()
    hist.append(entry)
    try:
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_PATH.write_text(json.dumps(hist[-200:]))
    except Exception as exc:
        print(f"History not saved: {exc}", flush=True)


def pick_topic_and_angle():
    hist = load_history()
    used_q = {h["question"] for h in hist}
    recent_cats = [h["category"] for h in hist[-3:]]
    recent_angles = [h["angle"] for h in hist[-3:]]
    pool = [t for t in TOPIC_BANK if t["q"] not in used_q and t["cat"] not in recent_cats]
    if not pool:
        pool = [t for t in TOPIC_BANK if t["q"] not in used_q]
    if not pool:
        raise RuntimeError("Topic bank is used up. Add more questions to TOPIC_BANK.")
    angle_pool = [a for a in ANGLES if a not in recent_angles] or list(ANGLES)
    return random.choice(pool), random.choice(angle_pool)


def fetch_wikipedia(title, limit=5000):
    url = ("https://en.wikipedia.org/w/api.php?action=query&prop=extracts&explaintext=1"
           f"&redirects=1&format=json&titles={quote(title)}")
    req = Request(url, headers={"User-Agent": "ScienceExplainerBot/1.0"})
    with urlopen(req, timeout=10) as r:
        pages = json.loads(r.read().decode())["query"]["pages"]
    return next(iter(pages.values())).get("extract", "")[:limit]


def gather_sources(topic):
    sources = []
    for title in topic["wiki"]:
        try:
            text = fetch_wikipedia(title)
            if text:
                sources.append({"title": title, "text": text})
        except Exception as exc:
            print(f"Source failed for {title}: {exc}", flush=True)
    if not sources:
        raise RuntimeError("No research sources could be fetched.")
    return sources


def llm_json(system, user):
    resp = OpenAI().chat.completions.create(
        model=MODEL,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
    )
    return json.loads(resp.choices[0].message.content)


def write_episode(topic, angle, sources, feedback=None):
    source_block = "\n\n".join(f"[{s['title']}]\n{s['text']}" for s in sources)
    fix = ""
    if feedback:
        fix = ("\nA previous draft was rejected because these claims were not supported by the sources. "
               "Remove or rewrite them using only the sources:\n- " + "\n- ".join(feedback) + "\n")
    system = ("You write scripts for a science explainer channel. Use ONLY facts found in the "
              "sources, in your own wording. No medical, legal, or investment advice. Never invent numbers.")
    user = f"""Question: {topic['q']}
Angle: {angle} - {ANGLES[angle]}
Sources:
{source_block}
{fix}
Write a 5 to 8 scene video. Vary the structure to fit this angle; do not use a generic template.
Return JSON:
{{"title": "under 70 chars, states the specific question",
  "description": "2-3 sentences plus a line listing the sources",
  "scenes": [{{"type": "bullets|bigstat|compare",
               "heading": "", "points": ["short on-screen lines"],
               "stat": "big number or phrase, only for bigstat",
               "narration": "40-90 words spoken for this scene"}}]}}"""
    return llm_json(system, user)


def fact_check(episode, sources):
    source_block = "\n\n".join(f"[{s['title']}]\n{s['text']}" for s in sources)
    narration = "\n".join(s["narration"] for s in episode["scenes"])
    result = llm_json(
        "You are a fact checker. Flag only claims that contradict the sources or that state a "
        "specific fact, number, name, or date that the sources do not contain. Do not flag "
        "paraphrases, transitions, rhetorical questions, or widely known basics that are consistent with the sources.",
        f"Sources:\n{source_block}\n\nScript:\n{narration}\n\n"
        'Return JSON: {"unsupported": ["each flagged claim"]}')
    return result.get("unsupported", [])


def _trigrams(text):
    words = re.findall(r"[a-z']+", text.lower())
    return {" ".join(words[i:i + 3]) for i in range(len(words) - 2)}


def similarity_score(narration, history, window=15):
    new = _trigrams(narration)
    if not new:
        return 0.0
    best = 0.0
    for h in history[-window:]:
        old = _trigrams(h.get("narration", ""))
        if old:
            best = max(best, len(new & old) / len(new | old))
    return best


def build_episode():
    topic, angle = pick_topic_and_angle()
    sources = gather_sources(topic)
    feedback = None
    for attempt in range(3):
        episode = write_episode(topic, angle, sources, feedback)
        if not episode.get("scenes"):
            continue
        problems = fact_check(episode, sources)
        if problems:
            print(f"Fact check flagged {len(problems)} claims (attempt {attempt + 1}): {problems}", flush=True)
            feedback = problems
            continue
        narration = " ".join(s["narration"] for s in episode["scenes"])
        score = similarity_score(narration, load_history())
        if score > 0.25:
            print(f"Too similar to recent videos ({score:.2f}).", flush=True)
            feedback = None
            continue
        episode.update(topic=topic, angle=angle, narration=narration)
        return episode
    raise RuntimeError("Episode rejected by fact check or similarity check 3 times. Nothing uploaded.")


PALETTES = [((11, 18, 32), (39, 104, 189)), ((16, 24, 20), (46, 139, 87)),
            ((24, 16, 32), (140, 82, 190)), ((30, 20, 14), (205, 127, 50))]


def make_scene_image(scene, palette):
    bg, accent = palette
    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)
    white = (245, 247, 250)
    d.text((70, 55), scene.get("heading", "")[:48], fill=white, font=_font(54))
    d.rectangle((70, 130, 390, 137), fill=accent)
    kind = scene.get("type", "bullets")
    points = [str(p) for p in scene.get("points", [])[:5]]
    if kind == "bigstat" and scene.get("stat"):
        d.text((90, 230), str(scene["stat"])[:24], fill=accent, font=_font(110))
        y = 420
        for p in points[:3]:
            d.text((100, y), p[:70], fill=white, font=_font(32))
            y += 60
    elif kind == "compare" and len(points) >= 2:
        half = len(points) // 2
        for col, group in enumerate((points[:half], points[half:])):
            x, y = 90 + col * 590, 200
            d.rectangle((x - 20, y - 20, x + 540, 620), outline=accent, width=3)
            for p in group:
                for line in textwrap.wrap(p, 30)[:3]:
                    d.text((x, y), line, fill=white, font=_font(30))
                    y += 42
                y += 28
    else:
        y = 190
        for p in points:
            for i, line in enumerate(textwrap.wrap(p, 52)[:2]):
                d.text((90 if i == 0 else 130, y), ("• " if i == 0 else "") + line, fill=white, font=_font(34))
                y += 46
            y += 30
    return np.asarray(img)


def make_science_scenes(episode):
    palette = random.choice(PALETTES)
    title_img = Image.new("RGB", (W, H), palette[0])
    d = ImageDraw.Draw(title_img)
    for i, line in enumerate(textwrap.wrap(episode["title"], 30)[:3]):
        d.text((70, 150 + i * 90), line, fill=(245, 247, 250), font=_font(68))
    d.rectangle((70, 450, 430, 458), fill=palette[1])
    d.text((70, 490), episode["topic"]["cat"].title(), fill=(170, 180, 197), font=_font(34))
    scene_data = [(np.asarray(title_img), episode["title"] + ".")]
    for s in episode["scenes"]:
        scene_data.append((make_scene_image(s, palette), s["narration"]))
    return scene_data


def record_history(episode):
    save_history({"question": episode["topic"]["q"], "category": episode["topic"]["cat"],
                  "angle": episode["angle"], "narration": episode["narration"],
                  "date": datetime.now().isoformat()})
