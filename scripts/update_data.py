#!/usr/bin/env python3
"""Refresh data.json and videos.json from Euka (MCP over HTTP).

Needs one environment variable: EUKA_MCP_TOKEN (an Euka MCP access token).
Never put the token in this file or in the repo; store it as a GitHub secret.
Standard library only.
"""
import collections
import datetime as dt
import json
import os
import sys
import urllib.request

MCP_URL = "https://app.euka.ai/api/mcp"
BRAND_ID = "fbfddfd9-3ccf-4d87-9a77-d9b7c496daa0"   # Head & Shoulders
STORE_ID = "b274c8bb-b0ef-4543-aeb7-ba6d6250b82c"
BRAND_NAME = "Head & Shoulders"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Euka product id -> short code used by index.html (the PN table there holds the names).
# A product that is not listed here still appears, just without a product button.
PRODUCT_CODES = {
    "1732696848452654079": "a",  # 2-in-1 Classic Clean Bundle
    "1732600598794048511": "b",  # NFL Limited Edition
    "1732502888602309631": "c",  # Glacier Mint
    "1732696840217072639": "d",  # Classic Clean 3-Pack
    "1732457427924915199": "e",  # Clinical Strength Oil Control
    "1732457421180539903": "e",
    "1732062523420677119": "f",  # Clinical Strength Shampoo
    "1732062524211237887": "g",  # Bare Soothing Hydration
    "1732540184994157567": "h",  # Green Apple
    "1732696876515890175": "i",  # So Fresh, So Cool Bundle
    "1732457382613062655": "j",  # Shea Butter Bundle
    "1732129663279010815": "j",
}
TOP_OVERALL = 25      # videos kept per list regardless of product
TOP_PER_PRODUCT = 8   # extra videos kept per product
MIN_CREATORS = 50     # safety: refuse to overwrite data if far fewer come back


def parse_sse(raw):
    """Return the JSON-RPC response (the message that has an id) from an event stream."""
    last = None
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(l[5:].lstrip(" ") for l in block.split("\n") if l.startswith("data:"))
        if not data.strip():
            continue
        try:
            msg = json.loads(data)
        except ValueError:
            continue
        if isinstance(msg, dict) and "id" in msg and ("result" in msg or "error" in msg):
            last = msg
    return last


