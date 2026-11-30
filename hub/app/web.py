"""Hub HTTP API and web UI."""
import io
import json
import logging
import os
import time
import urllib.parse
import zipfile
from datetime import datetime, timezone

import httpbase
import hub
import config
from config import VERSION

log = logging.getLogger("web")
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
UI = httpbase.find_ui(HERE)


class App:
    def __init__(self, cfg, auth):
        self.cfg, self.auth = cfg, auth
        self.cache = hub.Cache()
        self.started = time.time()
        self.cross = hub.CrossCapture(cfg)


class Handler(httpbase.Handler):
    server_version = "hopwatch-hub"
    version = VERSION
    static_dir = STATIC
    ui_dir = UI


def _list(q, k):
    return [x for x in (q.get(k) or "").split(",") if x]


def _f(q, k):
    return float(q[k]) if q.get(k) else None


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def probes(h, q=None, enabled=True):
    """Probes picked in ?probe=a,b (default: all enabled)."""
    ps = [p for p in h.app.cfg.probes() if p["enabled"] or not enabled]
    want = set(_list(q or {}, "probe"))
    return [p for p in ps if not want or p["id"] in want]


def by_id(h, pid):
    p = next((p for p in h.app.cfg.probes() if p["id"] == pid), None)
    if not p:
        raise KeyError("no such probe")
    return p


# -------------------------------------------------------------------- info + live status
def api_info(h, q, _):
    c = h.app.cfg.get()
    sec = c["security"]
    return {"product": "Hopwatch Hub", "version": VERSION, "site": c["name"], "now": time.time(),
            "probes": len(h.app.cfg.probes()),
            "auth": {"admin": h.is_admin(), "password_set": bool(sec["password_hash"]),
                     "view_requires_login": sec["view_requires_login"], "can_view": h.can_view()}}


def _live(h):
    def one(p):
        st = hub.call(p, "/api/status", timeout=6)
        info = hub.call(p, "/api/info", timeout=6)
        return {"site": info.get("site"), "version": info.get("version"), "error": st.get("error"),
                "targets": st["targets"], "mtr": st["mtr"], "window_s": st["window_s"], "now": st["now"],
                "roles": st.get("roles") or []}
    ps = probes(h)
    res = h.app.cache.get("live", 2.5, lambda: hub.each(ps, one))
    return [{"id": p["id"], "name": p["name"], "url": p["url"], **res.get(p["id"], {"error": "no answer"})} for p in ps]


def api_live(h, q, _):
    return {"now": time.time(), "probes": _live(h), "correlate": h.app.cfg.get()["correlate"]}


# -------------------------------------------------------------------- series + correlation
def _series(h, q, group="host"):
    t1 = _f(q, "to") or time.time()
    t0 = _f(q, "from") or t1 - 3600
    if t1 <= t0:
        raise ValueError("'from' must be before 'to'")
    pts = int(q.get("points") or 300)
    qs = f"/api/series?from={int(t0)}&to={int(t1)}&points={pts}&group={group}" + ("&agg=worst" if q.get("agg") == "worst" else "")
    for k in ("host", "location"):
        if q.get(k):
            qs += f"&{k}=" + urllib.parse.quote(q[k])
    ps = probes(h, q)
    key = ("series", qs, tuple(p["id"] for p in ps))
    ttl = 15 if t1 > time.time() - 120 else 300
    return ps, t0, t1, h.app.cache.get(key, ttl, lambda: hub.each(ps, lambda p: hub.call(p, qs, timeout=60)))


def _th(q, c):
    k = c["correlate"]
    pick = lambda name: (float(q[name]) if q.get(name) not in (None, "", "off") else None) if name in q \
        else (k[name] if k["use_" + name] else None)
    return {"loss": pick("loss"), "jitter": pick("jitter"), "delay": pick("delay")}


def api_correlate(h, q, _):
    c = h.app.cfg.get()
    ps, t0, t1, res = _series(h, q, "host")
    names = {p["id"]: p["name"] for p in ps}
    data = {pid: d for pid, d in res.items() if "error" not in d}
    k = int(q["min_sites"]) if q.get("min_sites") not in (None, "") else c["correlate"]["min_sites"]
    K = hub.sites_needed(k, len(data))
    out = hub.correlate(data, names, _th(q, c), K, c["correlate"]["site_share"] / 100)
    out.update({"from": t0, "to": t1, "probes": [{"id": p["id"], "name": p["name"]} for p in ps],
                "errors": {names[pid]: d["error"] for pid, d in res.items() if "error" in d},
                "min_sites": K, "min_sites_setting": k, "thresholds": _th(q, c)})
    return out


