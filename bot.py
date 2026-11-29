#!/usr/bin/env python3
"""Ark Ship pod bot.

Reads comments on the reel, gives each new commenter a pod, replies in character,
and records who owns which pod in pods.json (and pods.csv).

Safe by default: it only PRINTS replies unless you pass --live.
Standard library only, no installs needed.

Examples
  python bot.py --offline sample_comments.json          # test on saved comments
  python bot.py                                         # dry run against Instagram
  python bot.py --live                                  # really post replies
  python bot.py --who                                   # print the pod list
  python bot.py --list-media                            # find your reel's MEDIA_ID
  python bot.py --refresh-token                         # renew the access token
"""
import argparse
import copy
import csv
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
POD_FILE = HERE / "pods.json"
CSV_FILE = HERE / "pods.csv"
TEMPLATE_FILE = HERE / "templates.json"

MAX_POD = 100_000
API_BASE = os.environ.get("IG_API_BASE", "https://graph.instagram.com/v21.0")
OWN_USERNAME = os.environ.get("IG_USERNAME", "the_ark_ship").lower()
MAX_REPLIES_PER_RUN = int(os.environ.get("MAX_REPLIES_PER_RUN", "8"))
DELAY_MIN = float(os.environ.get("DELAY_MIN", "5"))
DELAY_MAX = float(os.environ.get("DELAY_MAX", "20"))
IG_USER_ID = os.environ.get("IG_USER_ID", "")
LIKE_COMMENTS = os.environ.get("LIKE_COMMENTS", "true").lower() != "false"
LIKES_PER_RUN = int(os.environ.get("LIKES_PER_RUN", "40"))
LIKE_DELAY = float(os.environ.get("LIKE_DELAY", "1.5"))

ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}
NEAR_WORDS = ("above", "below", "under", "next", "near", "beside", "by ",
              "row", "rows", "neighbour", "neighbor", "close", "around")


# ---------------------------------------------------------------- state ----

def load_state():
    with open(POD_FILE, encoding="utf-8") as f:
        state = json.load(f)
    state.setdefault("sealed", [404])
    state.setdefault("pods", {})
    state.setdefault("handled", [])
    state.setdefault("last_template", {})
    state.setdefault("liked", [])
    state.setdefault("like_failed", [])
    return state


def save_state(state):
    tmp = POD_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False, sort_keys=False)
        f.write("\n")
    tmp.replace(POD_FILE)
    write_csv(state)


def write_csv(state):
    rows = sorted(state["pods"].items(), key=lambda kv: int(kv[0]))
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["pod", "username", "requested", "assigned_on", "note"])
        for pod, info in rows:
            w.writerow([pod, info.get("user", ""), info.get("requested", ""),
                        info.get("assigned", ""), info.get("note", "")])


def user_map(state):
    return {info["user"].lower(): int(pod) for pod, info in state["pods"].items()}


def taken_set(state):
    return {int(p) for p in state["pods"]} | {int(p) for p in state["sealed"]}


# -------------------------------------------------------------- parsing ----

def parse_request(text):
    """Work out what the commenter wants. Returns a dict."""
    t = text.lower()
    t = re.sub(r"(?<=\d),(?=\d{3})", "", t)          # 1,337 -> 1337
    numbers = [int(n) for n in re.findall(r"\d+", t) if 1 <= int(n) <= MAX_POD]

    mentions_404 = 404 in numbers
    near_words = any(w in t for w in NEAR_WORDS)
    top = bool(re.search(r"\b(top|first row|front)\b", t))
    ordinal = next((v for k, v in ORDINALS.items() if re.search(rf"\b{k}\b", t)), None)

    req = {"number": None, "top": top, "near404": False, "sealed404": False,
           "anywhere": False}

    if mentions_404 and near_words:
        req["near404"] = True
    elif mentions_404 and len(numbers) == 1:
        req["sealed404"] = True
        req["number"] = 404
    elif numbers:
        req["number"] = numbers[0]
    elif top or ordinal:
        req["top"] = True
        req["number"] = ordinal if ordinal else 1
    else:
        req["anywhere"] = True
    return req


def nearest_free(target, taken):
    if 1 <= target <= MAX_POD and target not in taken:
        return target
    for d in range(1, MAX_POD):
        for cand in (target + d, target - d):
            if 1 <= cand <= MAX_POD and cand not in taken:
                return cand
    raise RuntimeError("No free pods left")


