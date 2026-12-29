"""Comment replier for the Pages in pages.json (only our own Pages, only comments on our own posts).

Every run (every 15 minutes), for each Page and its Instagram:
  1. read recent comments on our recent posts and reels
  2. skip ones already handled, ones written by the Page, ones the Page already answered
  3. ask a free AI to write short, unique replies in the Page's voice (it also says which comments to skip:
     spam, links, hate, sexual, fights, politics, self-harm, anything unsafe)
  4. reply to about reply_share of the good comments and like them; the rest only get a like
  5. at most max_per_run replies per run and max_per_day per day for each account, with random pauses

Modes (MODE env or "mode" in pages.json): check = test tokens and permissions only, dry = write what it
would reply to DRYRUN.md without touching Facebook, live = really reply.
Never stored: tokens, commenter names. Logs keep only the start of the comment and our reply.
"""
import json
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

HERE = Path(__file__).parent
GRAPH = "https://graph.facebook.com/v23.0"
IST = timezone(timedelta(hours=5, minutes=30))
CFG = json.loads((HERE / "pages.json").read_text())
MODE = (os.environ.get("MODE") or "auto").strip()
if MODE == "auto":
    MODE = CFG.get("mode", "dry")
NOW = datetime.now(timezone.utc)
TODAY = NOW.astimezone(IST).strftime("%Y-%m-%d")
NEEDED = {"pages_manage_engagement", "pages_read_user_content", "pages_read_engagement"}
IG_NEEDED = {"instagram_manage_comments"}
report = []          # lines for CHECK.md / DRYRUN.md / REPLIES.md


def log(msg):
    print(msg)
    report.append(msg)


def short(text, n=120):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def ts(s):
    return datetime.strptime(s.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z")


# ---------- Graph API ----------
def gget(path, token, **params):
    params["access_token"] = token
    r = requests.get(f"{GRAPH}/{path}", params=params, timeout=60)
    d = r.json() if r.text.strip() else {}
    if r.status_code != 200 or "error" in d:
        raise RuntimeError(short(json.dumps(d.get("error", d)), 300))
    return d


def gpost(path, token, **data):
    data["access_token"] = token
    r = requests.post(f"{GRAPH}/{path}", data=data, timeout=60)
    d = r.json() if r.text.strip() else {}
    if r.status_code != 200 or "error" in d:
        raise RuntimeError(short(json.dumps(d.get("error", d)), 300))
    return d


def scopes(token):
    try:
        d = gget("debug_token", token, input_token=token).get("data", {})
        return set(d.get("scopes", [])), d.get("is_valid", False)
    except Exception as e:
        print(f"debug_token failed: {e}")
        return set(), None


def open_page(page):
    sys_token = os.environ.get(page["token"], "").strip()
    if not sys_token:
        return None
    d = gget(page["page_id"], sys_token, fields="access_token,name,instagram_business_account{id,username}")
    ig = d.get("instagram_business_account") or {}
    return {"sys": sys_token, "token": d["access_token"], "name": d.get("name", page["name"]),
            "ig_id": ig.get("id") if page.get("instagram", True) else None, "ig_user": ig.get("username", "")}


# ---------- reading comments ----------
COMMENT_FIELDS = "id,message,created_time,from,comments.limit(10){from}"


def fb_comments(page, acc):
    since = int((NOW - timedelta(days=CFG.get("post_max_age_days", 5))).timestamp())
    nested = (f"comments.filter(toplevel).order(reverse_chronological).limit(40){{{COMMENT_FIELDS}}}")
    objects = {}
    for edge, text_field in (("published_posts", "message"), ("video_reels", "description")):
        try:
            d = gget(f"{page['page_id']}/{edge}", acc["token"], limit=25, since=since,
                     fields=f"id,created_time,{text_field},{nested}")
        except Exception as e:
            print(f"{page['name']}: could not read {edge}: {e}")
            continue
        for p in d.get("data", []):
            objects[p["id"]] = (p.get(text_field, ""), p.get("comments", {}).get("data", []))
    out, seen = [], set()
    for post_text, comments in objects.values():
        for c in comments:
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            if (c.get("from") or {}).get("id") == page["page_id"]:
                continue
            answered = any((s.get("from") or {}).get("id") == page["page_id"]
                           for s in c.get("comments", {}).get("data", []))
            out.append({"id": c["id"], "text": c.get("message", ""), "time": c["created_time"],
                        "post": post_text, "answered": answered})
    return out


def ig_comments(page, acc):
    nested = "comments.limit(40){id,text,username,timestamp,replies{username}}"
    d = gget(f"{acc['ig_id']}/media", acc["token"], limit=15, fields=f"id,timestamp,caption,{nested}")
    oldest = NOW - timedelta(days=CFG.get("post_max_age_days", 5))
    out = []
    for m in d.get("data", []):
        if ts(m["timestamp"]) < oldest:
            continue
        for c in m.get("comments", {}).get("data", []):
            if c.get("username") == acc["ig_user"]:
                continue
            answered = any(r.get("username") == acc["ig_user"] for r in c.get("replies", {}).get("data", []))
            out.append({"id": c["id"], "text": c.get("text", ""), "time": c["timestamp"],
                        "post": m.get("caption", ""), "answered": answered})
    return out


# ---------- AI ----------
SERVICES = [
    ("GitHub Models", "https://models.github.ai/inference/chat/completions", "GITHUB_TOKEN",
     ["openai/gpt-4.1-mini", "openai/gpt-4o-mini"]),
    ("Groq", "https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY",
     ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]),
]
GEMINI_MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest", "gemma-3-27b-it"]


