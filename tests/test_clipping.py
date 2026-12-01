"""Clip picking, without the network: where a clip may start, the score floor, the second look when the audience
reacted, the best-of-video ranking, the AI's cached rules, and which YouTube captions are read."""
import json
import os
import sys
import tempfile

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-clipping-")
os.environ["DATABASE_URL"] = ""
os.environ.update(PEAKCUT_ACCOUNTS="0", PEAKCUT_FETCH_MODEL="0", PEAKCUT_AI_KEY="test-key-123456",
                  PEAKCUT_AI_PROVIDER="gemini", PEAKCUT_AI_BASE_URL="")
sys.path.insert(0, ".")
import numpy as np  # noqa: E402

from studio import ai, auth, brain, config, ctx, db, jobs, media, transcribe  # noqa: E402

fails = []


def check(name, got, want=True):
    ok = got == want if not callable(want) else want(got)
    print(("PASS " if ok else "FAIL ") + name + (f"   got {got!r}" if not ok else ""))
    ok or fails.append(name)


def words(start, end, step=0.4, text="word"):
    out, t = [], start
    while t + 0.01 < end:
        out.append({"w": text, "s": round(t, 2), "e": round(t + step - 0.05, 2)})
        t += step
    return out


CLIP = {"start": 5, "end": 25, "score": 80, "hook": "He did it", "title": "t", "description": "d",
        "hashtags": ["a"], "reason": "r", "category": "funny"}


def fake(answers, seen):
    def ask(prompt, schema=None, purpose="", **k):
        seen.append({"prompt": prompt, "system": k.get("system", ""), "purpose": purpose})
        return (answers(len(seen) - 1) if callable(answers) else answers), "model-a", 7
    return ask


# ---- where a clip starts: at a spoken phrase, never at a caption line break in the middle of a sentence
talks = []
for a, b in ((0.0, 4.0), (4.6, 8.4), (8.9, 30.0)):        # sentences with a real pause between them
    talks += words(a, b)
lines = brain.make_lines(talks)
check("a phrase starts at the first word and after a pause", brain.phrase_starts(talks), [0.0, 4.6, 8.9])
s, e = brain._snap({"start": 12.5, "end": 28.0}, lines, talks, 10, 25, 30)
check("a start on a 10-second line break is pulled back to the sentence start", 8.6 <= s <= 9.5)
check("...and the end still lands on a sentence end", e > s and e <= 30)

# ---- the score floor: a video does not keep a clip it does not believe in
seen = []
brain.ask_ai = fake([dict(CLIP, score=40), dict(CLIP, start=35, end=52, score=75, hook="Another")], seen)
clips, _ = brain.find_clips(words(0, 60), np.zeros(60), 60.0, max_clips=6, min_len=10, max_len=30, min_score=55)
check("a clip under the score floor is left out", [(round(c["start"], 1), c["score"]) for c in clips], [(34.9, 75)])
seen.clear()
brain.ask_ai = fake([dict(CLIP, score=40)], seen)
clips, _ = brain.find_clips(words(0, 60), np.zeros(60), 60.0, max_clips=6, min_len=10, max_len=30, min_score=55,
                            force=True)
check("Clip anyway ignores the floor", len(clips), 1)
check("...and the AI is told to return its best", "Never return []" in seen[-1]["prompt"]
      and "Do NOT return []" in seen[-1]["system"])

# ---- a second look when the audience reacted but the AI found nothing
loudness = np.zeros(60)
for t in (3, 23, 43):
    loudness[t] = 9.0
seen.clear()
brain.ask_ai = fake(lambda i: [] if i == 0 else [CLIP], seen)
clips, info = brain.find_clips(words(0, 60), loudness, 60.0, max_clips=2, min_len=10, max_len=30)
check("a loud window with no clips is asked once more", [s["purpose"] for s in seen],
      ["Video: finding clips", "Video: finding clips (second look)"])
check("...with the reacted lines quoted", "Look again at the lines marked (LOUD)" in seen[1]["prompt"]
      and "[0.0]" in seen[1]["prompt"])
check("...and the clip it finds is kept", len(clips), 1)
seen.clear()
brain.ask_ai = fake([], seen)
clips, _ = brain.find_clips(words(0, 60), np.zeros(60), 60.0, max_clips=2, min_len=10, max_len=30)
check("a quiet window is not asked twice", len(seen), 1)

# ---- the best clips of a video, not the first ones found
pool = [{"start": 0, "end": 30, "score": 80, "hook": "Good"},
        {"start": 5, "end": 35, "score": 90, "hook": "Better, overlapping"},
        {"start": 100, "end": 130, "score": 70, "hook": "better, overlapping"},
        {"start": 200, "end": 230, "score": 60, "hook": "Fine"}]
chosen = jobs._best(pool, 3)
check("the best score wins, an overlapping moment is skipped, a repeated hook is skipped",
      [(c["start"], c["score"]) for c in chosen], [(5, 90), (200, 60)])
check("clips already made take the room", len(jobs._best(pool, 1, [{"start": 0, "end": 40, "score": 99}])), 1)
check("the score floor is a job setting", jobs.DEFAULTS["min_score"], 55)
check("a block looks a minute ahead and short videos are chosen at the end",
      (jobs.LOOKAHEAD, jobs.RANK_UNTIL), (60, 60 * 60))

# ---- the rules are a system prompt, where each service can cache them
class Reply:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self):
        return self._data


bodies = []


def json_text(x):
    return json.dumps(x)


