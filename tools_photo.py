"""
Twm3 - Photo | helper logic (no UI): config, risk levels, reports.
"""
import csv
import html
import io
import json
import os
from datetime import datetime

from photo_engine import FLAG_INFO, human_size

APP_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Twm3-Photo")
CONFIG_FILE = os.path.join(APP_DIR, "config.json")

RISK_ORDER = {"high": 3, "medium": 2, "low": 1, "none": 0}
RISK_LABEL = {"high": "High", "medium": "Medium", "low": "Low", "none": "Clean"}


# ---------------------------------------------------------------- config
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- risk
def risk_of(res):
    """'high' / 'medium' / 'low' / 'none' for a scan result."""
    if res.get("error"):
        return "none"
    best = 0
    for key in res.get("flags", {}):
        best = max(best, RISK_ORDER[FLAG_INFO[key][1]])
    return {3: "high", 2: "medium", 1: "low", 0: "none"}[best]


def flag_labels(res):
    return [FLAG_INFO[k][0] for k in sorted(res.get("flags", {}), key=lambda k: -RISK_ORDER[FLAG_INFO[k][1]])]


def stats(results):
    ok = [r for r in results if not r.get("error")]
    return {
        "total": len(results),
        "errors": len(results) - len(ok),
        "with_gps": sum(1 for r in ok if "gps" in r["flags"]),
        "high": sum(1 for r in ok if risk_of(r) == "high"),
        "clean": sum(1 for r in ok if risk_of(r) == "none"),
    }


# ---------------------------------------------------------------- CSV / JSON
CSV_FIELDS = ["file", "folder", "format", "size_bytes", "sha256", "risk", "found", "latitude", "longitude",
              "altitude_m", "camera", "taken", "software", "author", "width", "height", "error"]


def build_csv(results):
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
    w.writeheader()
    for r in results:
        g = r.get("gps") or {}
        s = r.get("summary", {})
        w.writerow({
            "file": r["name"], "folder": os.path.dirname(r["path"]), "format": r.get("format") or "",
            "size_bytes": r.get("size", ""), "sha256": r.get("sha256", ""), "risk": RISK_LABEL[risk_of(r)],
            "found": "; ".join(flag_labels(r)), "latitude": g.get("lat", ""), "longitude": g.get("lon", ""),
            "altitude_m": g.get("alt", "") if g.get("alt") is not None else "", "camera": s.get("camera", ""),
            "taken": s.get("taken", ""), "software": s.get("software", ""), "author": s.get("author", ""),
            "width": s.get("width", ""), "height": s.get("height", ""), "error": r.get("error") or "",
        })
    return buf.getvalue()


