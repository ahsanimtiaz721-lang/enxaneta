#!/usr/bin/env python3
"""
Descarrega les dades oficials que fa servir ENXANETA a la carpeta data/ (cal internet):
  1) Open Data BCN: població per sexe 2026 i renda per persona 2023 (barris i districtes)
  2) Idescat · El municipi en xifres (EMEX): tots els indicadors per a tots els municipis,
     comarques i Catalunya  ->  data/emex_dades.csv
     i la llista oficial d'indicadors (nom, unitat, any, font) -> data/emex_indicadors.csv

Ús:  python scripts/descarregar_dades.py
"""
import csv
import json
import os
import sys
import time

import requests

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(HERE, "data")
RAW = os.path.join(DATA, "raw_emex")
os.makedirs(RAW, exist_ok=True)
S = requests.Session()
S.headers["User-Agent"] = "AinaHack2026-Equip3 (parla amb les dades)"

# ---------------------------------------------------------------- 1. Open Data BCN
BCN = {
    "poblacio_sexe_2026.csv": "https://opendata-ajuntament.barcelona.cat/data/dataset/16c11ddf-a783-4b64-aa68-3dc83dc70379/resource/3057b89d-9713-4001-8f07-a6fb122a152b/download",
    "renda_persona_2023.csv": "https://opendata-ajuntament.barcelona.cat/data/dataset/78db0c75-fa56-4604-9510-8b92834a7fd2/resource/f18e28ed-dcee-4904-b350-52088201a7a0/download",
}
print("== 1) Open Data BCN ==")
for name, url in BCN.items():
    path = os.path.join(DATA, name)
    if os.path.exists(path) and os.path.getsize(path) > 1000:
        print(f"[OK]   {name} (pehle se hai)")
        continue
    r = S.get(url, timeout=60)
    r.raise_for_status()
    open(path, "wb").write(r.content)
    print(f"[OK]   {name} ({len(r.content)//1024} KB)")

# ---------------------------------------------------------------- 2. Idescat EMEX
API = "https://api.idescat.cat/emex/v1/dades.json"


def as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def text_of(col):
    """col object se naam nikalo (JSON mein key ka naam pakka nahi, is liye sab try)."""
    if isinstance(col, str):
        return col
    for k in ("content", "c", "#text", "$", "value", "text", "nom"):
        if isinstance(col.get(k), str):
            return col[k]
    for k, v in col.items():
        if k not in ("id", "scheme", "tipus") and isinstance(v, str):
            return v
    return ""


def walk_tables(fitxes):
    """har table (t) aur uske indicators (f) do."""
    for g in as_list(fitxes.get("gg", {}).get("g")):
        for t in as_list(g.get("tt", {}).get("t")):
            for f in as_list(t.get("ff", {}).get("f")):
                yield g, t, f


def get(params, tag):
    cached = os.path.join(RAW, f"{tag}.json")
    if os.path.exists(cached) and os.path.getsize(cached) > 200:
        return json.load(open(cached, encoding="utf-8"))
    for attempt in range(4):
        try:
            r = S.get(API, params={**params, "lang": "ca"}, timeout=90)
            r.raise_for_status()
            js = r.json()
            open(os.path.join(RAW, f"{tag}.json"), "w", encoding="utf-8").write(json.dumps(js, ensure_ascii=False))
            return js
        except Exception as e:  # noqa: BLE001
            print(f"   retry {attempt+1} ({tag}): {e}")
            time.sleep(2 + 2 * attempt)
    raise RuntimeError(f"EMEX request fail: {params}")


print("\n== 2) Idescat EMEX: indicators ki list (Barcelona ki fitxa se) ==")
cat_js = get({"id": "080193"}, "fitxa_barcelona")["fitxes"]
indic = {}  # id -> metadata
for g, t, f in walk_tables(cat_js):
    fid = f.get("id")
    if not fid or fid in indic:
        continue
    indic[fid] = {
        "indicador_id": fid,
        "indicador": f.get("c", ""),
        "tema": g.get("c", ""),
        "taula": t.get("c", ""),
        "unitat": f.get("u") or t.get("u") or "",
        "any": f.get("r") or t.get("r") or "",
        "font": t.get("s", ""),
        "url_font": t.get("l", ""),
    }
with open(os.path.join(DATA, "emex_indicadors.csv"), "w", newline="", encoding="utf-8") as fh:
    w = csv.DictWriter(fh, fieldnames=list(next(iter(indic.values())).keys()))
    w.writeheader()
    w.writerows(indic.values())
print(f"[OK]   {len(indic)} indicators -> data/emex_indicadors.csv")

print("\n== 3) Idescat EMEX: saare municipis/comarques/Catalunya (5 indicators per call) ==")
ids = list(indic)
rows, failed = 0, []
out = open(os.path.join(DATA, "emex_dades.csv"), "w", newline="", encoding="utf-8")
w = csv.writer(out)
w.writerow(["codi_territori", "territori", "tipus_territori", "indicador_id", "indicador",
            "tema", "unitat", "any", "valor", "font"])
for n in range(0, len(ids), 5):
    chunk = ids[n:n + 5]
    try:
        js = get({"i": ",".join(chunk)}, f"chunk_{n//5:03d}")
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] {chunk}: {e}")
        failed += chunk
        continue
    cols = as_list((js.get("cols") or js["fitxes"].get("cols") or {}).get("col"))
    territoris = [(c.get("id", ""), text_of(c), c.get("scheme", "")) for c in cols]
    for f in as_list(js["fitxes"].get("indicadors", {}).get("i")):
        fid = f.get("id")
        meta = indic.get(fid, {})
        vals = str(f.get("v", "")).split(",")
        if len(vals) < len(territoris):
            print(f"   !! {fid}: {len(vals)} values vs {len(territoris)} territoris (skip)")
            continue
        taula = f.get("t", {})
        taula = text_of(taula) if isinstance(taula, dict) else str(taula or "")
        for (code, nom, tipus), v in zip(territoris, vals):
            if v in ("_", ""):
                continue
            w.writerow([code, nom, tipus, fid, f.get("c") or meta.get("indicador", ""),
                        meta.get("tema", "") or taula, f.get("u") or meta.get("unitat", ""),
                        f.get("r") or meta.get("any", ""), v, f.get("s") or meta.get("font", "")])
            rows += 1
    print(f"[OK]   {n+len(chunk)}/{len(ids)} indicators  ({rows} files)")
    time.sleep(0.5)
out.close()

print("\n================ RESULTAT ================")
for f in sorted(os.listdir(DATA)):
    p = os.path.join(DATA, f)
    if os.path.isfile(p):
        print(f"  {f:32s} {os.path.getsize(p)//1024:>7} KB")
print(f"EMEX: {rows} valors, {len(ids)-len(failed)}/{len(ids)} indicators OK")
if failed:
    print("FAIL indicators:", failed)
if rows == 0:
    print("!! EMEX parse nahi hua. data/raw_emex/chunk_000.json ki pehli lines Claude ko bhejo.")
    sys.exit(1)
print("\nAgla step: data folder server par bhejo:")
print('  Copia la carpeta data/ al costat de app.py (p. ex. scp -r data usuari@servidor:~/enxaneta/)')
