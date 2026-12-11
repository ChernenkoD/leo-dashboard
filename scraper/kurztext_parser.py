"""
Разбор PDF «Kurztexte mit Preisen» из LEO (php/gen_pdf.php) → позиции с суммами.
Работает по тексту `pdftotext -layout`.

parse(text) -> {"titel_summen": {...}, "positionen": [ {nr, code, firma, menge, einheit,
                 ep, gp, status, text, bereich, gewerk, kategorie, unser} ]}
"""
import re

RE_MAIN = re.compile(
    r"^\s*(\d{1,3})\s+(\d{2}\.\d{2}\.\d{2}\.\d{4}|Freitext)\s+(.+?)"
    r"(?:\s{2,}(-?[\d.]+,\d+)\s+(\S+)\s+(-?[\d.]+,\d+)\s*€\s+(-?[\d.]+,\d+)\s*€)?\s*$")
STATI = ("abgerechnet", "angenommen", "storniert", "AG storniert", "abgeschlossen", "beauftragt",
         "offen", "erledigt", "Nachtrag abgelehnt", "abgelehnt", "in Prüfung", "neu", "Nachtrag")
RE_STATUS = re.compile(r"^\s{0,24}(" + "|".join(sorted(map(re.escape, STATI), key=len, reverse=True)) + r")\b\s*(.*)$")
RE_GEWERK = re.compile(r"^([A-Za-zÄÖÜäöüß/ \-]+?)\s*\(i\)\s+(\d{2}\.\d{2}\.\d{4})\s*-\s*(\d{2}\.\d{2}\.\d{4})")
BEREICHE = ("Wohnung", "Bad", "Küche", "Kuche", "Kueche", "Wohnzimmer", "Schlafzimmer", "Kinderzimmer",
            "Eingangsflur", "Flur", "Diele", "Balkon", "Abstellraum", "WC", "Gäste-WC", "Mieterkeller",
            "Keller", "Loggia", "Treppenhaus", "Speisekammer", "Arbeitszimmer", "Esszimmer")

GEWERK_BY_CODE = {"06.08": "Elektro", "06.01": "Sanitär", "06.04": "Fliesen", "06.02": "Maurer",
                  "06.05": "Maler", "06.07": "Boden", "06.06": "Tischler", "06.09": "Reinigung",
                  "06.03": "Heizung", "06.99": "Sonstige"}

KW_ASBEST = re.compile(r"asbest|floor.?flex|pak[- ]|\bpak\b|kmf|schadstoff|probenahme", re.I)
KW_DEMONT = re.compile(r"fensterb(a|ä)nk.*(asbest|entfern)|steig(leitung|strang).*(asbest|entfern)|nachtspeicher", re.I)


def num(s):
    return float(s.replace(".", "").replace(",", "."))


def kategorie(code, text):
    t = text or ""
    c = code or ""
    if c == "06.07.01.0325" or re.search(r"probenahme", t, re.I):
        return "Probenahme"
    if re.search(r"floor.?flex|asbesthaltige b(ö|o)den", t, re.I):
        return "Asbest Boden (Floor-Flex + Kleber)"
    if re.search(r"spachtelmasse", t, re.I) and c.startswith("06.07.01"):
        return "Spachtelmasse / Kleber"
    if KW_ASBEST.search(t):
        return "Asbest sonstiges"
    if c.startswith("06.07.01"):
        n = int(c[-4:])
        if n <= 160:
            return "Altbelag fest verklebt"
        if n <= 320:
            return "Altbelag lose"
        if 340 <= n <= 790:
            return "Asbest Boden (Floor-Flex + Kleber)"
    if KW_DEMONT.search(t):
        return "Asbest sonstiges"
    return None


def split_bereich(rest):
    """'Modulblock für Wasserzähler   (doppelt),   Bad' -> ('Modulblock … (doppelt),', 'Bad')"""
    rest = rest.rstrip()
    m = re.match(r"^(.*?)\s{2,}(\S[^ ]*(?: \S+){0,3})$", rest)
    if m:
        cand = m.group(2)
        first = re.split(r"[ ,/]", cand)[0]
        if any(first.lower().startswith(b.lower()[:4]) for b in BEREICHE) or len(cand) <= 22:
            return re.sub(r"\s+", " ", m.group(1)).strip(), cand.strip()
    return re.sub(r"\s+", " ", rest).strip(), None


def parse(text):
    lines = text.splitlines()
    pos = []
    gewerke = {}
    cur = None
    for i, line in enumerate(lines):
        g = RE_GEWERK.match(line.strip())
        if g:
            gewerke[g.group(1).strip()] = (g.group(2), g.group(3))
            continue
        m = RE_MAIN.match(line)
        if m:
            cur = {"nr": int(m.group(1)), "code": m.group(2) if m.group(2) != "Freitext" else None,
                   "freitext": m.group(2) == "Freitext", "firma": m.group(3).strip(),
                   "menge": num(m.group(4)) if m.group(4) else None, "einheit": m.group(5),
                   "ep": num(m.group(6)) if m.group(6) else None,
                   "gp": num(m.group(7)) if m.group(7) else None, "status": None, "text": "", "bereich": None}
            pos.append(cur)
            continue
        if cur is None:
            continue
        if not line.strip():
            continue
        if cur["status"] is None:
            s = RE_STATUS.match(line)
            if s:
                cur["status"] = s.group(1)
                t, b = split_bereich(s.group(2))
                cur["text"], cur["bereich"] = t, b
                continue
        # Fortsetzungszeilen des Kurztextes (eingerückt, kein Kopf)
        if line.startswith(" " * 10) and not re.search(r"Titelsumme|Übersicht|Powered by", line):
            t = re.sub(r"\s+", " ", line).strip()
            if len(t) < 120:
                cur["text"] = (cur["text"] + " " + t).strip()
        else:
            cur = None
    for p in pos:
        p["gewerk"] = GEWERK_BY_CODE.get((p["code"] or "")[:5], "Nachtrag/Freitext" if p["freitext"] else None)
        p["kategorie"] = kategorie(p["code"], p["text"])
        p["unser"] = p["kategorie"] is not None
        p["aktiv"] = not re.search(r"storniert|abgelehnt", p["status"] or "", re.I)
    return {"gewerke": gewerke, "positionen": pos}


if __name__ == "__main__":
    import sys, json
    print(json.dumps(parse(open(sys.argv[1], encoding="utf-8").read()), ensure_ascii=False, indent=1))
