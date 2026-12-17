#!/usr/bin/env python3
"""Refresh data.json (the leaderboard) from Euka. videos.json holds hand-picked examples and is NOT refreshed here (MCP over HTTP).

Needs one environment variable: EUKA_MCP_TOKEN (an Euka MCP access token).
Never put the token in this file or in the repo; store it as a GitHub secret.
Standard library only.
"""
import collections
import datetime as dt
import hashlib
import json
import os
import re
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
CODE_NAMES = {"a": "2-in-1 Classic Clean Bundle", "b": "NFL Limited Edition", "c": "Glacier Mint",
              "d": "Classic Clean 3-Pack", "e": "Clinical Strength Oil Control", "f": "Clinical Strength Shampoo",
              "g": "Bare Soothing Hydration", "h": "Green Apple", "i": "So Fresh, So Cool Bundle",
              "j": "Shea Butter Bundle"}
TOP_N = 20           # creators shown by name on the public page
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


def build_creators(rows_30, rows_all, rows_mtd=()):
    by = {}
    for key, rows in (("m", rows_30), ("a", rows_all), ("t", rows_mtd)):
        for r in rows:
            t = r.get("tiktokMetrics") or {}
            h = (t.get("handle") or "").strip().lstrip("@")
            if not h:
                continue
            c = by.setdefault(h.lower(), {"h": h, "l": lang(t.get("language")), "a": 0, "m": 0, "t": 0})
            c[key] = round(float(t.get("totalGmv") or 0), 2)
            if t.get("language"):
                c["l"] = lang(t["language"])
    out = [c for c in by.values() if c["a"] > 0 or c["m"] > 0 or c["t"] > 0]
    out.sort(key=lambda c: -max(c["a"], c["m"], c["t"]))
    return out


# Title keywords -> one clean name, so look-alike listings of the same product are counted together.
NAME_RULES = [
    ("itchy scalp relief", "BARE Itchy Scalp Relief Serum"),
    ("soothing hydration", "Bare Soothing Hydration"),
    ("calming hydrating", "Bare Calming Hydrating Shampoo"),
    ("advanced oil control", "Clinical Strength Oil Control"),
    ("double coverage", "Double Coverage 2-in-1"),
    ("cooling rush", "Hutch's Cooling Rush Limited Edition"),
    ("scalp care plus", "Scalp Care Plus"),
    ("dry scalp care", "Dry Scalp Care 3-Piece Bundle"),
    ("scalp soothe", "Scalp Soothe 2-Piece Bundle"),
]


def product_name(pid, title):
    n = CODE_NAMES.get(PRODUCT_CODES.get(pid))
    if n:
        return n
    low = (title or "").lower().replace("\u2019", "'")
    for key, name in NAME_RULES:
        if key in low:
            return name
    t = re.sub(r"head\s*&\s*shoulders", "", title or "", flags=re.I).strip(" ,-")
    t = re.split(r",| - | \| ", t)[0].strip()
    if len(t) > 44:
        t = t[:44].rsplit(" ", 1)[0] + "…"
    return t or "Other product"


def top_products(gmv_by_creator):
    """{handle: {name: gmv}} -> {handle: [name, gmv]} of the best-selling product."""
    out = {}
    for h, d in gmv_by_creator.items():
        if d:
            n, g = max(d.items(), key=lambda kv: kv[1])
            out[h] = [n, round(g, 2)]
    return out


def all_products(gmv_by_creator, limit=8):
    """{handle: {name: gmv}} -> {handle: [[name, gmv], ...]} sorted by GMV, best first."""
    out = {}
    for h, d in gmv_by_creator.items():
        rows = sorted(((n, round(g, 2)) for n, g in d.items() if g > 0), key=lambda r: -r[1])[:limit]
        if rows:
            out[h] = [list(r) for r in rows]
    return out


def fetch_window_products(mcp, window):
    """Last-30-day GMV per creator per product (videos ranked by GMV earned in the window)."""
    seen, res_by, page = set(), {}, 1
    while page <= 200:
        res = mcp.call("search_videos", {"brandId": BRAND_ID, "page": page, "pageSize": 100, "scope": {
            "kind": "commerceWindow", "dateRange": {"startDate": window[0], "endDate": window[1]}}})
        stop = not res["items"]
        for x in res["items"]:
            perf = x["performance"]
            g = ((perf.get("commerce") or perf).get("attributedGmv") or {}).get("amount") or 0
            if g <= 0:
                stop = True
                continue
            if x["videoId"] in seen:
                continue
            seen.add(x["videoId"])
            pr = x.get("product") or {}
            d = res_by.setdefault(x["creator"]["handle"].lower(), {})
            nm = product_name(pr.get("id"), pr.get("title"))
            d[nm] = d.get(nm, 0) + g
        if stop or not res.get("pageInfo", {}).get("hasNextPage"):
            break
        page += 1
    return res_by


def fetch_video_totals(mcp, start, month_start):
    """Per creator: videos posted and their views: last 30 days (posted on/after start), all time, and this month."""
    seen, tot, page, prod = set(), {}, 1, {}
    while page <= 400:
        res = mcp.call("search_videos", {"brandId": BRAND_ID, "page": page, "pageSize": 100,
                                         "scope": {"kind": "lifetime"}})
        for x in res["items"]:
            if x["videoId"] in seen:
                continue
            seen.add(x["videoId"])
            t = tot.setdefault(x["creator"]["handle"].lower(), [0, 0, 0, 0, 0, 0])   # n30, nAll, w30, wAll, nMtd, wMtd
            views = (x.get("performance") or {}).get("views") or 0
            g = ((x.get("performance") or {}).get("attributedGmv") or {}).get("amount") or 0
            if g > 0:
                pr = x.get("product") or {}
                nm = product_name(pr.get("id"), pr.get("title"))
                d = prod.setdefault(x["creator"]["handle"].lower(), {})
                d[nm] = d.get(nm, 0) + g
            t[1] += 1
            t[3] += views
            posted = (x.get("postedAt") or "")[:10]
            if posted >= start:
                t[0] += 1
                t[2] += views
            if posted >= month_start:
                t[4] += 1
                t[5] += views
        if not res.get("pageInfo", {}).get("hasNextPage") or not res["items"]:
            break
        page += 1
    return tot, prod