def assign_pod(req, taken):
    """Returns (pod, kind, requested_number_or_None)."""
    if req["sealed404"]:
        return nearest_free(404, taken), "sealed404", 404
    if req["near404"]:
        return nearest_free(404, taken), "near404", 404
    if req["anywhere"]:
        for _ in range(200):
            cand = random.randint(100, MAX_POD)
            if cand not in taken:
                return cand, "any", None
        return nearest_free(MAX_POD // 2, taken), "any", None
    want = req["number"]
    pod = nearest_free(want, taken)
    if pod == want:
        return pod, ("top" if req["top"] else "exact"), want
    return pod, ("top" if req["top"] else "moved"), want


# ------------------------------------------------------------ templates ----

def fmt(n):
    return f"{n:,}"


def pick_template(kind, templates, state):
    options = templates[kind]
    last = state["last_template"].get(kind)
    choices = [i for i in range(len(options)) if i != last] or list(range(len(options)))
    idx = random.choice(choices)
    state["last_template"][kind] = idx
    return options[idx]


def build_reply(username, pod, kind, requested, templates, state):
    body = pick_template(kind, templates, state)
    body = body.format(pod=fmt(pod),
                       requested=fmt(requested) if requested else "that pod")
    return f"@{username} {body}"


# ------------------------------------------------------------ instagram ----

class ApiError(Exception):
    pass


def api(method, path, token, params=None):
    params = dict(params or {})
    params["access_token"] = token
    if path.startswith("http"):
        url, data = path, None
    elif method == "GET":
        url = f"{API_BASE}/{path.lstrip('/')}?{urllib.parse.urlencode(params)}"
        data = None
    else:
        url = f"{API_BASE}/{path.lstrip('/')}"
        data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise ApiError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:500]}")
    except urllib.error.URLError as e:
        raise ApiError(f"Network error: {e}")


def _parse_page(page):
    out = []
    for c in page.get("data", []):
        replied_by = {r.get("username", "").lower()
                      for r in c.get("replies", {}).get("data", [])}
        out.append({"id": c["id"], "text": c.get("text", ""),
                    "username": c.get("username", ""),
                    "timestamp": c.get("timestamp", ""),
                    "replied_by": replied_by})
    return out


def fetch_comments(media_id, token):
    fields = "id,text,username,timestamp,replies{id,username}"
    page = api("GET", f"{media_id}/comments", token, {"fields": fields, "limit": 50})
    out = _parse_page(page)
    for _ in range(19):  # up to ~1000 comments
        nxt = page.get("paging", {}).get("next")
        if not nxt:
            break
        page = api("GET", nxt, token)  # next-page URL already carries the token
        out.extend(_parse_page(page))
    return out


def post_reply(comment_id, message, token):
    return api("POST", f"{comment_id}/replies", token, {"message": message})


def like_comment(comment_id, token):
    return api("POST", f"{IG_USER_ID}/likes", token, {"comment_id": comment_id})


def is_permission_error(msg):
    return bool(re.search(r'"code":\s*(10|190|2\d\d)\b', msg)) or "permission" in msg.lower()


def run_likes(comments, state, live):
    """Like every other-person comment not liked yet. Safe to re-run: liked ids are saved."""
    if not LIKE_COMMENTS or not IG_USER_ID:
        return []
    done = set(state["liked"])
    failed = set(state["like_failed"])
    todo = [c for c in sorted(comments, key=lambda c: c["timestamp"])
            if c["id"] not in done and c["id"] not in failed
            and c["username"] and c["username"].lower() != OWN_USERNAME]
    lines = []
    for c in todo[:LIKES_PER_RUN]:
        if live:
            try:
                like_comment(c["id"], os.environ["IG_ACCESS_TOKEN"])
            except ApiError as e:
                if is_permission_error(str(e)):
                    lines.append(f"Likes stopped: token lacks permission ({e})")
                    break
                failed.add(c["id"])  # e.g. private account, deleted comment
                lines.append(f"Could not like @{c['username']}'s comment, skipping it: {e}")
                continue
            time.sleep(LIKE_DELAY)
        done.add(c["id"])
        lines.append(f"{'liked' if live else '[dry run] would like'} @{c['username']}'s comment")
    if len(todo) > LIKES_PER_RUN:
        lines.append(f"({len(todo) - LIKES_PER_RUN} more comments to like on later runs)")
    state["liked"] = sorted(done)
    state["like_failed"] = sorted(failed)
    return lines


def load_offline(path):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    return [{"id": c["id"], "text": c["text"], "username": c["username"],
             "timestamp": c.get("timestamp", ""),
             "replied_by": {u.lower() for u in c.get("replied_by", [])}}
            for c in raw]


# ----------------------------------------------------------------- main ----

