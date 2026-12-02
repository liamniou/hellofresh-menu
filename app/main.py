"""HelloFresh menu -> Russian static site.

Daily: log in (Camoufox), fetch the personalised menu for the configured weeks,
keep only the dishes selected in the box, fetch their full recipe details,
translate to Russian (cached), write JSON for the static frontend in SITE_DIR. Serves SITE_DIR over HTTP.
"""
import datetime as dt
import functools
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

from hf import HelloFresh
from translate import Translator

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

TZ = ZoneInfo(os.getenv("TZ", "Europe/Stockholm"))
SITE_DIR = os.getenv("SITE_DIR", "/site")
STATE_DIR = os.getenv("STATE_DIR", "/state")
PORT = int(os.getenv("PORT", "8080"))
RUN_AT = os.getenv("RUN_AT", "06:00")
WEEK_OFFSETS = [int(x) for x in os.getenv("WEEK_OFFSETS", "0,1").split(",") if x.strip()]
SUBSCRIPTION_ID = os.getenv("HF_SUBSCRIPTION_ID") or None
RECIPE_TTL_H = float(os.getenv("RECIPE_CACHE_HOURS", "72"))

UNITS = {
    "g": "г", "kg": "кг", "ml": "мл", "l": "л", "dl": "дл", "st": "шт.", "msk": "ст. л.",
    "tsk": "ч. л.", "krm": "щепотка", "förp": "уп.", "förpackning": "уп.", "påse": "пакет",
    "burk": "банка", "kruka": "горшок", "knippe": "пучок", "klyfta": "зубчик", "klyftor": "зубчика",
    "skiva": "ломтик", "skivor": "ломтика", "nypa": "щепотка", "efter smak": "по вкусу",
}
MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]


def iso_week(d):
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_label(week):
    y, w = week.split("-W")
    mon = dt.date.fromisocalendar(int(y), int(w), 1)
    sun = mon + dt.timedelta(days=6)
    return f"{mon.day} {MONTHS[mon.month - 1]} – {sun.day} {MONTHS[sun.month - 1]}"


def target_weeks():
    today = dt.datetime.now(TZ).date()
    return [iso_week(today + dt.timedelta(weeks=o)) for o in WEEK_OFFSETS]


def minutes(iso):
    if not iso:
        return None
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso)
    if not m:
        return None
    total = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    return total or None


def img_path(v):
    """Normalise HelloFresh image URLs to an S3 path usable with img.hellofresh.com resizing."""
    if not v:
        return None
    if v.startswith("/"):
        return v
    for marker in ("/hellofresh_s3", "/recipes", "cloudfront.net/0,0", "cloudfront.net/200,200"):
        if marker in v:
            return v.split(marker, 1)[1]
    return v


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def fetch_details(hf, ids):
    cache_dir = os.path.join(STATE_DIR, "recipes")
    os.makedirs(cache_dir, exist_ok=True)

    def one(rid):
        path = os.path.join(cache_dir, f"{rid}.json")
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < RECIPE_TTL_H * 3600:
            return rid, load_json(path)
        try:
            d = hf.recipe(rid)
            save_json(path, d)
            return rid, d
        except Exception as e:
            log.warning("recipe %s: %s", rid, e)
            return rid, load_json(path)  # stale cache beats nothing

    with ThreadPoolExecutor(8) as ex:
        return {rid: d for rid, d in ex.map(one, ids) if d}


def only_selected(menu):
    """Drop everything that isn't in the box: unselected meals, their add-ons and modularity."""
    meals = [m for m in menu["meals"] if (m.get("selection") or {}).get("quantity")]
    sel = {m["index"] for m in meals}
    modularity = [mod for mod in menu.get("modularity") or []
                  if mod["defaultCourseIndex"] in sel or any(v["index"] in sel for v in mod.get("variations") or [])]
    wanted = {a["index"] for mod in modularity for a in mod.get("addOns") or []}
    groups = [{**g, "addOns": [a for a in g["addOns"]
                               if a["index"] in wanted or (a.get("selection") or {}).get("quantity")]}
              for g in menu["addOns"]["groups"]]
    return {**menu, "meals": meals, "modularity": modularity, "addOns": {**menu["addOns"], "groups": groups}}