class Mcp:
    def __init__(self, token):
        self.token, self.sid, self.n = token, None, 0
        self._post({"jsonrpc": "2.0", "id": self._id(), "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                               "clientInfo": {"name": "hs-leaderboard-updater", "version": "1"}}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _id(self):
        self.n += 1
        return self.n

    def _post(self, body):
        req = urllib.request.Request(MCP_URL, data=json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        req.add_header("Authorization", "Bearer " + self.token)
        if self.sid:
            req.add_header("Mcp-Session-Id", self.sid)
        with urllib.request.urlopen(req, timeout=120) as r:
            self.sid = r.headers.get("Mcp-Session-Id") or self.sid
            raw = r.read().decode()
            ctype = r.headers.get("Content-Type", "")
        if not raw.strip():
            return None
        if "text/event-stream" in ctype or raw.lstrip().startswith(("event:", "data:", ":")):
            return parse_sse(raw)
        return json.loads(raw)

    def call(self, tool, args):
        resp = self._post({"jsonrpc": "2.0", "id": self._id(), "method": "tools/call",
                           "params": {"name": tool, "arguments": args}})
        if not resp or "error" in resp:
            raise RuntimeError("%s failed: %s" % (tool, (resp or {}).get("error")))
        res = resp["result"]
        if res.get("isError"):
            raise RuntimeError("%s error: %s" % (tool, json.dumps(res)[:500]))
        if res.get("structuredContent") is not None:
            out = res["structuredContent"]
        else:
            out = json.loads("".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"))
        # list tools wrap their rows as {"result": [...]}; unwrap so callers get the list
        if isinstance(out, dict) and list(out.keys()) == ["result"]:
            out = out["result"]
        return out


def fetch_members(mcp, window=None):
    """All members with GMV > 0 (all time, or inside window=(start, end))."""
    tt = {"storeId": STORE_ID, "matchedOnly": True, "totalGmv": {"op": "gt", "value": 0}}
    if window:
        tt["dateRange"] = {"startDate": window[0], "endDate": window[1]}
    rows, skip = [], 0
    while True:
        page = mcp.call("list_members", {
            "brandId": BRAND_ID, "filters": {"tiktok": tt}, "include": {"tiktokMetrics": True},
            "sortBy": "total_gmv", "sortOrder": "desc", "take": 500, "skip": skip})
        if not page:
            break
        rows += page
        if len(page) < 500:
            break
        skip += 500
    return rows


def lang(code):
    return code if code in ("en", "es") else "other"


def build_creators(rows_30, rows_all):
    by = {}
    for key, rows in (("m", rows_30), ("a", rows_all)):
        for r in rows:
            t = r.get("tiktokMetrics") or {}
            h = (t.get("handle") or "").strip().lstrip("@")
            if not h:
                continue
            c = by.setdefault(h.lower(), {"h": h, "l": lang(t.get("language")), "a": 0, "m": 0})
            c[key] = round(float(t.get("totalGmv") or 0), 2)
            if t.get("language"):
                c["l"] = lang(t["language"])
    out = [c for c in by.values() if c["a"] > 0 or c["m"] > 0]
    out.sort(key=lambda c: -max(c["a"], c["m"]))
    return out


def fetch_videos(mcp, scope, language):
    scope = dict(scope)
    scope["filter"] = {"creatorLanguages": [language]}
    res = mcp.call("search_videos", {"brandId": BRAND_ID, "scope": scope, "page": 1, "pageSize": 100})
    return res["items"]


def build_video_rows(items):
    rows = []
    for x in items:
        perf = x["performance"]
        g = perf.get("commerce", perf)
        gmv = (g.get("attributedGmv") or {}).get("amount") or 0
        if not gmv:
            continue
        pid = (x.get("product") or {}).get("id")
        rows.append([x["creator"]["handle"], x["videoId"], (x.get("postedAt") or "")[:10],
                     round(gmv, 2), g.get("itemsSold") or 0, perf.get("views") or 0,
                     round(x.get("durationSeconds") or 0), PRODUCT_CODES.get(pid, "")])
    rows.sort(key=lambda r: -r[3])
    seen, kept = collections.Counter(), []
    for i, r in enumerate(rows):
        seen[r[7]] += 1
        if i < TOP_OVERALL or seen[r[7]] <= TOP_PER_PRODUCT:
            kept.append(r)
    return kept


def main():
    token = os.environ.get("EUKA_MCP_TOKEN", "").strip()
    if not token:
        sys.exit("EUKA_MCP_TOKEN is not set")
    today = dt.datetime.now(dt.timezone.utc).date()
    start = today - dt.timedelta(days=29)          # rolling 30 days, today included
    window = (start.isoformat(), today.isoformat())
    mcp = Mcp(token)

    creators = build_creators(fetch_members(mcp, window), fetch_members(mcp))
    if len(creators) < MIN_CREATORS:
        sys.exit("Only %d creators came back; keeping the existing data." % len(creators))
    data = {"asof": today.isoformat(), "from30": start.isoformat(), "brand": BRAND_NAME, "creators": creators}

    windows = {"m": {"kind": "commerceWindow", "dateRange": {"startDate": window[0], "endDate": window[1]}},
               "a": {"kind": "lifetime"}}
    videos = {p: {l: build_video_rows(fetch_videos(mcp, windows[p], l)) for l in ("en", "es")} for p in windows}
    if not all(videos[p][l] for p in videos for l in videos[p]):
        sys.exit("A video list came back empty; keeping the existing data.")

    with open(os.path.join(ROOT, "data.json"), "w") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    with open(os.path.join(ROOT, "videos.json"), "w") as f:
        json.dump(videos, f, separators=(",", ":"), ensure_ascii=False)
    print("OK: %d creators; videos %s" % (len(creators), {p: {l: len(v) for l, v in d.items()} for p, d in videos.items()}))


if __name__ == "__main__":
    main()