def fake_post(url, json=None, headers=None, timeout=None, **_k):  # noqa: A002
    bodies.append((url, json))
    if url.endswith(":generateContent"):
        return Reply(200, {"candidates": [{"content": {"parts": [{"text": json_text([CLIP])}]}}],
                           "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 20}})
    if url.endswith("/chat/completions"):
        return Reply(200, {"choices": [{"message": {"content": json_text([CLIP])}}],
                           "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    return Reply(200, {"content": [{"type": "text", "text": json_text([CLIP])}],
                       "usage": {"input_tokens": 10, "output_tokens": 5}})


ai.httpx.post = fake_post
config.AI_PROVIDER, config.AI_BASE_URL = "gemini", ""
ai.call("model-a", "the transcript", brain.SCHEMA, system="THE RULES")
check("Gemini gets the rules as its system instruction", bodies[-1][1]["systemInstruction"]["parts"][0]["text"], "THE RULES")
check("...and only the transcript in the question", bodies[-1][1]["contents"][0]["parts"][-1]["text"], "the transcript")
config.AI_PROVIDER = "openai"
ai.call("model-a", "the transcript", brain.SCHEMA, system="THE RULES")
check("a chat service gets a system message",
      [(m["role"], m["content"]) for m in bodies[-1][1]["messages"]][:1], [("system", "THE RULES")])
config.AI_PROVIDER = "anthropic"
ai.call("model-a", "the transcript", brain.SCHEMA, system="THE RULES")
check("Claude is told to cache the rules", bodies[-1][1]["system"][0]["cache_control"], {"type": "ephemeral"})

# ---- YouTube: a person's subtitles are read before YouTube's own automatic captions
manual = {"language": "en-US", "subtitles": {"en": [{"ext": "json3", "url": "manual"}]},
          "automatic_captions": {"en-orig": [{"ext": "json3", "url": "auto"}]}}
check("a person's subtitles are preferred", media._spoken_caption(manual)[1]["url"], "manual")
auto_only = {"language": "de", "automatic_captions": {"de-orig": [{"ext": "json3", "url": "auto"}]}}
check("without one, the automatic captions in the spoken language are used",
      media._spoken_caption(auto_only)[1]["url"], "auto")
translated = {"language": "de", "subtitles": {"en": [{"ext": "json3", "url": "english"}]},
              "automatic_captions": {"de-orig": [{"ext": "json3", "url": "auto"}]}}
check("a translation is never used for finding", media._spoken_caption(translated)[1]["url"], "auto")

# ---- a whole job: the minute after a block edge is read, and the best moments of the video are the ones made
db.init()
u, _ = auth._create("clipping@example.com", "Clipping", password_hash="x")
media.probe = lambda p: {"duration": 1500.0, "width": 1280, "height": 720}
media.extract_audio = lambda *a, **k: None
media.load_audio = lambda p: np.zeros(1500 * 16000, dtype=np.float32)
media.loudness_per_second = lambda a: np.zeros(1500)
media.save_thumb = lambda *a, **k: False
transcribe.model_ready = lambda lang=None: True
transcribe.transcribe = lambda audio, on_progress=None, lang=None: [
    {"w": "word", "s": round(i * 0.5, 2), "e": round(i * 0.5 + 0.4, 2)} for i in range(int(len(audio) / 32000) + 1)]
asks = []


def fake_find(words_, db_, duration, title, uploader, n, mn, mx, log, force=False, focus="", min_score=0,
              game=None):
    asks.append({"duration": duration, "last": words_[-1]["e"] if words_ else 0})
    i = len(asks) - 1
    if i == 0:
        return [dict(CLIP, start=590, end=640, score=60, hook="First")], {"model": "m", "tokens": 1}
    if i == 1:                          # the next block sees the same moment from its start
        return [dict(CLIP, start=30, end=70, score=70, hook="Second")], {"model": "m", "tokens": 1}
    return [dict(CLIP, start=150, end=210, score=95, hook="Third")], {"model": "m", "tokens": 1}


brain.find_clips = fake_find
jobs.render_one = lambda job_, clip, words_: clip.update(status="done")
with ctx.as_user(u.id):
    job = jobs.create({"type": "file", "path": __file__, "name": "v.mp4"}, {"max_clips": 6}, enqueue=False)
    jobs._run_job(job)
check("a block's transcript reaches a minute past its end",
      asks[0]["duration"] >= 659 and asks[0]["last"] >= 659)
check("only the clips that start inside a block are kept",
      [round(c["start"]) for c in job["clips"]], [590, 1350])
check("the same moment found again from the next block is not made twice",
      [c["hook"] for c in job["clips"]], ["First", "Third"])
check("the best moment of the whole video is made, not only the first ones",
      [c["score"] for c in job["clips"]], [60, 95])

# a very long video keeps making clips as it goes, still without repeating a moment across a block edge
jobs.RANK_UNTIL = 0
asks.clear()
with ctx.as_user(u.id):
    job2 = jobs.create({"type": "file", "path": __file__, "name": "long.mp4"}, {"max_clips": 6}, enqueue=False)
    jobs._run_job(job2)
jobs.RANK_UNTIL = 60 * 60
check("a long video gets its clips made as the transcript grows",
      [round(c["start"]) for c in job2["clips"]], [590, 1350])
check("...and still does not make the same moment twice",
      [c["hook"] for c in job2["clips"]], ["First", "Third"])

print("ALL PASSED" if not fails else f"{len(fails)} failed")
import shutil  # noqa: E402
shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