def build_json(results, when):
    out = []
    for r in results:
        out.append({
            "file": r["path"], "format": r.get("format"), "size_bytes": r.get("size"), "sha256": r.get("sha256"),
            "risk": RISK_LABEL[risk_of(r)], "flags": list(r.get("flags", {})), "gps": r.get("gps"),
            "summary": r.get("summary"), "error": r.get("error"),
            "metadata": {sec["title"]: [{"key": k, "value": v} for k, v in sec["items"]] for sec in r.get("sections", [])},
        })
    return json.dumps({"tool": "Twm3 - Photo", "scanned_at": when, "files": out}, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------- HTML report
_CSS = """
:root{--bg:#08090c;--card:#10121a;--hi:#171b27;--border:#232838;--text:#e6e8ee;--muted:#7d8599;
--accent:#2f81f7;--green:#2ecc71;--amber:#f59e0b;--red:#ef4444}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:"Segoe UI",system-ui,sans-serif}
.wrap{max-width:940px;margin:0 auto;padding:36px 20px 56px}
h1{margin:0;font-size:28px}.sub{color:var(--muted);font-size:13px;margin:6px 0 24px}
.stats{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:22px}
.stat{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:12px 20px;min-width:130px}
.stat b{display:block;font-size:24px}.stat span{color:var(--muted);font-size:12px}
.file{background:var(--card);border:1px solid var(--border);border-radius:12px;margin:12px 0;padding:14px 18px}
.top{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.name{font-weight:700;font-size:15px;word-break:break-all;flex:1;min-width:200px}
.meta{color:var(--muted);font-size:12px;margin-top:4px}
.risk{font-size:12px;font-weight:700;padding:3px 10px;border-radius:99px;border:1px solid}
.risk.high{color:var(--red);border-color:var(--red)}.risk.medium{color:var(--amber);border-color:var(--amber)}
.risk.low{color:var(--accent);border-color:var(--accent)}.risk.none{color:var(--green);border-color:var(--green)}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.chip{font-size:11px;background:var(--hi);border:1px solid var(--border);border-radius:6px;padding:3px 8px}
.chip.high{border-color:var(--red);color:#fca5a5}.chip.medium{border-color:var(--amber);color:#fcd34d}
.gps{margin-top:10px;font-size:13px}.gps a{color:var(--accent);margin-right:12px}
details{margin-top:12px}summary{cursor:pointer;color:var(--muted);font-size:12px}
table{border-collapse:collapse;width:100%;margin:8px 0 4px;font-size:12px}
th{text-align:left;color:var(--muted);font-weight:700;padding:6px 8px 2px;letter-spacing:.08em;font-size:11px}
td{padding:4px 8px;border-top:1px solid var(--border);vertical-align:top;word-break:break-word}
td:first-child{color:var(--muted);width:32%}td{white-space:pre-wrap}
.err{color:var(--red);font-size:13px;margin-top:8px}
footer{margin-top:40px;color:#4a5163;font-size:12px;text-align:center}
"""


def _e(s):
    return html.escape(str(s), quote=True)


def build_html(results, when, version="1.0"):
    st = stats(results)
    order = sorted(results, key=lambda r: (-RISK_ORDER[risk_of(r)], r["name"].lower()))
    out = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>Twm3 - Photo | Metadata report</title><style>{_CSS}</style></head><body><div class='wrap'>",
        "<h1>Twm3 - Photo</h1>",
        f"<div class='sub'>Metadata report &middot; {_e(when)}</div>",
        "<div class='stats'>",
        f"<div class='stat'><b>{st['total']}</b><span>Files scanned</span></div>",
        f"<div class='stat'><b>{st['with_gps']}</b><span>With GPS location</span></div>",
        f"<div class='stat'><b>{st['high']}</b><span>High risk</span></div>",
        f"<div class='stat'><b>{st['clean']}</b><span>No metadata found</span></div>",
        "</div>",
    ]
    for r in order:
        risk = risk_of(r)
        s = r.get("summary", {})
        meta = " &middot; ".join(_e(x) for x in (r.get("format") or "", human_size(r.get("size", 0)),
                                                  f"{s['width']}×{s['height']}" if s.get("width") else "",
                                                  s.get("camera", ""), s.get("taken", "")) if x)
        out.append(f"<div class='file'><div class='top'><div class='name'>{_e(r['name'])}</div>"
                   f"<span class='risk {risk}'>{RISK_LABEL[risk]}</span></div><div class='meta'>{meta}</div>")
        if r.get("error"):
            out.append(f"<div class='err'>{_e(r['error'])}</div></div>")
            continue
        if r.get("flags"):
            chips = "".join(f"<span class='chip {FLAG_INFO[k][1]}'>{_e(FLAG_INFO[k][0])}</span>"
                            for k in sorted(r["flags"], key=lambda k: -RISK_ORDER[FLAG_INFO[k][1]]))
            out.append(f"<div class='chips'>{chips}</div>")
        g = r.get("gps")
        if g:
            out.append(f"<div class='gps'>📍 {g['lat']:.6f}, {g['lon']:.6f} &nbsp; "
                       f"<a href='{_e(g['google'])}' target='_blank' rel='noopener noreferrer'>Google Maps</a>"
                       f"<a href='{_e(g['osm'])}' target='_blank' rel='noopener noreferrer'>OpenStreetMap</a></div>")
        out.append("<details><summary>All metadata</summary><table>")
        for sec in r.get("sections", []):
            out.append(f"<tr><th colspan='2'>{_e(sec['title'].upper())}</th></tr>")
            for k, v in sec["items"]:
                out.append(f"<tr><td>{_e(k)}</td><td>{_e(v)}</td></tr>")
        out.append("</table></details></div>")
    if not results:
        out.append("<div class='file'>No files were scanned.</div>")
    out.append(f"<footer>Generated by Twm3 - Photo v{_e(version)}</footer></div></body></html>")
    return "".join(out)


def pretty_details(res):
    """Plain-text version of one scan result (used by the Copy button)."""
    lines = [res["name"], "=" * len(res["name"])]
    if res.get("error"):
        lines.append("ERROR: " + str(res["error"]))
    for sec in res.get("sections", []):
        lines += ["", sec["title"].upper()]
        lines += [f"  {k}: {v}" for k, v in sec["items"]]
    return "\n".join(lines)