def handle_hash(handle):
    """Public lookup key. The page hashes what a creator types and looks it up; no handle list is published."""
    return hashlib.sha256(("hs:" + handle.strip().lstrip("@").lower()).encode()).hexdigest()[:16]


def count_affiliates(mcp):
    """Everyone in the CRM matched to a TikTok creator in the H&S store (showcase, samples, posted, sold...)."""
    out = mcp.call("count_members", {"brandId": BRAND_ID, "filters": {"tiktok": {"storeId": STORE_ID, "matchedOnly": True}}})
    return int(out["count"])


def build_public(creators, today, start, month_start, affiliates=None):
    """What goes on the public site: the top creators by name, plus one hashed entry per creator
    holding only that creator's own numbers. Brand totals, language labels and the full list are not published."""
    for c in creators:
        c["a"] = max(c["a"], c["m"], c["t"])
    score = {"m": 0, "a": 1, "t": 2}               # period -> index into c["n"], c["w"], c["p"]
    ranked = {}
    for k in ("m", "a", "t"):
        ranked[k] = sorted((c for c in creators if c[k] > 0), key=lambda c: (-c[k], c["h"].lower()))
    rank = {k: {c["h"]: i + 1 for i, c in enumerate(ranked[k])} for k in ranked}

    def own(c, k):
        i = score[k]
        return {"n": (c.get("n") or [0, 0, 0])[i], "w": (c.get("w") or [0, 0, 0])[i], "p": (c.get("p") or [None, None, None])[i]}

    top = {}
    for k in ("m", "a", "t"):
        top[k] = []
        for c in ranked[k][:TOP_N]:
            row = dict(h=c["h"], v=c[k], **own(c, k))
            ps = (c.get("ps") or [None, None, None])[score[k]]
            if ps:
                row["ps"] = ps                      # per-product GMV is published for the named top 20 only
            top[k].append(row)
    lk = {}
    for c in creators:
        e = {}
        for k in ("m", "a", "t"):
            r = rank[k].get(c["h"])
            if not r:
                continue
            prev = ranked[k][r - 2] if r > 1 else None
            e[k] = dict(v=c[k], r=r, g=(round(prev[k] - c[k] + 0.01, 2) if prev else 0), **own(c, k))
        if e:
            lk[handle_hash(c["h"])] = e
    stats = {"sales_30": len(ranked["m"]), "sales_all": len(ranked["a"]), "sales_mtd": len(ranked["t"])}
    if affiliates:
        stats["affiliates"] = affiliates
    return {"stats": stats, "asof": today.isoformat(), "from30": start.isoformat(), "mtd_from": month_start.isoformat(), "brand": BRAND_NAME, "top": top, "lk": lk}


def main():
    token = os.environ.get("EUKA_MCP_TOKEN", "").strip()
    if not token:
        sys.exit("EUKA_MCP_TOKEN is not set")
    today = dt.datetime.now(dt.timezone.utc).date()
    start = today - dt.timedelta(days=29)          # rolling 30 days, today included
    window = (start.isoformat(), today.isoformat())
    month_start = today.replace(day=1)             # month to date (calendar month, UTC)
    window_mtd = (month_start.isoformat(), today.isoformat())
    mcp = Mcp(token)

    creators = build_creators(fetch_members(mcp, window), fetch_members(mcp), fetch_members(mcp, window_mtd))
    if len(creators) < MIN_CREATORS:
        sys.exit("Only %d creators came back; keeping the existing data." % len(creators))
    try:
        tot, prod_all_raw = fetch_video_totals(mcp, start.isoformat(), month_start.isoformat())
        for c in creators:
            t = tot.get(c["h"].lower(), [0, 0, 0, 0, 0, 0])
            c["n"] = [t[0], t[1], t[4]]      # videos posted: last 30 days, all time, month to date
            c["w"] = [t[2], t[3], t[5]]      # views on those videos
    except Exception as e:             # keep the leaderboard updating even if this part fails
        print("video totals skipped:", e)
        prod_all_raw = {}
    try:
        raw_30 = fetch_window_products(mcp, window)
        raw_mtd = fetch_window_products(mcp, window_mtd)
        prod_30, prod_all, prod_mtd = top_products(raw_30), top_products(prod_all_raw), top_products(raw_mtd)
        ps_30, ps_all, ps_mtd = all_products(raw_30), all_products(prod_all_raw), all_products(raw_mtd)
        for c in creators:
            k = c["h"].lower()
            c["p"] = [prod_30.get(k), prod_all.get(k), prod_mtd.get(k)]   # best-selling product: 30 days, all time, month to date
            c["ps"] = [ps_30.get(k), ps_all.get(k), ps_mtd.get(k)]        # GMV per product, best first (shown for the top 20 only)
    except Exception as e:
        print("top products skipped:", e)
    try:
        affiliates = count_affiliates(mcp)
    except Exception as e:
        print("affiliate count skipped:", e)
        affiliates = None
    data = build_public(creators, today, start, month_start, affiliates)
    with open(os.path.join(ROOT, "data.json"), "w") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    print("OK: %d creators (videos.json is hand-picked and not touched)" % len(creators))


if __name__ == "__main__":
    main()