def api_overview(h, q, _):
    """Everything the overview needs for a time range in one call:
    per site and moment: average loss over all targets, latency above each target's own normal, jitter;
    the moments several sites / one site saw a problem; and per location and site the range values."""
    c = h.app.cfg.get()
    ps, t0, t1, res = _series(h, q, "host")
    names = {p["id"]: p["name"] for p in ps}
    data = {pid: d for pid, d in res.items() if "error" not in d}
    k = c["correlate"]
    # ?sites=a,b: "seen from" only these sites, all of them at the same moment (a subset of the probes);
    # without it, or with every site, the hub setting decides how many sites must see it
    want = [x for x in _list(q, "sites") if x in data]
    sub = 1 < len(want) < len(data)
    cdata = {p: data[p] for p in want} if sub else data
    K = len(cdata) if sub else hub.sites_needed(k["min_sites"], len(data))
    corr_b = hub.correlate(cdata, names, _th({}, c), K, k["site_share"] / 100)
    step, grid, locs = hub.align(data)
    normal = {hst: {p: hub._median([v[0] for v in grid[hst].get(p, {}).values()]) for p in data} for hst in grid}
    th = {"loss": k["loss"], "delay": k["delay"], "jitter": k["jitter"]}
    # per location and moment: the amount at least K sites saw at the same time (the K-th highest value
    # among the sites over the limit), worst IP of the location; 0 when fewer sites saw it
    corr = {"loss": {}, "delay": {}, "jitter": {}}
    for hst, by in grid.items():
        loc = locs[hst]
        ts = {t for p in by for t in by[p]}
        for t in ts:
            vals = {"loss": [], "delay": [], "jitter": []}
            for p in cdata:
                v = by.get(p, {}).get(t)
                if not v:
                    continue
                avg, loss, jit = v
                if loss is not None and loss > th["loss"]:
                    vals["loss"].append(loss)
                if jit is not None and jit > th["jitter"]:
                    vals["jitter"].append(jit)
                base = normal[hst].get(p)
                if avg is not None and base is not None and avg - base > th["delay"]:
                    vals["delay"].append(avg - base)
            for sig, vs in vals.items():
                vs.sort(reverse=True)
                amount = vs[K - 1] if len(vs) >= K else 0.0
                d = corr[sig].setdefault(loc, {})
                d[t] = max(d.get(t, 0.0), amount)
    grid_t = sorted({t for hst in grid for p in grid[hst] for t in grid[hst][p]})
    lines = {}
    for sig, per in corr.items():
        out = []
        for loc, pts in per.items():
            peak = max(pts.values() or [0])
            if peak > 0:
                out.append({"name": loc, "peak": round(peak, 2), "t": grid_t, "v": [round(pts[t], 2) if t in pts else None for t in grid_t]})
        out.sort(key=lambda x: -x["peak"])
        lines[sig] = out[:20]
    # the same per site: what each site saw on its own (worst IP of the location, over the limit only)
    by_probe = {}
    for p in data:
        per = {"loss": {}, "delay": {}, "jitter": {}}
        for hst, by in grid.items():
            loc, base = locs[hst], normal[hst].get(p)
            for t, (avg, loss, jit) in by.get(p, {}).items():
                vals = {"loss": loss if loss is not None and loss > th["loss"] else 0.0,
                        "jitter": jit if jit is not None and jit > th["jitter"] else 0.0,
                        "delay": (avg - base) if avg is not None and base is not None and avg - base > th["delay"] else 0.0}
                for sig, v in vals.items():
                    d = per[sig].setdefault(loc, {})
                    d[t] = max(d.get(t, 0.0), v)
        by_probe[p] = {}
        for sig, locd in per.items():
            out = [{"name": loc, "peak": round(max(pts.values() or [0]), 2), "t": grid_t,
                    "v": [round(pts[t], 2) if t in pts else None for t in grid_t]} for loc, pts in locd.items()]
            out = sorted([x for x in out if x["peak"] > 0], key=lambda x: -x["peak"])[:20]
            by_probe[p][sig] = out
    verdict, sigv = {}, {}
    for i in corr_b["incidents"]:
        v = verdict.setdefault(i["location"], {"target": set(), "one": set()})
        (v["target"] if i["kind"] == "target" else v["one"]).update(i["site_names"])
        # per signal: which sites saw it together (at the same moment) and which only on their own
        s = sigv.setdefault((i["location"], i["signal"]), {"together": set(), "alone": set(), "together_s": 0})
        if i["kind"] == "target":
            s["together"].update(i["site_names"])
            s["together_s"] += int(i["t1"] - i["t0"]) + step
        else:
            s["alone"].update(i["site_names"])
    rows = {}
    for hst, by in grid.items():
        loc = locs[hst]
        r = rows.setdefault(loc, {"location": loc, "hosts": [], "by": {}})   # "DC1 · ISP" when the target has a role
        r["hosts"].append(hst)
        for p, pts in by.items():
            b = r["by"].setdefault(p, {"avg": [], "loss": [], "jit": []})
            for avg, loss, jit in pts.values():
                if avg is not None:
                    b["avg"].append(avg)
                if loss is not None:
                    b["loss"].append(loss)
                if jit is not None:
                    b["jit"].append(jit)
    out_rows = []
    for loc, r in sorted(rows.items()):
        by = {}
        for p, b in r["by"].items():
            by[p] = {"avg": round(sum(b["avg"]) / len(b["avg"]), 2) if b["avg"] else None,
                     "loss": round(sum(b["loss"]) / len(b["loss"]), 2) if b["loss"] else None,
                     "max_loss": round(max(b["loss"]), 1) if b["loss"] else None,
                     "jitter": round(sum(b["jit"]) / len(b["jit"]), 2) if b["jit"] else None}
        v = verdict.get(loc, {"target": set(), "one": set()})
        sig = {sg: {"together": sorted(x["together"]), "alone": sorted(x["alone"]), "together_s": x["together_s"]}
               for (lc, sg), x in sigv.items() if lc == loc}
        out_rows.append({"location": loc, "hosts": sorted(r["hosts"]), "by": by,
                         "several": sorted(v["target"]), "one": sorted(v["one"] - v["target"]), "sig": sig})
    return {"from": t0, "to": t1, "step": step, "probes": [{"id": p["id"], "name": p["name"]} for p in ps],
            "lines": lines, "by_probe": by_probe, "min_sites": K, "all_sites": sub or not k["min_sites"], "sites": want if sub else [],
            "incidents": [{k2: i[k2] for k2 in ("t0", "t1", "kind", "location", "host", "signal", "site_names")} for i in corr_b["incidents"]][:500], "thresholds": th, "simultaneous": corr_b["buckets"], "locations": out_rows,
            "errors": {names[pid]: d["error"] for pid, d in res.items() if "error" in d}}