def collect_menus(hf):
    hf.login()
    sub = hf.subscription(SUBSCRIPTION_ID)
    out = []
    for week in target_weeks():
        dd = hf.delivery_date(sub["id"], week) or {}
        status = (dd.get("status") or "").upper()
        product = dd.get("product") or {}
        specs = product.get("specs") or sub["productType"]["specs"]
        info = {"week": week, "servings": specs["size"], "delivery": dd, "status": status,
                "product": product.get("productName") or sub["productType"].get("productName")}
        if status == "PAUSED":
            out.append({**info, "skipped": True, "menu": None})
            continue
        opt = dd.get("deliveryOption")
        try:
            menu = hf.my_menu(sub, week, sku=product.get("handle"), servings=specs["size"],
                              delivery_option=opt.get("handle") if isinstance(opt, dict) else None)
        except Exception as e:
            log.error("menu %s failed: %s", week, e)
            continue
        out.append({**info, "skipped": False, "preselected": bool(menu.get("mealsPreselected")),
                    "menu": only_selected(menu)})
    return out


def addon_price(a, servings):
    for q in a.get("quantityOptions") or []:
        if q.get("people") == servings and q.get("unitAmount") is not None:
            return q["unitAmount"]
    pc = a.get("priceCatalog") or {}
    return pc.get("basePrice")


def build(hf, tr):
    fetched = collect_menus(hf)
    if not fetched:
        raise RuntimeError("no menus fetched")
    menus = [w for w in fetched if not w["skipped"]]
    ids = sorted({m["recipe"]["id"] for w in menus for m in w["menu"]["meals"]})
    details = fetch_details(hf, ids)
    log.info("recipe details: %d/%d", len(details), len(ids))

    # Short terms go through the shared glossary.
    terms = set()
    for d in details.values():
        terms.update(i["name"] for i in d.get("ingredients") or [])
        terms.update(a["name"] for a in d.get("allergens") or [])
        terms.update(u["name"] for u in d.get("utensils") or [])
        terms.update(n["name"] for n in d.get("nutrition") or [])
        terms.update(c["name"] for c in d.get("cuisines") or [])
        terms.update(t["name"] for t in d.get("tags") or [] if t.get("displayLabel"))
        if d.get("label"):
            terms.add(d["label"].get("text"))
        for y in d.get("yields") or []:
            terms.update(i.get("unit") for i in y.get("ingredients") or [] if i.get("unit") not in UNITS)
    for w in menus:
        for m in w["menu"]["meals"]:
            r = m.get("recipe") or {}
            terms.update(t["name"] for t in r.get("tags") or [] if t.get("displayLabel"))
            if r.get("label"):
                terms.add(r["label"].get("text"))
        for g in w["menu"]["addOns"]["groups"]:
            for a in g["addOns"]:
                terms.add(a["recipe"].get("name"))
        for mod in w["menu"].get("modularity") or []:
            terms.update(a.get("title") for a in mod.get("addOns") or [])
            terms.update(v.get("title") for v in mod.get("variations") or [])
            terms.add(mod.get("variationsHeadline"))
    tr.terms(terms)

    order = list(details)
    sources = [{"name": details[i]["name"], "headline": details[i].get("headline") or "",
                "description": details[i].get("description") or "",
                "steps": [s.get("instructions") or "" for s in details[i].get("steps") or []]}
               for i in order]
    translated = dict(zip(order, tr.recipes(sources)))
    missing = sum(1 for v in translated.values() if v is None)
    log.info("recipes translated: %d/%d (LLM calls this run: %d)", len(order) - missing, len(order), tr.calls)

    # Mark ingredient mentions in the Russian steps so the page can show amounts inline.
    todo = [i for i in order if translated.get(i)]
    jobs = [([f"{tr.term(meta['name'])} ({meta['name'].strip()})" for meta, _ in ingredient_rows(details[i])],
             translated[i]["steps"]) for i in todo]
    annotated = {i: a for i, a in zip(todo, tr.annotate_many(jobs)) if a}
    log.info("steps annotated: %d/%d", len(annotated), len(todo))

    data_dir = os.path.join(SITE_DIR, "data")
    for w in fetched:
        path = os.path.join(data_dir, f"{w['week']}.json")
        if w["skipped"]:
            # An explicit skip replaces whatever was saved (those were only HelloFresh's default picks).
            save_json(path, week_header(w) | {"skipped": True, "meals": [], "myAddons": []})
            continue
        data = render_week(w, details, translated, annotated, tr)
        old = load_json(path) or {}
        # Weeks are archived forever: never replace a saved real box with an empty or default one.
        if old.get("meals") and not old.get("preselected") and not old.get("skipped") \
                and (not data["meals"] or data["preselected"]):
            log.warning("%s: got %s, keeping saved box", w["week"],
                        "default picks" if data["meals"] else "no meals")
            continue
        save_json(path, data)
    write_index()
    degraded = len(fetched) < len(target_weeks())
    return missing, degraded


