import asyncio, datetime as dt, json, os, random, subprocess, textwrap, time
import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

THEMES = ["mystery", "sci-fi twist", "folktale", "heartwarming", "spooky"]
PER_MONTH = 10
PRIVACY = os.getenv("PRIVACY", "private")
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

def find(o, *keys):
    if isinstance(o, str) and o.startswith(("{", "[")):
        try: o = json.loads(o)
        except ValueError: return None
    if isinstance(o, dict):
        for k in keys:
            if o.get(k) not in (None, ""): return o[k]
        o = list(o.values())
    if isinstance(o, list):
        for v in o:
            hit = find(v, *keys)
            if hit is not None: return hit

async def call(s, slug, args):
    r = await s.call_tool("COMPOSIO_MULTI_EXECUTE_TOOL", {"tools": [{"tool_slug": slug, "arguments": args}], "sync_response_to_workbench": False})
    body = json.loads(r.content[0].text)
    resp = (find(body, "results") or [{}])[0].get("response", {})
    if not resp.get("successful"):
        raise RuntimeError(f"{slug}: {resp.get('error') or body.get('error')}")
    return resp.get("data", {})

def write_story(videos):
    seen = [v for v in videos if v.get("views")]
    if seen and random.random() > 0.3:
        theme = random.choices(seen, [v["views"] for v in seen])[0]["theme"]
    else:
        theme = random.choice(THEMES)
    prompt = f"Write an original {theme} story of 110-140 words for a narrated vertical video. Do not repeat these: {[v['title'] for v in videos[-40:]]}. Reply as JSON with keys title (under 90 characters), description, narration."
    for i in range(6):
        model = ("gemini-flash-latest", "gemini-flash-lite-latest")[i % 2]
        r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json"}}, timeout=120)
        if r.status_code not in (429, 500, 503): break
        time.sleep(20)
    r.raise_for_status()
    return theme, json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])

def render(text):
    subprocess.run(["python", "-m", "piper", "-m", "en_US-lessac-medium", "-f", "voice.wav"], input=text, text=True, check=True)
    secs = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", "voice.wav"]))
    words = text.split()
    parts = [words[i:i + 12] for i in range(0, len(words), 12)]
    filters, start = [], 0.0
    for i, p in enumerate(parts):
        end = start + secs * len(p) / len(words)
        with open(f"c{i}.txt", "w") as f: f.write(textwrap.fill(" ".join(p), 22))
        filters.append(f"drawtext=fontfile={FONT}:textfile=c{i}.txt:expansion=none:fontsize=64:fontcolor=white:line_spacing=20:x=(w-text_w)/2:y=(h-text_h)/2:enable='between(t,{start:.2f},{end:.2f})'")
        start = end
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=0x1d1b3a:s=1080x1920:r=30", "-i", "voice.wav", "-vf", ",".join(filters), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "out.mp4"], check=True)

async def make(s, st):
    theme, story = write_story(st["videos"])
    render(story["narration"])
    up = await call(s, "UPLOAD_POST_MCP_CREATE_MEDIA_UPLOAD", {"filename": "story.mp4", "contentType": "video/mp4", "contentLength": os.path.getsize("out.mp4")})
    with open("out.mp4", "rb") as f:
        requests.put(find(up, "upload_url", "uploadUrl"), data=f, headers={"Content-Type": "video/mp4"}, timeout=600).raise_for_status()
    done = await call(s, "UPLOAD_POST_MCP_COMPLETE_MEDIA_UPLOAD", {"uploadId": find(up, "upload_id", "uploadId")})
    post = await call(s, "UPLOAD_POST_MCP_UPLOAD_VIDEO", {"user": "default", "platforms": ["youtube"], "confirmed": True, "title": story["title"][:100], "description": story["description"] + "\n\nStory and voice made with AI.", "videoPathOrUrl": find(done, "media_url", "mediaUrl"), "platformOptions": {"youtubePrivacyStatus": PRIVACY, "youtubeContainsSyntheticMedia": True, "youtubeSelfDeclaredMadeForKids": False}})
    print(json.dumps(post)[:1500])
    st["videos"].append({"id": find(post, "request_id", "requestId"), "title": story["title"], "theme": theme, "made": time.time()})

async def stats(s, st):
    for v in st["videos"][-20:]:
        try:
            d = await call(s, "UPLOAD_POST_MCP_GET_POST_ANALYTICS", {"requestId": v["id"], "platform": "youtube"})
            views = find(find(d, "post_metrics"), "views")
            if views is not None: v["views"] = int(views)
        except RuntimeError as e: print(e)
    today = dt.date.today()
    try:
        d = await call(s, "YOUTUBE_QUERY_ANALYTICS", {"ids": "channel==MINE", "metrics": "estimatedRevenue", "dimensions": "day", "startDate": str(today - dt.timedelta(days=28)), "endDate": str(today)})
        st["earnings"].update(dict(find(d, "rows") or []))
        st["revenue_ok"] = True
    except RuntimeError as e:
        st["revenue_ok"] = False
        print(e)

async def main():
    st = {"videos": [], "earnings": {}}
    if os.path.exists("state.json"):
        with open("state.json") as f: st = json.load(f)
    async with streamablehttp_client("https://connect.composio.dev/mcp", headers={"x-consumer-api-key": os.environ["COMPOSIO_KEY"]}, timeout=180) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            try:
                await stats(s, st)
                if sum(time.time() - v["made"] < 30 * 86400 for v in st["videos"]) < PER_MONTH:
                    await make(s, st)
            finally:
                with open("state.json", "w") as f: json.dump(st, f, indent=1)

asyncio.run(main())
