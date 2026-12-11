"""
Асбест-сборщик для Asbest-CRM.

Берёт активные проекты из ../data.json (их собирает scrape.py), заходит в LEO
(LEO_USER / LEO_PASS из GitHub Secrets, как scrape.py) и по каждому проекту
читает HTML карточки (без рендера JS — быстро) и вытаскивает:
  - все Termine вида «<Gewerk> (i)» с датой (Asbest, Probenahme и т.д.)
  - открыт ли асбест в LEO (на карточке есть «Asbest (i) abschließen»)

Пишет ../asbest.json. Старые записи не удаляются: если проект ушёл из активных,
запись остаётся с in_leo_active=false — история нужна CRM.

LEO только читаем. Никаких кликов, форм и POST.
"""

import html as htmlmod
import json
import os
import re
import sys
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright

from scrape import BASE, STORAGE_STATE, auto_login, is_logged_out

DATA_FILE = "../data.json"
OUT_FILE = "../asbest.json"

RE_TERMIN = re.compile(r"<td[^>]*>\s*([^<]{2,60}?)\s*\(i\)\s*</td>\s*<td[^>]*>([^<]*)</td>", re.I)
RE_ABSCHL = re.compile(r"([A-Za-zÄÖÜäöüß/\- ]{2,40}?)\s*\(i\)\s*abschlie(?:ß|ss)en", re.I)
RE_DATE = re.compile(r"\d{2}\.\d{2}\.\d{4}")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def parse_project_html(raw):
    text = htmlmod.unescape(raw)
    termine = []
    for name, val in RE_TERMIN.findall(text):
        name = re.sub(r"\s+", " ", name).strip()
        val = re.sub(r"\s+", " ", val).strip()
        termine.append({"gewerk": name, "wert": val})
    offen = sorted({re.sub(r"\s+", " ", m).strip() for m in RE_ABSCHL.findall(text)})
    return termine, offen


def is_asbest(name):
    n = name.lower()
    return "asbest" in n or "probenahme" in n or "schadstoff" in n


def main():
    data = load_json(DATA_FILE, {})
    projects = [p for p in data.get("projects", [])
                if not p.get("abgeschlossen") and not p.get("is_ghost") and p.get("leo_url")]
    print(f"Активных проектов с карточкой: {len(projects)}")
    if not projects:
        print("Нет проектов в data.json — выходим, asbest.json не трогаем")
        return

    prev = load_json(OUT_FILE, {})
    items = prev.get("items", {})
    stamp = now_iso()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        kw = {"storage_state": STORAGE_STATE} if os.path.exists(STORAGE_STATE) else {}
        context = browser.new_context(**kw)
        page = context.new_page()
        page.goto(f"{BASE}/index.php")
        page.wait_for_load_state("domcontentloaded", timeout=20000)
        if is_logged_out(page):
            auto_login(page)

        ok = fail = 0
        debug_done = False
        active_lws = set()
        for pr in projects:
            lws = pr["lws"]
            try:
                r = context.request.get(pr["leo_url"], timeout=20000)
                raw = r.text()
            except Exception as e:
                print(f"  {lws}: ошибка {e}", file=sys.stderr)
                fail += 1
                continue
            if 'name="pw"' in raw or "login.php" in r.url:
                print(f"  {lws}: похоже, сессия слетела", file=sys.stderr)
                fail += 1
                continue
            ok += 1
            active_lws.add(lws)
            termine, offen = parse_project_html(raw)

            if not debug_done and termine:
                print(f"  DEBUG {lws}: termine={termine[:12]} offen={offen}")
                debug_done = True

            asb = [t for t in termine if is_asbest(t["gewerk"])]
            asb_offen = [o for o in offen if is_asbest(o)]
            if not asb and not asb_offen and lws not in items:
                continue

            it = items.get(lws, {"lws": lws, "first_seen": stamp})
            date = None
            for t in asb:
                if t["gewerk"].lower().startswith("asbest"):
                    m = RE_DATE.findall(t["wert"])
                    if m:
                        date = m[0]
            it.update({
                "address": pr.get("address"),
                "lage": pr.get("lage"),
                "bauleiter": pr.get("bauleiter"),
                "start": pr.get("start"),
                "ende": pr.get("ende"),
                "status": pr.get("status"),
                "baustopp": pr.get("baustopp"),
                "leo_url": pr.get("leo_url"),
                "termine": asb,
                "asbest_termin": date,
                "offen_in_leo": asb_offen,
                "asbest_offen": any(o.lower().startswith("asbest") for o in asb_offen),
                "in_leo_active": True,
                "last_seen": stamp,
            })
            items[lws] = it

        browser.close()

    for lws, it in items.items():
        if lws not in active_lws:
            it["in_leo_active"] = False

    out = {"updatedAt": stamp, "checked": ok, "failed": fail, "items": items}
    if ok == 0:
        print("Ни одной карточки не прочитано — asbest.json не перезаписываю", file=sys.stderr)
        sys.exit(1)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    n_open = sum(1 for i in items.values() if i.get("in_leo_active") and i.get("asbest_offen"))
    print(f"Готово: прочитано {ok}, ошибок {fail}, асбест-объектов {len(items)}, открыт асбест {n_open}")


if __name__ == "__main__":
    main()
