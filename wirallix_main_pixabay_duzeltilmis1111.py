import os, json, re, html, random, subprocess, sys, time
from pathlib import Path
from urllib.parse import quote
import requests
import feedparser
import edge_tts
from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"
WORK.mkdir(exist_ok=True)
HISTORY = ROOT / "history.json"

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"].strip()
YT_CLIENT_ID = os.environ["YT_CLIENT_ID"]
YT_CLIENT_SECRET = os.environ["YT_CLIENT_SECRET"]
YT_REFRESH_TOKEN = os.environ["YT_REFRESH_TOKEN"]
PRIVACY = os.getenv("PRIVACY", "private").strip().lower()
if PRIVACY not in ("private", "public", "unlisted"):
    PRIVACY = "private"

# Change this only after reviewing several private test uploads.
VOICE = os.getenv("VOICE", "en-US-GuyNeural")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
MAX_VIDEO_SECONDS = 58

def run(cmd):
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

def load_history():
    try:
        return json.loads(HISTORY.read_text(encoding="utf-8"))
    except Exception:
        return {"used_topics": []}

def save_history(data):
    HISTORY.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def get_trends():
    # Google Trends RSS feeds; if one region is unavailable, continue with the others.
    feeds = [
        ("US", "https://trends.google.com/trending/rss?geo=US"),
        ("GB", "https://trends.google.com/trending/rss?geo=GB"),
        ("DE", "https://trends.google.com/trending/rss?geo=DE"),
    ]
    candidates = []
    for region, url in feeds:
        try:
            response = requests.get(url, timeout=25, headers={"User-Agent": "Mozilla/5.0"})
            response.raise_for_status()
            parsed = feedparser.parse(response.content)
            for entry in parsed.entries[:15]:
                title = html.unescape(re.sub(r"<[^>]+>", "", entry.get("title", ""))).strip()
                if title:
                    candidates.append({"region": region, "topic": title, "source": entry.get("link", url)})
        except Exception as exc:
            print(f"Trend feed {region} unavailable: {exc}")
    if not candidates:
        raise RuntimeError("Google Trends RSS did not return any topics. No video was uploaded.")
    return candidates

def choose_topic(candidates, history):
    used = set(history.get("used_topics", []))
    fresh = [x for x in candidates if x["topic"].lower() not in used]
    pool = fresh or candidates
    # Prefer US/GB/DE mix rather than always selecting the first result.
    random.shuffle(pool)
    return pool[0]


def gemini_generate(topic):
    prompt = f"""
Create an original YouTube Shorts package about this trending topic: {topic['topic']}
Trend region: {topic['region']}.
Rules:
- Educational/entertaining, neutral and safe.
- Avoid politics, crime, death, medical advice, financial advice, rumors, and unverified claims.
- Do not claim facts that cannot be supported. If the trend is unclear, explain it cautiously.
- Write a fresh original script, not a summary copied from an article.
- English narration, 95 to 115 words, suitable for about 45-55 seconds.
- Start with a strong but truthful hook. End with a natural question.
- Provide accurate titles and descriptions in English, German, and Arabic.
Return ONLY valid JSON with keys: narration, title_en, description_en, title_de, description_de, title_ar, description_ar.
Description in each language should be concise and include: "Topic selected from Google Trends; details may change."
"""

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"

    response = requests.post(
        url,
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.7,
                "responseMimeType": "application/json"
            }
        },
        timeout=90
    )

    if not response.ok:
        raise RuntimeError(
            f"Gemini API error {response.status_code}: {response.text}"
        )

    raw = response.json()["candidates"][0]["content"]["parts"][0]["text"]
    data = json.loads(raw)

    required = [
        "narration",
        "title_en",
        "description_en",
        "title_de",
        "description_de",
        "title_ar",
        "description_ar"
    ]

    if any(not str(data.get(k, "")).strip() for k in required):
        raise ValueError("Gemini response is missing required fields.")

    data["narration"] = data["narration"].strip()

    if len(data["narration"].split()) > 125:
        raise ValueError("Narration is too long; refusing to render an overlong Short.")

    return data

    

def get_pixabay_video(query):
    response = requests.get("https://pixabay.com/api/videos/", params={
        "key": PIXABAY_API_KEY, "q": query, "per_page": 20,
        "safesearch": "true", "video_type": "film"
    }, timeout=30)
    if not response.ok:
        raise RuntimeError(f"Pixabay API error {response.status_code}: {response.text}")
    hits = response.json().get("hits", [])
    if not hits:
        # Generic fallback search, not a guarantee of a topic match.
        response = requests.get("https://pixabay.com/api/videos/", params={
            "key": PIXABAY_API_KEY, "q": "technology nature abstract", "per_page": 20,
            "safesearch": "true"
        }, timeout=30)
        if not response.ok:
            raise RuntimeError(f"Pixabay fallback API error {response.status_code}: {response.text}")
        hits = response.json().get("hits", [])
    if not hits:
        raise RuntimeError("Pixabay returned no usable stock video.")
    hit = random.choice(hits[:min(10, len(hits))])
    variants = hit.get("videos", {})
    video = variants.get("large") or variants.get("medium") or variants.get("small")
    if not video or not video.get("url"):
        raise RuntimeError("Pixabay result did not contain a downloadable video.")
    return video["url"], hit.get("pageURL", "https://pixabay.com/")