def ask_ai(prompt):
    for name, url, key_env, models in SERVICES:
        key = os.environ.get(key_env, "").strip()
        if not key:
            continue
        for model in models:
            try:
                r = requests.post(url, timeout=90, headers={"Authorization": f"Bearer {key}"},
                                  json={"model": model, "temperature": 0.95,
                                        "messages": [{"role": "user", "content": prompt}]})
                text = r.json()["choices"][0]["message"]["content"]
                if text and text.strip():
                    return text
            except Exception as e:
                print(f"{name} ({model}) failed: {short(str(e), 150)}")
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    for model in GEMINI_MODELS if key else []:
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              headers={"x-goog-api-key": key}, timeout=90,
                              json={"contents": [{"parts": [{"text": prompt}]}],
                                    "generationConfig": {"temperature": 0.95}})
            return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
        except Exception as e:
            print(f"Gemini ({model}) failed: {short(str(e), 150)}")
    return ""


def build_prompt(page, items, recent):
    lines = "\n".join(f'{i + 1}. [post: "{short(c["post"], 90)}"] comment: "{short(c["text"], 300)}"'
                      for i, c in enumerate(items))
    avoid = "\n".join(f"- {r}" for r in recent[-30:]) or "- (none yet)"
    return f"""You manage the Facebook/Instagram page "{page['name']}". Page voice: {page['voice']}

Write a reply, as the page admin, to each comment below. Sound like a real person typing on a phone, not a brand or a bot.
Rules for replies:
- 2 to 15 words. Short and natural. Some replies can be all lowercase.
- React to what THIS comment actually says. If it asks a question, answer it briefly.
- Every reply must be different from the others and from the recent replies listed below. Vary the first word.
- At most one emoji, and only in about a third of replies.
- Reply in the same language as the comment.
- No hashtags, no links, no @mentions, no "follow us", "check our page", "link in bio" or any self-promotion.
- Never sexual, never insulting, never political, no medical, legal or money promises.
Write "SKIP" instead of a reply when the comment is: spam, a scam, a link or promotion, hate or insults,
sexual, trolling or a fight, politics or religion arguments, about self-harm or abuse, seems to be from a child,
or makes no sense. When in doubt, SKIP.

Recent replies (do not repeat or reword):
{avoid}

Comments:
{lines}

Answer ONLY with a JSON array, one object per comment, in order: [{{"n": 1, "reply": "..."}}, ...]"""


BANNED = re.compile(r"https?://|www\.|\.com\b|#|@|follow (us|me|the page)|link in bio|check (out )?(our|my) page|dm (us|me)",
                    re.I)


def norm(s):
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).split()


def too_similar(reply, recent):
    a = set(norm(reply))
    for r in recent[-60:]:
        b = set(norm(r))
        if a and b and (a == b or len(a & b) / len(a | b) > 0.7):
            return True
    return False


def ai_replies(page, items, recent):
    text = ask_ai(build_prompt(page, items, recent))
    m = re.search(r"\[.*\]", text, re.S)
    try:
        data = json.loads(m.group(0)) if m else []
    except ValueError:
        data = []
    out, used = {}, list(recent)
    for d in data:
        try:
            i = int(d["n"]) - 1
            reply = str(d["reply"]).strip().strip('"').strip()
        except (KeyError, ValueError, TypeError):
            continue
        if not 0 <= i < len(items):
            continue
        if reply.upper().startswith("SKIP"):
            out[items[i]["id"]] = None
            continue
        if (not reply or len(reply) > 160 or len(reply.split()) > 20 or BANNED.search(reply)
                or too_similar(reply, used)):
            continue                     # bad reply: leave the comment for the next run
        out[items[i]["id"]] = reply
        used.append(reply)
    return out


# ---------- state ----------
def load_state(key):
    p = HERE / "state" / f"{key}.json"
    st = json.loads(p.read_text()) if p.exists() else {}
    st.setdefault("handled", [])
    st.setdefault("recent", [])
    if st.get("day") != TODAY:
        st["day"], st["count"] = TODAY, {}
    st.setdefault("count", {})
    return st


def save_state(key, st):
    st["handled"] = st["handled"][-6000:]
    st["recent"] = st["recent"][-60:]
    p = HERE / "state" / f"{key}.json"
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps(st, indent=1, ensure_ascii=False))