def write_index():
    data_dir = os.path.join(SITE_DIR, "data")
    weeks_index = []
    for f in sorted(os.listdir(data_dir)):
        if not re.fullmatch(r"\d{4}-W\d{2}\.json", f):
            continue
        d = load_json(os.path.join(data_dir, f)) or {}
        weeks_index.append({"week": f[:-5], "label": week_label(f[:-5]), "count": len(d.get("meals") or []),
                            "delivery": (d.get("delivery") or {}).get("date"),
                            "skipped": bool(d.get("skipped")), "preselected": bool(d.get("preselected"))})
    save_json(os.path.join(data_dir, "weeks.json"),
              {"weeks": weeks_index, "current": iso_week(dt.datetime.now(TZ).date()),
               "generated": dt.datetime.now(TZ).isoformat(timespec="seconds")})


def ingredient_rows(d):
    """(ingredient meta, {servings: [amount, unit]}) in display order; indexes are used by step markers."""
    amounts = {}
    for y in d.get("yields") or []:
        for i in y.get("ingredients") or []:
            amounts.setdefault(i["id"], {})[str(y["yields"])] = [i.get("amount"), i.get("unit")]
    return [(meta, amounts[meta["id"]]) for meta in d.get("ingredients") or [] if meta["id"] in amounts]


def render_week(w, details, translated, annotated, tr):
    menu, servings = w["menu"], w["servings"]
    t = tr.term
    addons = {a["index"]: a for g in menu["addOns"]["groups"] for a in g["addOns"]}
    modularity = {m["defaultCourseIndex"]: m for m in menu.get("modularity") or []}
    selected = {x["index"] for x in menu["meals"]}
    variation_parent = {v["index"]: m["defaultCourseIndex"]
                        for m in modularity.values() for v in m.get("variations") or []}

    meals = []
    for m in menu["meals"]:
        d = details.get(m["recipe"]["id"])
        if not d:
            continue
        ru = translated.get(d["id"]) or {}
        mr = m.get("recipe") or {}
        nutrition = {n.get("name"): n for n in d.get("nutrition") or []}
        kcal = next((n["amount"] for n in d.get("nutrition") or [] if n.get("unit") == "kcal"), None)
        protein = (nutrition.get("Protein") or {}).get("amount")
        label = mr.get("label") or d.get("label")
        tags = [x["name"] for x in (mr.get("tags") or d.get("tags") or []) if x.get("displayLabel")]

        ingredients = [{
            "n": t(meta["name"]), "sv": meta["name"], "img": img_path(meta.get("imagePath")),
            "ship": bool(meta.get("shipped")),
            "a": {k: [v[0], UNITS.get(v[1], t(v[1])) if v[1] else ""] for k, v in amts.items()},
        } for meta, amts in ingredient_rows(d)]

        contains, traces = [], []
        for a in d.get("allergens") or []:
            lst = traces if a.get("tracesOf") else contains
            name = t(a["name"])
            if name not in lst and name not in contains:
                lst.append(name)

        steps_src = d.get("steps") or []
        steps_ru = annotated.get(d["id"]) or ru.get("steps") or [s.get("instructions") or "" for s in steps_src]
        steps = [{"t": steps_ru[i] if i < len(steps_ru) else s.get("instructions"),
                  "img": img_path((s.get("images") or [{}])[0].get("path"))}
                 for i, s in enumerate(steps_src)]

        mod = modularity.get(m["index"]) or {}
        meal_addons = []
        for a in mod.get("addOns") or []:
            full = addons.get(a["index"]) or {}
            rec = full.get("recipe") or {}
            meal_addons.append({"n": t(rec.get("name") or a.get("title")), "sv": rec.get("name") or a.get("title"),
                                "img": img_path(rec.get("imagePath") or rec.get("image")),
                                "p": addon_price(full, servings)})
        variations = [{"i": v["index"], "n": t(v.get("title"))} for v in mod.get("variations") or []
                      if v["index"] in selected]

        charge = m.get("charge") or {}
        meals.append({
            "i": m["index"], "id": d["id"],
            "sel": (m.get("selection") or {}).get("quantity") or 0,
            "parent": variation_parent.get(m["index"]),
            "soldOut": bool(m.get("isSoldOut")),
            "n": ru.get("name") or d["name"], "h": ru.get("headline") or d.get("headline"),
            "desc": ru.get("description") or d.get("description"),
            "sv": {"n": d["name"], "h": d.get("headline")},
            "tr": bool(ru),
            "img": img_path(d.get("imagePath") or mr.get("image")),
            "time": max(minutes(d.get("totalTime")) or 0, minutes(d.get("prepTime")) or 0) or None,
            "diff": d.get("difficulty"), "kcal": kcal, "prot": protein,
            "label": {"t": t(label["text"]), "bg": label.get("backgroundColor"), "fg": label.get("foregroundColor")}
            if label and label.get("displayLabel") and label.get("text") else None,
            "tags": [t(x) for x in tags],
            "cuisines": [t(c["name"]) for c in d.get("cuisines") or []],
            "charge": charge.get("unitAmount"),
            "ingr": ingredients,
            "utensils": [t(u["name"]) for u in d.get("utensils") or []],
            "nutr": [{"n": t(n["name"]), "a": n.get("amount"), "u": n.get("unit")} for n in d.get("nutrition") or []],
            "allergens": contains, "traces": traces,
            "steps": steps, "addons": meal_addons,
            "varTitle": t(mod.get("variationsHeadline")) if variations else None, "vars": variations,
            "url": d.get("websiteUrl"),
        })

    my_addons = []
    for a in addons.values():
        q = (a.get("selection") or {}).get("quantity")
        if q:
            rec = a.get("recipe") or {}
            my_addons.append({"n": t(rec.get("name")), "sv": rec.get("name"), "q": q,
                              "img": img_path(rec.get("imagePath") or rec.get("image"))})

    return week_header(w) | {"preselected": w.get("preselected", False), "myAddons": my_addons, "meals": meals}