def api_series(h, q, _):
    group = q.get("group") or "location"
    ps, t0, t1, res = _series(h, q, group)
    out, errors = [], {}
    for p in ps:
        d = res.get(p["id"]) or {}
        if "error" in d:
            errors[p["name"]] = d["error"]
            continue
        for s in d["series"]:
            out.append({"name": f"{s['name']} · {p['name']}", "probe": p["id"], "probe_name": p["name"], "location": s["location"],
                        "host": s.get("host"), "points": s["points"]})
    steps = [d["step"] for d in res.values() if "step" in d]
    return {"from": t0, "to": t1, "step": max(steps) if steps else None, "series": out, "errors": errors}


# -------------------------------------------------------------------- MTR across probes
def api_mtr_list(h, q, _):
    qs = "/api/mtr?limit=" + str(int(q.get("limit") or 500))
    for k in ("from", "to", "host", "trig", "status"):
        if q.get(k):
            qs += f"&{k}=" + urllib.parse.quote(q[k])
    ps = probes(h, q)
    res = hub.each(ps, lambda p: hub.call(p, qs, timeout=20))
    runs, errors, busy = [], {}, {}
    for p in ps:
        d = res.get(p["id"]) or {}
        if "error" in d:
            errors[p["name"]] = d["error"]
            continue
        busy[p["id"]] = {"running": len(d.get("running", [])), "queued": len(d.get("queued", []))}
        for r in d["runs"]:
            runs.append({**r, "probe": p["id"], "probe_name": p["name"]})
    runs.sort(key=lambda r: -(r.get("started") or r["created"]))
    return {"runs": runs, "errors": errors, "busy": busy}


def api_run(h, q, _):
    p = by_id(h, q.get("probe"))
    r = hub.call(p, f"/api/mtr/{int(q['id'])}")
    r.update({"probe": p["id"], "probe_name": p["name"]})
    return r