# ---------- one account (Facebook Page or its Instagram) ----------
def run_channel(page, acc, channel, st):
    label = f"{page['name']} {'Instagram' if channel == 'ig' else 'Facebook'}"
    try:
        comments = ig_comments(page, acc) if channel == "ig" else fb_comments(page, acc)
    except Exception as e:
        log(f"- {label}: could not read comments: {e}")
        return
    handled = set(st["handled"])
    max_age = timedelta(hours=CFG.get("comment_max_age_hours", 48))
    min_age = timedelta(minutes=CFG.get("comment_min_age_minutes", 3))
    fresh = []
    for c in comments:
        if c["id"] in handled:
            continue
        if c["answered"]:
            st["handled"].append(c["id"])
            continue
        age = NOW - ts(c["time"])
        if age > max_age or age < min_age:
            continue
        fresh.append(c)
    fresh.sort(key=lambda c: c["time"])            # oldest first, so nothing ages out
    used = st["count"].get(channel, 0)
    room = min(CFG.get("max_per_run", 5), CFG.get("max_per_day", 50) - used)
    if MODE == "dry":
        room = 10
    if not fresh or room <= 0:
        log(f"- {label}: {len(fresh)} new comments, {used} replies today" + (" (daily limit reached)" if room <= 0 else ""))
        return
    batch = fresh[:room * 2]
    replies = ai_replies(page, [c for c in batch if c["text"].strip()], st["recent"])
    done = 0
    for c in batch:
        if done >= room:
            break
        if not c["text"].strip():                  # sticker or photo only: just like it
            action, reply = "like", None
        elif c["id"] not in replies:
            continue                               # AI gave nothing usable: try again next run
        elif replies[c["id"]] is None:
            action, reply = "skip", None
        elif random.random() < CFG.get("reply_share", 0.8):
            action, reply = "reply", replies[c["id"]]
        else:
            action, reply = "like", None
        line = f"- {label}: \"{short(c['text'], 90)}\" -> " + (f"REPLY \"{reply}\"" if reply else action.upper())
        if MODE == "dry":
            log(line)
            if reply:
                done += 1
            continue
        try:
            if action in ("reply", "like") and channel == "fb":
                try:
                    gpost(f"{c['id']}/likes", acc["token"])
                except Exception as e:
                    print(f"like failed (fine): {e}")
            if action == "reply":
                time.sleep(random.uniform(8, 35))
                gpost(f"{c['id']}/replies" if channel == "ig" else f"{c['id']}/comments", acc["token"], message=reply)
                st["recent"].append(reply)
                st["count"][channel] = st["count"].get(channel, 0) + 1
                done += 1
            st["handled"].append(c["id"])
            log(line)
        except Exception as e:
            log(f"- {label}: reply failed: {e}")
            if "(#200)" in str(e) or "permission" in str(e).lower():
                log(f"  -> the token is missing a permission; stopping {label} for this run")
                return
            st["handled"].append(c["id"])           # don't keep retrying a broken comment
    if MODE != "dry":
        log(f"- {label}: {done} replies this run, {st['count'].get(channel, 0)} today")


def check_page(page, acc):
    if not acc:
        log(f"- {page['name']}: waiting for secret {page['token']} (not saved yet)")
        return
    have, valid = scopes(acc["sys"])
    miss = sorted(NEEDED - have) if have else ["(could not read permissions)"]
    ig_miss = sorted(IG_NEEDED - have) if acc["ig_id"] and have else []
    log(f"- {page['name']}: token works, Page opened"
        + (f", Instagram @{acc['ig_user']}" if acc["ig_id"] else ", no Instagram linked")
        + (f". MISSING permissions: {', '.join(miss + ig_miss)}" if miss or ig_miss else ". All permissions OK"))


def main():
    title = {"check": "Token check", "dry": "Dry run (nothing posted)", "live": "Replies"}.get(MODE, MODE)
    log(f"# {title} - {datetime.now(IST).strftime('%d %b %Y %H:%M IST')}\n")
    if MODE not in ("check", "dry", "live"):
        log(f"unknown mode {MODE}")
        return
    for page in CFG["pages"]:
        if page.get("enabled", True) is False:
            continue
        try:
            acc = open_page(page)
        except Exception as e:
            log(f"- {page['name']}: token can't open this Page (is it assigned to the System User?): {e}")
            continue
        if MODE in ("check", "dry"):
            check_page(page, acc)
        if MODE == "check" or not acc:
            if MODE != "check" and not acc:
                print(f"{page['name']}: no token yet ({page['token']})")
            continue
        st = load_state(page["key"])
        run_channel(page, acc, "fb", st)
        if acc["ig_id"]:
            run_channel(page, acc, "ig", st)
        if MODE == "live":
            save_state(page["key"], st)
    out = {"check": "CHECK.md", "dry": "DRYRUN.md", "live": "REPLIES.md"}[MODE]
    text = "\n".join(report) + "\n"
    if MODE == "live":                              # keep a short rolling log
        old = (HERE / out).read_text() if (HERE / out).exists() else ""
        text = (text + "\n" + old)[:30000]
    (HERE / out).write_text(text)


if __name__ == "__main__":
    main()
