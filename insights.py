"""Read-only performance report for every Page in pages.json -> INSIGHTS.md and insights.json.
Changes nothing on Facebook. Per Page: followers, daily Page totals (if Meta allows), and every post of
the last DAYS days with its type, time (IST), reactions, comments, shares and, where Meta allows,
reach / views / plays / watch time."""
import json
import os
from datetime import datetime, timedelta, timezone

import requests

GRAPH = "https://graph.facebook.com/v23.0"
IST = timezone(timedelta(hours=5, minutes=30))
DAYS = int(os.environ.get("DAYS", "10"))
CFG = json.load(open("pages.json"))
NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(days=DAYS)
out, data = [f"# Insights - {datetime.now(IST):%d %b %Y %H:%M} IST (last {DAYS} days)", ""], {}


def get(path, token, **p):
    p["access_token"] = token
    r = requests.get(f"{GRAPH}/{path}", params=p, timeout=60)
    try:
        d = r.json()
    except ValueError:
        d = {"error": {"message": r.text[:200]}}
    return d


def err(d):
    e = d.get("error")
    return (e.get("message", "")[:160] if isinstance(e, dict) else str(e)[:160]) if e else ""


def ist(t):
    return datetime.strptime(t.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z").astimezone(IST)


PAGE_METRICS = ["page_impressions_unique", "page_impressions", "page_post_engagements", "page_views_total",
                "page_video_views", "page_daily_follows_unique", "page_daily_unfollows_unique",
                "page_media_view", "page_total_media_view_unique", "page_follows"]
POST_METRICS = ["post_impressions_unique", "post_impressions", "post_media_view", "post_total_media_view_unique",
                "post_clicks", "post_video_views"]
REEL_METRICS = ["blue_reels_play_count", "fb_reels_total_plays", "fb_reels_replay_count",
                "post_impressions_unique", "post_video_avg_time_watched", "post_video_view_time"]


def try_metrics(obj, token, names, edge="insights", **extra):
    got, bad = {}, {}
    for m in names:
        d = get(f"{obj}/{edge}", token, metric=m, **extra)
        if err(d):
            bad[m] = err(d)
            continue
        for row in d.get("data", []):
            got[row["name"]] = row.get("values", [])
    return got, bad


for page in CFG["pages"]:
    sys_token = os.environ.get(page["token"], "").strip()
    name = page["name"]
    if not sys_token:
        out += [f"## {name}", "- no token yet", ""]
        continue
    d = get(page["page_id"], sys_token, fields="access_token,followers_count,fan_count")
    if err(d):
        out += [f"## {name}", f"- can't open Page: {err(d)}", ""]
        continue
    tok = d["access_token"]
    out.append(f"## {name} - followers {d.get('followers_count')} (likes {d.get('fan_count')})")
    rec = {"followers": d.get("followers_count"), "daily": {}, "posts": []}
    # Page totals per day
    got, bad = try_metrics(page["page_id"], tok, PAGE_METRICS, period="day",
                           since=int(SINCE.timestamp()), until=int(NOW.timestamp()))
    if got:
        days = sorted({v["end_time"][:10] for vals in got.values() for v in vals})
        out.append("| day | " + " | ".join(m.replace("page_", "") for m in got) + " |")
        out.append("|" + "---|" * (len(got) + 1))
        for dy in days:
            row = [next((str(v.get("value")) for v in got[m] if v["end_time"][:10] == dy), "") for m in got]
            out.append(f"| {dy} | " + " | ".join(row) + " |")
            rec["daily"][dy] = dict(zip(got, row))
    out.append(f"- Page metrics Meta refused: {', '.join(bad) or 'none'}" + (
        f" ({next(iter(bad.values()))})" if bad else ""))
    # posts (photos, text) and reels
    posts = {}
    fields = ("id,created_time,message,status_type,attachments{media_type,type},"
              "reactions.summary(total_count).limit(0),comments.summary(total_count).limit(0),shares")
    url_path, params = f"{page['page_id']}/published_posts", {"fields": fields, "limit": 100,
                                                                 "since": int(SINCE.timestamp())}
    for _ in range(5):
        r = get(url_path, tok, **params)
        if err(r):
            out.append(f"- posts: {err(r)}")
            break
        for p in r.get("data", []):
            att = ((p.get("attachments") or {}).get("data") or [{}])[0]
            posts[p["id"]] = {"id": p["id"], "time": p["created_time"], "kind": att.get("media_type") or p.get("status_type", "?"),
                              "text": (p.get("message") or "")[:50].replace("\n", " "),
                              "reactions": (p.get("reactions") or {}).get("summary", {}).get("total_count", 0),
                              "comments": (p.get("comments") or {}).get("summary", {}).get("total_count", 0),
                              "shares": (p.get("shares") or {}).get("count", 0)}
        nxt = (r.get("paging") or {}).get("cursors", {}).get("after")
        if not nxt or not r.get("data"):
            break
        params["after"] = nxt
    reels = get(f"{page['page_id']}/video_reels", tok, limit=100, since=int(SINCE.timestamp()),
                fields="id,created_time,description,length,post_id")
    reel_bad = {}
    for v in reels.get("data", []) if not err(reels) else []:
        if ist(v["created_time"]) < SINCE.astimezone(IST):
            continue
        got, bad = try_metrics(v["id"], tok, REEL_METRICS, edge="video_insights")
        reel_bad.update(bad)
        key = v.get("post_id") or v["id"]
        item = posts.get(key) or next((x for x in posts.values() if x["time"] == v["created_time"]), None)
        if item is None:
            item = {"id": key, "time": v["created_time"], "kind": "reel", "text": (v.get("description") or "")[:50],
                    "reactions": "", "comments": "", "shares": ""}
            posts[key] = item
        item["kind"] = f"reel {round(v.get('length') or 0)}s"
        for m, vals in got.items():
            item[m] = vals[0].get("value") if vals else ""
    if err(reels):
        out.append(f"- reels: {err(reels)}")
    # reach for non-reel posts
    post_bad = {}
    for item in posts.values():
        if str(item["kind"]).startswith("reel"):
            continue
        got, bad = try_metrics(item["id"], tok, POST_METRICS)
        post_bad.update(bad)
        for m, vals in got.items():
            item[m] = vals[0].get("value") if vals else ""
    rows = sorted(posts.values(), key=lambda x: x["time"])
    cols = ["reactions", "comments", "shares"] + sorted({k for x in rows for k in x} - {"id", "time", "kind", "text",
                                                                                        "reactions", "comments", "shares"})
    out.append(f"\n{len(rows)} posts")
    out.append("| time IST | type | " + " | ".join(c.replace("post_", "").replace("blue_reels_", "") for c in cols) + " | text |")
    out.append("|" + "---|" * (len(cols) + 3))
    for x in rows:
        out.append(f"| {ist(x['time']):%d %b %H:%M} | {x['kind']} | " + " | ".join(str(x.get(c, "")) for c in cols)
                   + f" | {x['text']} |")
    if reel_bad or post_bad:
        out.append(f"- metrics Meta refused: {', '.join(sorted(set(reel_bad) | set(post_bad)))}"
                   f" ({next(iter({**reel_bad, **post_bad}.values()))})")
    out.append("")
    rec["posts"] = rows
    data[name] = rec

open("INSIGHTS.md", "w").write("\n".join(out) + "\n")
json.dump(data, open("insights.json", "w"), indent=1, default=str)
print("\n".join(out)[:3000])