def api_run_file(h, q, _):
    """Pass a report / export file through from a probe."""
    p = by_id(h, q.get("probe"))
    path = f"/api/mtr/report/{int(q['id'])}" if q.get("kind") != "export" else \
        "/api/mtr/export?format=" + (q.get("format") or "zip") + "&ids=" + ",".join(str(int(x)) for x in _list(q, "ids"))
    data, ctype, disp = hub.call(p, path, raw=True, timeout=60)
    name = disp.split("filename=")[-1].strip('"') if "filename=" in disp else "mtr.txt"
    name = "".join(ch for ch in name if ch.isalnum() or ch in "-_.") or "mtr.txt"     # never trust a header from elsewhere
    h._send(200, data, ctype or "application/octet-stream", {"Content-Disposition": f'attachment; filename="{"".join(ch for ch in p["name"] if ch.isalnum() or ch in "-_") or "probe"}-{name}"'})


def api_mtr_start(h, q, _):
    b = h._body()
    hosts = b.get("hosts") or []
    if not hosts:
        raise ValueError("pick at least one target")
    want = set(b.get("probes") or [])
    ps = [p for p in probes(h) if not want or p["id"] in want]
    if not ps:
        raise ValueError("pick at least one probe")
    body = {"hosts": hosts, "mode": b.get("mode") or "icmp", "port": b.get("port"), "cycles": b.get("cycles"),
            "note": "from hub"}

    def start(p):
        # a probe only traces its own targets: send each probe the ones it has
        st = hub.call(p, "/api/status", timeout=8)
        mine = [x for x in hosts if any(t["host"] == x and t["enabled"] for t in st["targets"])]
        if not mine:
            return {"ids": [], "skipped": hosts}
        r = hub.call(p, "/api/mtr", {**body, "hosts": mine}, timeout=20)
        return {"ids": r["ids"], "skipped": [x for x in hosts if x not in mine]}
    res = hub.each(ps, start)
    return {"results": [{"probe": p["id"], "probe_name": p["name"], **res.get(p["id"], {})} for p in ps]}


# -------------------------------------------------------------------- evidence across probes
def api_evidence(h, q, _):
    c = h.app.cfg.get()
    t1 = _f(q, "to") or time.time()
    t0 = _f(q, "from") or t1 - 3600
    params = {"from": int(t0), "to": int(t1), "note": (q.get("note") or "")[:500]}
    for k in ("host", "location"):
        if q.get(k):
            params[k] = q[k]
    qs = "/api/evidence?" + urllib.parse.urlencode(params)
    ps = probes(h, q)
    res = hub.each(ps, lambda p: hub.call(p, qs, raw=True, timeout=180))
    corr = api_correlate(h, {**q, "from": str(t0), "to": str(t1), "points": "2000"}, None)
    lines = [f"Evidence pack from {c['name']} (Hopwatch Hub {VERSION})",
             f"Window:  {iso(t0)}  to  {iso(t1)}  (UTC)", f"Created: {iso(time.time())}",
             f"Sites:   {', '.join(p['name'] for p in ps)}", ""]
    if params["note"]:
        lines += ["Note: " + params["note"], ""]
    lines += ["Each site has its own folder with its README, ping data, events and MTR reports.", "",
              f"Problems seen from at least {corr['min_sites']} sites at the same time (target side):"]
    tg = [i for i in corr["incidents"] if i["kind"] == "target"]
    for i in sorted(tg, key=lambda x: x["t0"]):
        lines.append(f"  {iso(i['t0'])} for {int(i['t1'] - i['t0'])} s  {i['location']} {i['host']}  {i['signal']}  "
                     + ", ".join(f"{k} {v}" for k, v in i["worst"].items()))
    if not tg:
        lines.append("  none")
    lines += ["", "Seen from one site only (the path from that site, or that site's own link):"]
    one = [i for i in corr["incidents"] if i["kind"] != "target"]
    for i in sorted(one, key=lambda x: x["t0"])[:300]:
        lines.append(f"  {iso(i['t0'])} for {int(i['t1'] - i['t0'])} s  {i['location']} {i['host']}  {i['signal']}  "
                     f"{'site link' if i['kind'] == 'site' else 'path'} at {', '.join(i['site_names'])}")
    if not one:
        lines.append("  none")
    if corr["errors"]:
        lines += ["", "Sites that did not answer: " + "; ".join(f"{k}: {v}" for k, v in corr["errors"].items())]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", "\n".join(lines) + "\n")
        z.writestr("incidents.json", json.dumps(corr["incidents"], indent=1))
        for p in ps:
            d = res.get(p["id"])
            if isinstance(d, dict):
                z.writestr(f"{p['name']}/ERROR.txt", d.get("error", "no answer") + "\n")
                continue
            folder = "".join(ch if ch.isalnum() or ch in "-_ ." else "_" for ch in p["name"])
            with zipfile.ZipFile(io.BytesIO(d[0])) as inner:
                for n in inner.namelist():
                    z.writestr(f"{folder}/{n}", inner.read(n))
    name = f"hopwatch-evidence-{time.strftime('%Y%m%d-%H%M%SZ', time.gmtime())}.zip"
    h._send(200, buf.getvalue(), "application/zip", {"Content-Disposition": f'attachment; filename="{name}"'})


