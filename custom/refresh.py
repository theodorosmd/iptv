"""Weekly refresh of custom/index.m3u.

Keeps the favourites (everything above the INDEX_MARK line) untouched and
rebuilds the index part from the current iptv-org index:
  - upstream streams that fail with a definite error are dropped;
  - streams from the previous index that iptv-org removed but that still
    play are kept, unless the channel is already listed under another URL.
Favourites are only tested, and the results are written to custom/report.md,
along with whether a stream has appeared for the WATCHED channels.

usage: python custom/refresh.py [--playlist custom/index.m3u] [--report custom/report.md]
"""
import argparse
import concurrent.futures as cf
import datetime
import re
import unicodedata
import urllib.parse

import requests

INDEX_URL = "https://iptv-org.github.io/iptv/index.m3u"
FREETV_URL = "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8"
# Channels with no public stream yet: report when one shows up in iptv-org or Free-TV.
# channel name -> text matched against the normalised tvg-id and channel name
WATCHED = {"Suboro TV": "suborotv", "Suroyo TV": "suroyotv"}
INDEX_MARK = "# ---- iptv-org index (auto) ----"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/142 Safari/537.36"
TIMEOUT = 10
# Definite failures. 5xx and connection errors are often temporary, so they are kept.
DEAD = {"HTTP_400", "HTTP_401", "HTTP_404", "HTTP_410", "HTTP_204", "NOT_M3U8", "SSL"}


def parse(lines):
    """Return [(header_lines, url)] for every #EXTINF entry."""
    out, i = [], 0
    while i < len(lines):
        if lines[i].startswith("#EXTINF"):
            j = i + 1
            while j < len(lines) and lines[j].startswith("#"):
                j += 1
            if j < len(lines) and lines[j].strip():
                out.append((lines[i:j], lines[j].strip()))
            i = j + 1
        else:
            i += 1
    return out


def headers_for(header):
    h = {"User-Agent": UA}
    for line in header:
        for attr, key in (("http-user-agent", "User-Agent"), ("http-referrer", "Referer")):
            m = re.search(attr + r'="([^"]+)"', line)
            if m:
                h[key] = m.group(1)
        m = re.match(r"#EXTVLCOPT:http-(user-agent|referrer)=(.*)", line)
        if m:
            h["User-Agent" if m.group(1) == "user-agent" else "Referer"] = m.group(2)
    return h


def check(url, headers, deep=False):
    """Light: the playlist answers. Deep: playlist -> first variant -> last segment."""
    if not url.startswith(("http://", "https://")):
        return "SKIPPED"
    try:
        r = requests.get(url, headers=headers, timeout=TIMEOUT, stream=True)
        if r.status_code != 200:
            r.close()
            return f"HTTP_{r.status_code}"
        body = r.raw.read(200_000, decode_content=True).decode("utf-8", "ignore")
        r.close()
        if "#EXTM3U" not in body[:500]:
            ct = r.headers.get("content-type", "").lower()
            return "OK" if any(k in ct for k in ("video", "mpegurl", "octet")) else "NOT_M3U8"
        if not deep:
            return "OK"
        base = r.url
        items = [l.strip() for l in body.splitlines() if l.strip() and not l.startswith("#")]
        if not items:
            return "EMPTY"
        if "#EXT-X-STREAM-INF" in body:
            r = requests.get(urllib.parse.urljoin(base, items[0]), headers=headers, timeout=TIMEOUT)
            if r.status_code != 200:
                return f"VARIANT_{r.status_code}"
            base = r.url
            items = [l.strip() for l in r.text.splitlines() if l.strip() and not l.startswith("#")]
            if not items:
                return "EMPTY"
        r = requests.get(urllib.parse.urljoin(base, items[-1]), headers=headers, timeout=TIMEOUT, stream=True)
        r.close()
        return "OK" if r.status_code in (200, 206) else f"SEGMENT_{r.status_code}"
    except requests.exceptions.Timeout:
        return "TIMEOUT"
    except requests.exceptions.SSLError:
        return "SSL"
    except requests.exceptions.ConnectionError:
        return "CONN"
    except Exception as e:  # noqa: BLE001 - any other failure is reported, never fatal
        return type(e).__name__


