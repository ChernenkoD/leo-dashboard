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
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright

from scrape import BASE, STORAGE_STATE, auto_login, is_logged_out
import kurztext_parser

DATA_FILE = "../data.json"
OUT_FILE = "../asbest.json"
SCAN_FILE = "../positionen_scan.json"   # Positionen aller übrigen aktiven Projekte (Cache)
SCAN_MAX_AGE = timedelta(days=3)
SCAN_MAX_NEW = 70                       # je Lauf höchstens so viele PDFs nachladen
ASB_KAT = {"Probenahme", "Asbest Boden (Floor-Flex + Kleber)", "Spachtelmasse / Kleber", "Asbest sonstiges"}
OPEN_ST = {"angenommen", "beauftragt", "offen", "neu", "Nachtrag", "in Prüfung", None}


def asbest_pos(pos):
    return [p for p in pos or [] if p.get("aktiv") and ("asbest" in (p.get("text") or "").lower()
            or p.get("kategorie") in ("Probenahme", "Asbest Boden (Floor-Flex + Kleber)", "Spachtelmasse / Kleber"))]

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


RE_PDF_HREF = re.compile(r'href="([^"]*gen_pdf\.php[^"]*)"((?:(?!</a>).){0,600})', re.S)
POS_MAX_AGE = timedelta(hours=20)


def kurztext_url(context, page, leo_url, raw):
    """Ссылка на PDF «Kurztexte mit Preisen» (меню «PDF erzeugen»)."""
    for href, inner in RE_PDF_HREF.findall(raw):
        if "Kurztexte mit Preisen" in htmlmod.unescape(inner):
            href = htmlmod.unescape(href)
            return href if href.startswith("http") else f"{BASE}/{href.lstrip('/')}"
    # запасной путь: отрендерить страницу
    page.goto(leo_url)
    page.wait_for_load_state("networkidle", timeout=25000)
    href = page.evaluate("""() => {
        const el = Array.from(document.querySelectorAll('div.item-text, a, span'))
          .find(e => e.textContent.trim() === 'Kurztexte mit Preisen');
        const a = el ? el.closest('a') : null;
        return a ? a.getAttribute('href') : null;
    }""")
    if href:
        return href if href.startswith("http") else f"{BASE}/{href.lstrip('/')}"
    return None


RE_AUFTRAG = re.compile(r"(?m)^\s*(?:Projekt\s+|Auftrag:\s*)([A-ZÄÖÜ]{2,5}-\d+)")


def fetch_positionen(context, page, leo_url, raw, lws):
    """PDF laden und prüfen, dass es wirklich zu diesem Auftrag gehört (LEO vertauscht sie gelegentlich)."""
    err = None
    for versuch in range(2):
        if versuch:
            raw = context.request.get(leo_url, timeout=20000).text()
        pos, err = _fetch_positionen(context, page, leo_url, raw, lws)
        if pos is not None:
            return pos, None
    print(f"  {lws}: {err}", file=sys.stderr)
    return None, err


def _fetch_positionen(context, page, leo_url, raw, lws):
    url = kurztext_url(context, page, leo_url, raw)
    if not url:
        return None, "kein PDF-Link"
    r = context.request.get(url, timeout=60000)
    data = r.body()
    if r.status != 200 or not data.startswith(b"%PDF-"):
        return None, f"kein PDF (status {r.status})"
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(data)
        tmp = f.name
    try:
        text = subprocess.run(["pdftotext", "-layout", tmp, "-"], capture_output=True,
                              text=True, timeout=60).stdout
    finally:
        os.unlink(tmp)
    m = RE_AUFTRAG.search(text)
    if not m:
        return None, "Auftragsnummer im PDF nicht gefunden"
    if m.group(1) != lws:
        return None, f"PDF gehört zu {m.group(1)}"
    res = kurztext_parser.parse(text)
    keep = ("nr", "code", "freitext", "firma", "menge", "einheit", "ep", "gp", "status",
            "text", "bereich", "gewerk", "kategorie", "unser", "aktiv")
    pos = [{k: p.get(k) for k in keep} for p in res["positionen"]]
    return pos, None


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

    scan = load_json(SCAN_FILE, {})
    n_scan = 0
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
        n_pos = 0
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
            quelle = "termin"
            if not asb and not asb_offen and (lws not in items or items[lws].get("quelle") == "positionen"):
                # kein Asbest-Termin: Positionen prüfen (Asbest nur als Position, z. B. Fensterbänke, Kleber)
                sc = scan.get(lws) or {}
                fresh = False
                try:
                    fresh = bool(sc.get("geprueft")) and datetime.fromisoformat(sc.get("at", "")) > datetime.now(timezone.utc) - SCAN_MAX_AGE
                except Exception:
                    pass
                if not fresh and n_scan < SCAN_MAX_NEW:
                    try:
                        pos, err = fetch_positionen(context, page, pr["leo_url"], raw, lws)
                        if pos is not None:
                            sc = {"at": stamp, "pos": pos, "geprueft": True}
                            scan[lws] = sc
                        n_scan += 1
                    except Exception as e:
                        print(f"  {lws}: Positionen-Scan {e}", file=sys.stderr)
                ap = asbest_pos(sc.get("pos"))
                if not ap:
                    items.pop(lws, None) if lws in items and items[lws].get("quelle") == "positionen" else None
                    continue
                quelle = "positionen"
                asb_offen = ["Asbest (Position)"] if any(p.get("status") in OPEN_ST for p in ap) else []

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
                "quelle": quelle,
                "in_leo_active": True,
                "last_seen": stamp,
            })
            items[lws] = it

            if quelle == "positionen":
                it["positionen"] = scan[lws]["pos"]
                it["positionen_at"] = scan[lws]["at"]
                continue
            # Positionen mit Preisen — höchstens einmal pro ~20 h je Objekt
            last = it.get("positionen_at")
            stale = True
            if last and it.get("positionen_geprueft") and not any(p.get("status") is None for p in it.get("positionen") or []):
                try:
                    stale = datetime.fromisoformat(last) < datetime.now(timezone.utc) - POS_MAX_AGE
                except Exception:
                    stale = True
            if stale:
                try:
                    pos, err = fetch_positionen(context, page, pr["leo_url"], raw, lws)
                    if pos is not None:
                        it["positionen"] = pos
                        it["positionen_at"] = stamp
                        it["positionen_err"] = None
                        it["positionen_geprueft"] = True
                        n_pos += 1
                    else:
                        it["positionen_err"] = err
                except Exception as e:
                    it["positionen_err"] = str(e)[:150]

        browser.close()

    for lws, it in items.items():
        if lws not in active_lws:
            it["in_leo_active"] = False

    out = {"updatedAt": stamp, "checked": ok, "failed": fail, "items": items}
    if ok == 0:
        print("Ни одной карточки не прочитано — asbest.json не перезаписываю", file=sys.stderr)
        sys.exit(1)
    with open(SCAN_FILE, "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in scan.items() if k in active_lws}, f, ensure_ascii=False)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    n_open = sum(1 for i in items.values() if i.get("in_leo_active") and i.get("asbest_offen"))
    n_err = sum(1 for i in items.values() if i.get("positionen_err"))
    print(f"Готово: прочитано {ok}, ошибок {fail}, асбест-объектов {len(items)}, открыт асбест {n_open}, "
          f"позиции обновлены {n_pos}, без позиций {n_err}, скан позиций {n_scan}/{len(scan)}, "
          f"асбест только в позициях {sum(1 for i in items.values() if i.get('quelle') == 'positionen')}")


if __name__ == "__main__":
    main()