# -------------------------------------------------------------------- settings
def api_config_get(h, q, _):
    return h.app.cfg.public()


def api_config_put(h, q, _):
    h.app.cfg.update(h._body())
    h.app.cache.d.clear()
    return h.app.cfg.public()


def api_probe_test(h, q, _):
    """Check address and token before saving: info is public, config needs the token."""
    b = h._body()
    p = {"name": b.get("name") or "probe", "url": str(b.get("url") or "").rstrip("/"), "token": b.get("token") or ""}
    if not p["token"] and b.get("id"):
        p["token"] = next((x["token"] for x in h.app.cfg.probes() if x["id"] == b["id"]), "")
    info = hub.call(p, "/api/info", timeout=8)
    if info.get("product") != "Hopwatch Probe":
        raise ValueError("that address does not answer like a Hopwatch Probe")
    cfg = hub.call(p, "/api/config", timeout=8)
    return {"site": info["site"], "version": info["version"], "targets": len(cfg["targets"])}


# -------------------------------------------------------------------- probe settings: compare, copy, back up
# what can be copied from one probe to the others; the site name and the security block never are
SECTIONS = {"targets": ["targets", "roles"], "alerts": ["ping", "alerts"], "auto": ["auto_mtr"],
            "schedules": ["schedules"], "mtr": ["mtr", "tcp_check"], "retention": ["retention"]}


def _probe_cfg(p):
    info = hub.call(p, "/api/info", timeout=8)
    cfg = hub.call(p, "/api/config", timeout=10)
    cfg.pop("security", None)
    return {"version": info.get("version"), "site": info.get("site"), "config": cfg}


def api_probe_settings(h, q, _):
    ps = probes(h)
    res = hub.each(ps, _probe_cfg)
    return {"sections": SECTIONS, "profile": h.app.cfg.get()["profile"], "profile_sections": _profile_sections(),
            "probes": [{"id": p["id"], "name": p["name"], **res.get(p["id"], {"error": "no answer"})} for p in ps]}


def _profile_sections():
    return [s_ for s_, keys in SECTIONS.items() if all(k in config.PROFILE_KEYS for k in keys)]


def api_profile_get(h, q, _):
    """The shared probe settings kept in the hub, and how every value may be set (from the probe's rules)."""
    pc = config.probe_rules()
    fields = {}
    if pc:
        for k in config.PROFILE_KEYS:
            for sub, dv in pc.DEFAULTS.get(k, {}).items():
                f = {"default": dv}
                if (k, sub) in pc.LIMITS:
                    typ, lo, hi = pc.LIMITS[(k, sub)]
                    f.update(type="int" if typ is int else "float", min=lo, max=hi)
                elif (k, sub) in pc.BOOLS:
                    f["type"] = "bool"
                elif (k, sub) in pc.CHOICES:
                    f.update(type="choice", choices=list(pc.CHOICES[(k, sub)]))
                else:
                    f["type"] = "text"
                fields[f"{k}.{sub}"] = f
    return {"profile": h.app.cfg.get()["profile"], "keys": list(config.PROFILE_KEYS), "fields": fields,
            "sections": {s_: SECTIONS[s_] for s_ in _profile_sections()}}


def api_profile_put(h, q, _):
    """Save the shared settings: {"profile": {...}}, or {"from": probe id} to start from a probe's values."""
    b = h._body()
    if b.get("from"):
        src = by_id(h, b["from"])
        cfg = hub.call(src, "/api/config", timeout=10)
        prof = {k: cfg[k] for k in config.PROFILE_KEYS if isinstance(cfg.get(k), dict)}
    else:
        prof = b.get("profile") or {}
    out = h.app.cfg.set_profile(prof)
    log.info("shared probe settings saved (%s)", ", ".join(out) or "empty")
    return {"profile": out}