async def make_voice(text, out_path):
    communicate = edge_tts.Communicate(text, VOICE)
    await communicate.save(str(out_path))

def make_srt(narration, out_path, duration=52):
    # Approximate word-aligned captions; timings are evenly distributed.
    words = narration.split()
    chunks = [" ".join(words[i:i+7]) for i in range(0, len(words), 7)]
    total = max(1, len(chunks))
    def stamp(seconds):
        ms = int(seconds * 1000)
        h, rem = divmod(ms, 3600000)
        m, rem = divmod(rem, 60000)
        s, milli = divmod(rem, 1000)
        return f"{h:02}:{m:02}:{s:02},{milli:03}"
    lines = []
    for i, chunk in enumerate(chunks):
        start = duration * i / total
        end = duration * (i + 1) / total
        lines += [str(i+1), f"{stamp(start)} --> {stamp(end)}", chunk, ""]
    out_path.write_text("\n".join(lines), encoding="utf-8")

def render_video(package, video_url):
    source = WORK / "source.mp4"
    audio = WORK / "voice.mp3"
    srt = WORK / "captions.srt"
    output = ROOT / "wirallix_short.mp4"
    r = requests.get(video_url, timeout=90, stream=True)
    r.raise_for_status()
    with source.open("wb") as f:
        for chunk in r.iter_content(1024 * 256):
            if chunk:
                f.write(chunk)
    import asyncio
    asyncio.run(make_voice(package["narration"], audio))
    make_srt(package["narration"], srt)
    # Render vertical 9:16, centered crop, captions, and voiceover.
    srt_filter_path = str(srt.resolve()).replace("\\", "/").replace(":", r"\:")
    cmd = [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(source), "-i", str(audio),
        "-vf", f"scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,subtitles='{srt_filter_path}':force_style='FontName=DejaVu Sans,FontSize=18,Outline=2,Shadow=1,Alignment=2,MarginV=150'",
        "-t", str(MAX_VIDEO_SECONDS), "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-shortest", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(output)
    ]
    run(cmd)
    return output

def youtube_client():
    creds = Credentials(
        None,
        refresh_token=YT_REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=YT_CLIENT_ID,
        client_secret=YT_CLIENT_SECRET,
        scopes=["https://www.googleapis.com/auth/youtube.upload",
                "https://www.googleapis.com/auth/youtube.force-ssl"]
    )
    return build("youtube", "v3", credentials=creds)

def upload_video(path, package, trend, stock_source):
    youtube = youtube_client()
    body = {
        "snippet": {
            "title": package["title_en"][:100],
            "description": (package["description_en"] + f"\n\nTrend region: {trend['region']}\nTrend: {trend['topic']}\nStock footage: {stock_source}")[:5000],
            "categoryId": "22",
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en"
        },
        "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False}
    }
    with open(path, "rb") as media_file:
        from googleapiclient.http import MediaFileUpload
        request = youtube.videos().insert(
            part="snippet,status",
            body=body,
            media_body=MediaFileUpload(str(path), mimetype="video/mp4", resumable=True)
        )
        result = request.execute()
    video_id = result["id"]
    # Add German and Arabic localized metadata. If this fails, the English upload remains available.
    try:
        youtube.videos().update(
            part="localizations",
            body={
                "id": video_id,
                "localizations": {
                    "de": {"title": package["title_de"][:100], "description": package["description_de"][:5000]},
                    "ar": {"title": package["title_ar"][:100], "description": package["description_ar"][:5000]}
                }
            }
        ).execute()
    except Exception as exc:
        print(f"Warning: localized metadata update failed: {exc}")
    return video_id

def main():
    history = load_history()
    candidates = get_trends()
    trend = choose_topic(candidates, history)
    print("Selected trend:", trend)
    package = gemini_generate(trend)
    # Pixabay query is derived from the trend, but footage relevance is not guaranteed.
    video_url, stock_source = get_pixabay_video(trend["topic"])
    video_path = render_video(package, video_url)
    video_id = upload_video(video_path, package, trend, stock_source)
    history.setdefault("used_topics", []).append(trend["topic"].lower())
    history["used_topics"] = history["used_topics"][-100:]
    save_history(history)
    print(f"SUCCESS: https://www.youtube.com/shorts/{video_id}")
    print(f"Privacy status used: {PRIVACY}")

if __name__ == "__main__":
    main()