def week_header(w):
    delivery = w.get("delivery") or {}
    return {
        "week": w["week"], "label": week_label(w["week"]), "servings": w["servings"],
        "product": w.get("product"),
        "delivery": {"date": delivery.get("deliveryDate"), "cutoff": delivery.get("cutoffDate"),
                     "status": delivery.get("status")} if delivery else None,
        "generated": dt.datetime.now(TZ).isoformat(timespec="seconds"),
    }


def run_once():
    started = time.time()
    status = load_json(os.path.join(SITE_DIR, "status.json"), {}) or {}
    try:
        hf = HelloFresh(os.getenv("HF_USERNAME"), os.getenv("HF_PASSWORD"))
        tr = Translator(STATE_DIR, os.getenv("LLM_BASE_URL", "http://192.168.0.237:4141/v1"),
                        os.getenv("LLM_MODEL", "gemini-3.8-flash"), os.getenv("LLM_API_KEY"),
                        int(os.getenv("LLM_CONCURRENCY", "4")))
        missing, degraded = build(hf, tr)
        status.update({"ok": True, "lastSuccess": dt.datetime.now(TZ).isoformat(timespec="seconds"),
                       "weeks": target_weeks(), "untranslated": missing, "degraded": degraded, "error": None})
        log.info("run finished in %.0fs (untranslated=%d, degraded=%s)", time.time() - started, missing, degraded)
        return missing == 0 and not degraded
    except Exception as e:
        log.exception("run failed")
        status.update({"ok": False, "error": str(e)})
        return False
    finally:
        status["lastRun"] = dt.datetime.now(TZ).isoformat(timespec="seconds")
        save_json(os.path.join(SITE_DIR, "status.json"), status)


def install_static():
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    for f in os.listdir(src):
        shutil.copy(os.path.join(src, f), os.path.join(SITE_DIR, f))


def serve():
    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def end_headers(self):
            if self.path.split("?")[0].endswith((".json", ".html", "/")):
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), functools.partial(Handler, directory=SITE_DIR))
    log.info("serving %s on :%d", SITE_DIR, PORT)
    httpd.serve_forever()


def seconds_until(hhmm):
    now = dt.datetime.now(TZ)
    h, m = map(int, hhmm.split(":"))
    nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= now:
        nxt += dt.timedelta(days=1)
    return (nxt - now).total_seconds()


def needs_run():
    st = load_json(os.path.join(SITE_DIR, "status.json"), {}) or {}
    if not st.get("lastSuccess") or st.get("weeks") != target_weeks() or st.get("untranslated") or st.get("degraded"):
        return True
    age = dt.datetime.now(TZ) - dt.datetime.fromisoformat(st["lastSuccess"])
    return age > dt.timedelta(hours=23)


def main():
    os.makedirs(os.path.join(SITE_DIR, "data"), exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    install_static()
    if "--once" in sys.argv:
        sys.exit(0 if run_once() else 1)
    threading.Thread(target=serve, daemon=True).start()
    if needs_run():
        ok = run_once()
    else:
        ok = True
        log.info("output is fresh, waiting for %s", RUN_AT)
    while True:
        wait = seconds_until(RUN_AT) if ok else min(3600, seconds_until(RUN_AT))
        log.info("next run in %.1f h", wait / 3600)
        time.sleep(wait)
        ok = run_once()


if __name__ == "__main__":
    main()