def test_all(entries, deep=False, workers=48):
    with cf.ThreadPoolExecutor(workers) as ex:
        return list(ex.map(lambda e: check(e[1], headers_for(e[0]), deep), entries))


def name(header):
    return header[0].rsplit(",", 1)[-1].strip()


def tvg_id(header):
    m = re.search(r'tvg-id="([^"]*)"', header[0])
    return (m.group(1) if m else "").split("@")[0]


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)|\[.*?\]", "", s))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--playlist", default="custom/index.m3u")
    ap.add_argument("--report", default="custom/report.md")
    args = ap.parse_args()

    lines = open(args.playlist, encoding="utf-8").read().split("\n")
    mark = lines.index(INDEX_MARK)
    favourites, old_index = parse(lines[:mark]), parse(lines[mark + 1:])

    resp = requests.get(INDEX_URL, timeout=120)
    resp.raise_for_status()
    upstream = parse(resp.text.splitlines())
    up_urls = {u for _, u in upstream}
    up_ids = {tvg_id(h) for h, _ in upstream if tvg_id(h)}
    up_names = {norm(name(h)) for h, _ in upstream}

    up_status = test_all(upstream)
    kept = [e for e, st in zip(upstream, up_status) if st not in DEAD]

    candidates = [e for e in old_index if e[1] not in up_urls
                  and not (tvg_id(e[0]) and tvg_id(e[0]) in up_ids)
                  and norm(name(e[0])) not in up_names]
    rescued = [e for e, st in zip(candidates, test_all(candidates)) if st == "OK"]

    index = sorted(kept + rescued, key=lambda e: (name(e[0]).casefold(), e[1]))
    out = lines[:mark + 1] + [x for h, u in index for x in (*h, u)]
    open(args.playlist, "w", encoding="utf-8").write("\n".join(out) + "\n")

    try:
        freetv = parse(requests.get(FREETV_URL, timeout=120).text.splitlines())
    except requests.RequestException:
        freetv = []
    watch_lines = []
    for channel, key in WATCHED.items():
        found = list({u: (h, u) for h, u in upstream + freetv
                      if key in norm(tvg_id(h)) or key in norm(name(h))}.values())
        if not found:
            watch_lines.append(f"- {channel}: no public stream yet")
        for (h, u), st in zip(found, test_all(found, deep=True, workers=4)):
            state = "**AVAILABLE**" if st == "OK" else f"listed but did not play ({st})"
            watch_lines.append(f"- {channel}: {state} - {u}")

    fav_status = test_all(favourites, deep=True, workers=16)
    broken = [(name(h), u, st) for (h, u), st in zip(favourites, fav_status) if st != "OK"]
    today = datetime.date.today().isoformat()
    report = [
        f"# Custom playlist report ({today})",
        "",
        "Tested from a GitHub runner outside France and Turkey: a `403` or a",
        "connection error can be a geo-block or a network limit, not a dead stream.",
        "",
        f"- Index: {len(index)} streams ({len(kept)} from iptv-org, {len(rescued)} kept from the previous index,"
        f" {len(upstream) - len(kept)} dead upstream streams dropped)",
        f"- Favourites: {len(favourites) - len(broken)}/{len(favourites)} play from the runner",
        "",
        "## Watched channels",
        "",
        *watch_lines,
        "",
        "## Favourites that did not play",
        "",
        "| Channel | Result | URL |",
        "|---|---|---|",
        *[f"| {n} | {st} | {u} |" for n, u, st in broken],
        "",
    ]
    open(args.report, "w", encoding="utf-8").write("\n".join(report))
    print("\n".join(report[5:8] + watch_lines))


if __name__ == "__main__":
    main()