def run(comments, state, live, templates):
    comments = sorted(comments, key=lambda c: c["timestamp"])  # oldest first
    users = user_map(state)
    sent = 0
    summary = []

    for c in comments:
        user = c["username"]
        if not user or user.lower() == OWN_USERNAME:
            continue
        if c["id"] in state["handled"]:
            continue
        if OWN_USERNAME in c["replied_by"]:
            state["handled"].append(c["id"])
            continue
        if sent >= MAX_REPLIES_PER_RUN:
            summary.append(f"(cap reached, @{user} left for next run)")
            continue

        req = parse_request(c["text"])

        # Commenter already has a pod
        if user.lower() in users:
            existing = users[user.lower()]
            if req["anywhere"]:      # chatter, not a claim: stay quiet
                state["handled"].append(c["id"])
                continue
            pod, kind, requested = existing, "already", None
            reply = build_reply(user, pod, kind, requested, templates, state)
            new_claim = False
        else:
            pod, kind, requested = assign_pod(req, taken_set(state))
            reply = build_reply(user, pod, kind, requested, templates, state)
            new_claim = True

        if live:
            try:
                post_reply(c["id"], reply, os.environ["IG_ACCESS_TOKEN"])
            except ApiError as e:
                summary.append(f"FAILED @{user}: {e}")
                continue
            time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))

        if new_claim:
            state["pods"][str(pod)] = {
                "user": user,
                "requested": c["text"][:120],
                "comment_id": c["id"],
                "assigned": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "note": kind,
            }
            users[user.lower()] = pod
        state["handled"].append(c["id"])
        sent += 1
        summary.append(f"@{user}: \"{c['text']}\"\n   -> Pod {fmt(pod)} [{kind}]\n   -> {reply}")

    return summary


def cmd_who(state):
    for pod, info in sorted(state["pods"].items(), key=lambda kv: int(kv[0])):
        print(f"Pod {int(pod):>7,}  @{info['user']}")
    print(f"\n{len(state['pods'])} pods claimed, sealed: {state['sealed']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="really post replies")
    ap.add_argument("--offline", metavar="FILE", help="use comments from a JSON file")
    ap.add_argument("--save", action="store_true",
                    help="with --offline: also save the pod list")
    ap.add_argument("--who", action="store_true", help="print the pod list")
    ap.add_argument("--list-media", action="store_true", help="list your recent posts")
    ap.add_argument("--refresh-token", action="store_true")
    args = ap.parse_args()

    state = load_state()

    if args.who:
        return cmd_who(state)

    token = os.environ.get("IG_ACCESS_TOKEN", "")

    if args.list_media:
        data = api("GET", f"{os.environ.get('IG_USER_ID', 'me')}/media", token,
                   {"fields": "id,caption,media_type,timestamp,permalink", "limit": 10})
        for m in data.get("data", []):
            print(m["id"], m.get("timestamp", "")[:10], m.get("permalink", ""))
        return
    if args.refresh_token:
        data = api("GET", "https://graph.instagram.com/refresh_access_token?"
                   + urllib.parse.urlencode({"grant_type": "ig_refresh_token",
                                             "access_token": token}), token)
        print("New token (put it in your secret):", data.get("access_token"))
        print("Expires in seconds:", data.get("expires_in"))
        return

    templates = json.loads(TEMPLATE_FILE.read_text(encoding="utf-8"))

    if args.offline:
        comments = load_offline(args.offline)
        live, persist = False, args.save
    else:
        if not token or not os.environ.get("MEDIA_ID"):
            sys.exit("Set IG_ACCESS_TOKEN and MEDIA_ID (or use --offline FILE).")
        try:
            comments = fetch_comments(os.environ["MEDIA_ID"], token)
        except ApiError as e:
            sys.exit(f"Could not fetch comments: {e}")
        live, persist = args.live, args.live

    working = state if persist else copy.deepcopy(state)
    summary = run(comments, working, live, templates)
    like_lines = run_likes(comments, working, live)

    print(f"Mode: {'LIVE' if live else 'DRY RUN (nothing posted)'}  |  "
          f"{len(summary)} reply(ies)\n")
    for line in summary:
        print(line + "\n")
    if like_lines:
        print(f"Likes ({len(like_lines)} line(s)):")
        for line in like_lines:
            print("  " + line)
        print()
    if persist:
        save_state(working)
        print("Pod list saved to pods.json and pods.csv")
    elif summary:
        print("Dry run: pod list NOT saved. Use --live (or --offline --save) to save.")


if __name__ == "__main__":
    main()
