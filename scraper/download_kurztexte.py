"""
Скачивает для каждого LWS из списка PDF «Kurztexte mit Preisen»
(меню PDF erzeugen на карточке проекта → php/gen_pdf.php)
и раскладывает по папкам LEO-Projects/PDF-SRM <Stadt>/.

Только чтение портала: навигация + выгрузка PDF, ничего не нажимаем.
Прогресс пишется в download_state.json — скрипт можно перезапускать.
"""
import json
import os
import re
import sys
import time
from playwright.sync_api import sync_playwright

BASE = "https://leo-pro.de"
OUT_ROOT = "/Users/dmitriichernenko/Desktop/LK Работа/04_LEO_и_бот/LEO-Projects"
STATE_FILE = "/tmp/download_state.json"
MENU_LABEL = "Kurztexte mit Preisen"


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def city_from_text(text):
    """Из текста карточки достаём город: строка вида 'Straße 12, 26603 Aurich'."""
    for line in text.split("\n"):
        m = re.search(r",\s*\d{4,5}\s+([A-ZÄÖÜ][^,\n]{2,40})$", line.strip())
        if m:
            return re.sub(r"\s+", " ", m.group(1)).strip()
    return None


def resolve_url(page, lws, url_map):
    """URL карточки проекта: из кэша, иначе через глобальный поиск."""
    if lws in url_map:
        return url_map[lws]
    try:
        page.goto(f"{BASE}/index.php")
        page.wait_for_load_state("networkidle", timeout=20000)
        box = page.locator("input[name='search_input']").first
        if box.count() == 0:
            return None
        box.fill(lws)
        page.keyboard.press("Enter")
        page.wait_for_load_state("networkidle", timeout=20000)
        page.wait_for_timeout(700)
        href = page.evaluate(
            """(lws) => {
                const a = Array.from(document.querySelectorAll('a'))
                    .find(x => x.textContent.includes(lws) && (x.getAttribute('href')||'').includes('index.php?q='));
                return a ? a.getAttribute('href') : null;
            }""", lws)
        if href:
            return href if href.startswith("http") else f"{BASE}/{href.lstrip('/')}"
    except Exception:
        pass
    return None


def main():
    lws_list = load_json("/tmp/lws_list.json", [])
    url_map = load_json(os.path.join(os.path.dirname(__file__), "..", "project_urls.json"), {})
    state = load_json(STATE_FILE, {"done": {}, "failed": {}})

    todo = [x for x in lws_list if x not in state["done"]]
    print(f"всего в списке: {len(lws_list)} | уже скачано: {len(state['done'])} | к скачиванию: {len(todo)}",
          flush=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(storage_state="storage_state.json", accept_downloads=True)
        page = ctx.new_page()
        page.goto(f"{BASE}/index.php")
        page.wait_for_load_state("networkidle")
        if page.get_by_text("Alle Aufgaben").count() == 0:
            print("СЕССИЯ ПРОТУХЛА — нужен повторный логин", file=sys.stderr)
            sys.exit(2)

        for i, lws in enumerate(todo, 1):
            try:
                url = resolve_url(page, lws, url_map)
                if not url:
                    state["failed"][lws] = "проект не найден на портале"
                    print(f"[{i}/{len(todo)}] {lws}: НЕ НАЙДЕН", flush=True)
                    continue

                page.goto(url)
                page.wait_for_load_state("networkidle", timeout=25000)
                body = page.locator("body").inner_text()

                href = page.evaluate(
                    """(label) => {
                        const el = Array.from(document.querySelectorAll('div.item-text'))
                            .find(e => e.textContent.trim() === label);
                        const a = el ? el.closest('a') : null;
                        return a ? a.getAttribute('href') : null;
                    }""", MENU_LABEL)
                if not href:
                    state["failed"][lws] = "нет пункта «Kurztexte mit Preisen»"
                    print(f"[{i}/{len(todo)}] {lws}: нет пункта меню", flush=True)
                    continue

                pdf_url = href if href.startswith("http") else f"{BASE}/{href.lstrip('/')}"
                r = ctx.request.get(pdf_url)
                data = r.body()
                if r.status != 200 or not data.startswith(b"%PDF-"):
                    state["failed"][lws] = f"не PDF (status {r.status})"
                    print(f"[{i}/{len(todo)}] {lws}: не PDF", flush=True)
                    continue

                city = city_from_text(body) or "Unbekannt"
                folder = os.path.join(OUT_ROOT, f"PDF-SRM {city}")
                os.makedirs(folder, exist_ok=True)
                path = os.path.join(folder, f"Projektdaten_{lws}.pdf")
                with open(path, "wb") as f:
                    f.write(data)

                state["done"][lws] = {"city": city, "bytes": len(data)}
                state["failed"].pop(lws, None)
                print(f"[{i}/{len(todo)}] {lws} → {city} ({len(data)//1024} KB)", flush=True)

            except Exception as e:
                state["failed"][lws] = str(e)[:120]
                print(f"[{i}/{len(todo)}] {lws}: ОШИБКА {str(e)[:80]}", flush=True)

            if i % 10 == 0:
                with open(STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(state, f, ensure_ascii=False, indent=2)

        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        try:
            ctx.storage_state(path="storage_state.json")
        except Exception:
            pass
        browser.close()

    print(f"\nГОТОВО: скачано {len(state['done'])} | не удалось {len(state['failed'])}", flush=True)
    if state["failed"]:
        for k, v in state["failed"].items():
            print(f"   {k}: {v}", flush=True)


if __name__ == "__main__":
    main()