def api_probe_settings_apply(h, q, _):
    """Copy the chosen sections from one probe to others. Each probe checks the result itself (its
    own validation), so a probe that would end up with bad settings keeps the ones it has."""
    b = h._body()
    secs = [x for x in (b.get("sections") or []) if x in SECTIONS]
    if not secs:
        raise ValueError("pick at least one part to copy")
    ps = {p["id"]: p for p in probes(h)}
    if b.get("source") == "hub":                    # the shared settings kept in the hub
        source = h.app.cfg.get()["profile"]
        secs = [s_ for s_ in secs if all(k in source for k in SECTIONS[s_])]
        if not secs:
            raise ValueError("the hub keeps no shared settings for these parts yet")
        src = {"id": "hub", "name": "the hub"}
    else:
        src = ps.get(b.get("source"))
        if not src:
            raise ValueError("pick the probe to copy from")
        source = hub.call(src, "/api/config", timeout=10)
    dst = [ps[x] for x in (b.get("to") or []) if x in ps and x != src["id"]]
    if not dst:
        raise ValueError("pick at least one probe to copy to")
    keys = [k for s_ in secs for k in SECTIONS[s_]]

    def put(p):
        cfg = hub.call(p, "/api/config", timeout=10)
        cfg.pop("security", None)          # the probe keeps its own password, tokens and access settings
        for k in keys:
            if k in source:
                cfg[k] = json.loads(json.dumps(source[k]))
        hub.call(p, "/api/config", cfg, method="PUT", timeout=20)
        return {"ok": True}
    res = hub.each(dst, put)
    h.app.cache.d.clear()
    log.info("probe settings %s copied from %s to %s", ",".join(secs), src["name"], ",".join(p["name"] for p in dst))
    return {"results": [{"id": p["id"], "name": p["name"], **res.get(p["id"], {"error": "no answer"})} for p in dst]}


def api_backup(h, q, _):
    """One JSON file: the hub settings and every probe's settings, without passwords and tokens."""
    c = h.app.cfg.get()
    c.pop("security", None)
    for p in c["probes"]:
        p.pop("token", None)
    ps = probes(h)
    res = hub.each(ps, _probe_cfg)
    out = {"product": "Hopwatch backup", "version": VERSION, "created": iso(time.time()), "hub": c,
           "probes": [{"name": p["name"], "url": p["url"], **res.get(p["id"], {"error": "no answer"})} for p in ps]}
    h._send(200, json.dumps(out, indent=1).encode(), "application/json",
            {"Content-Disposition": f'attachment; filename="hopwatch-backup-{time.strftime("%Y%m%d-%H%M", time.gmtime())}Z.json"'})


def api_cross(h, q, _):
    """What cross-site MTR did lately (newest first)."""
    return {"log": list(h.app.cross.log), "config": h.app.cfg.get()["cross"]}


ROUTES = {
    ("GET", "/api/info"): (api_info, "public"),
    ("GET", "/api/live"): (api_live, "view"),
    ("GET", "/api/correlate"): (api_correlate, "view"),
    ("GET", "/api/overview"): (api_overview, "view"),
    ("GET", "/api/series"): (api_series, "view"),
    ("GET", "/api/mtr"): (api_mtr_list, "view"),
    ("GET", "/api/run"): (api_run, "view"),
    ("GET", "/api/run/file"): (api_run_file, "view"),
    ("POST", "/api/mtr"): (api_mtr_start, "admin"),
    ("GET", "/api/evidence"): (api_evidence, "view"),
    ("GET", "/api/config"): (api_config_get, "admin"),
    ("PUT", "/api/config"): (api_config_put, "admin"),
    ("POST", "/api/probes/test"): (api_probe_test, "admin"),
    ("GET", "/api/cross"): (api_cross, "view"),
    ("GET", "/api/probe-settings"): (api_probe_settings, "admin"),
    ("POST", "/api/probe-settings/apply"): (api_probe_settings_apply, "admin"),
    ("GET", "/api/profile"): (api_profile_get, "admin"),
    ("PUT", "/api/profile"): (api_profile_put, "admin"),
    ("GET", "/api/backup"): (api_backup, "admin"),
}
ROUTES.update(httpbase.COMMON_ROUTES)
Handler.routes = ROUTES


def serve(app, port, bind=""):
    httpbase.serve(Handler, app, port, bind)
