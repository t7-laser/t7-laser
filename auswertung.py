#!/usr/bin/env python3
"""Tagesauswertung T7-LASER aus dem offenen Archiv von adsb.lol (ODbL).
Aufruf: python auswertung.py               (die letzten 3 Tage, soweit noch offen)
        python auswertung.py 2026-12-01 2026-12-23"""
import csv, datetime as dt, gzip, io, json, math, sys, tarfile, time, urllib.error, urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HEX = "500254"
ROOT = Path(__file__).parent
ROH = ROOT / "roh.json"       # Spurpunkte pro Tag
OUT = ROOT / "fluege.json"    # fertige Auswertung für die Website
FLUGHAEFEN = "https://raw.githubusercontent.com/davidmegginson/ourairports-data/main/airports.csv"
CO2_KG_PRO_STUNDE = 1780               # Phenom 300E, ca. 183 US-Gallonen Kerosin je Stunde

class Teile(io.RawIOBase):
    """Die geteilten Archivdateien (.tar.aa, .tar.ab, ...) als ein Datenstrom."""
    def __init__(self, basis):
        self.basis, self.nr, self.r, self.rest = basis, 0, None, 0
    def readable(self): return True
    def readinto(self, b):
        while True:
            if self.r is None:
                url = f"{self.basis}.a{chr(97 + self.nr)}"
                try:
                    self.r = urllib.request.urlopen(url, timeout=120)
                except urllib.error.HTTPError as e:
                    if e.code == 404 and self.nr > 0: return 0
                    raise
                self.rest = int(self.r.headers["Content-Length"])
            n = self.r.readinto(b)
            if n:
                self.rest -= n
                return n
            if self.rest: raise IOError("Download unvollständig")
            self.r, self.nr = None, self.nr + 1

def spur(tag):
    """Liste [zeit, lat, lon, höhe_ft|'ground'] für einen Tag; None = Archiv nicht verfügbar."""
    for instanz in ("prod-0", "staging-0"):
        name = f"v{tag:%Y.%m.%d}-planes-readsb-{instanz}"
        basis = f"https://github.com/adsblol/globe_history_{tag.year}/releases/download/{name}/{name}.tar"
        for versuch in range(3):
            try:
                with tarfile.open(fileobj=io.BufferedReader(Teile(basis), 1 << 20), mode="r|") as tar:
                    for m in tar:
                        if m.name.endswith(f"trace_full_{HEX}.json"):
                            d = tar.extractfile(m).read()
                            if d[:2] == b"\x1f\x8b": d = gzip.decompress(d)
                            j = json.loads(d)
                            return [[round(j["timestamp"] + p[0]), round(p[1], 4), round(p[2], 4), p[3]] for p in j["trace"]]
                return []   # ganzes Archiv gelesen, Flugzeug nicht empfangen
            except urllib.error.HTTPError as e:
                if e.code == 404: break
                print(tag, "Fehler:", e, flush=True)
            except Exception as e:
                print(tag, "Fehler:", e, flush=True)
            time.sleep(10)
    return None

def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[1], a[2], b[1], b[2]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))

def fluege_aus(punkte):
    """Zerlegt alle Punkte in Flüge: Trennung bei Bodenkontakt oder Funklücke am niedrigen Ende."""
    fluege, akt, boden = [], [], None
    def ende(landung=None):
        nonlocal akt
        if landung: akt.append(landung)
        if len(akt) > 2: fluege.append(akt)
        akt = []
    for p in sorted(punkte):
        if p[3] == "ground":
            if akt: ende([p[0], p[1], p[2], 0])
            boden = p
            continue
        if akt:
            luecke = p[0] - akt[-1][0]
            hoch = lambda q: isinstance(q[3], (int, float)) and q[3] > 15000
            if luecke > 6 * 3600 or (luecke > 1200 and not (hoch(akt[-1]) and hoch(p))): ende()
        if not akt and boden and p[0] - boden[0] < 600: akt.append([boden[0], boden[1], boden[2], 0])
        boden = None
        akt.append(p)
    ende()
    return fluege

def flughaefen():
    with urllib.request.urlopen(FLUGHAEFEN, timeout=120) as r:
        zeilen = csv.DictReader(io.TextIOWrapper(r, "utf-8"))
        return [(z["ident"], z["name"], z["municipality"], z["iso_country"], float(z["latitude_deg"]), float(z["longitude_deg"]))
                for z in zeilen if z["type"] in ("large_airport", "medium_airport", "small_airport")]

def ort(p, liste):
    """Nächster Flughafen, aber nur wenn der Punkt niedrig und nah genug ist."""
    if not isinstance(p[3], (int, float)) or p[3] > 8000: return None
    a = min(liste, key=lambda a: km(p, (0, a[4], a[5])))
    if km(p, (0, a[4], a[5])) > 15: return None
    return {"code": a[0], "name": a[1], "stadt": a[2] or a[1], "land": a[3]}

def auswerten(roh):
    punkte = [p for tag in roh.values() for p in tag]
    liste = flughaefen()
    erg = []
    for f in fluege_aus(punkte):
        dauer = (f[-1][0] - f[0][0]) / 60
        strecke = sum(km(a, b) for a, b in zip(f, f[1:]))
        if dauer < 5 or strecke < 10: continue
        schritt = max(1, len(f) // 150)
        erg.append({"start": f[0][0], "ende": f[-1][0], "von": ort(f[0], liste), "nach": ort(f[-1], liste),
                    "minuten": round(dauer), "km": round(strecke), "co2_kg": round(dauer / 60 * CO2_KG_PRO_STUNDE),
                    "max_ft": max((p[3] for p in f if isinstance(p[3], (int, float))), default=0),
                    "route": [[p[1], p[2]] for p in f[::schritt]] + [[f[-1][1], f[-1][2]]]})
    OUT.write_text(json.dumps({"stand": int(time.time()), "tage": sorted(roh), "fluege": erg}, ensure_ascii=False, separators=(",", ":")), "utf-8")
    print(len(erg), "Flüge ausgewertet")

def main():
    gestern = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)
    if len(sys.argv) == 3:
        von, bis = map(dt.date.fromisoformat, sys.argv[1:])
    else:
        von, bis = gestern - dt.timedelta(days=2), gestern
    roh = json.loads(ROH.read_text()) if ROH.exists() else {}
    tage = [von + dt.timedelta(days=i) for i in range((bis - von).days + 1)]
    tage = [t for t in tage if t.isoformat() not in roh]
    ROH.parent.mkdir(exist_ok=True)
    with ProcessPoolExecutor(4) as pool:
        for tag, s in zip(tage, pool.map(spur, tage)):
            print(tag, "nicht verfügbar" if s is None else f"{len(s)} Punkte", flush=True)
            if s is not None:
                roh[tag.isoformat()] = s
                ROH.write_text(json.dumps(roh, separators=(",", ":")))
    auswerten(roh)

if __name__ == "__main__":
    main()
