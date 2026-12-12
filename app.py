#!/usr/bin/env python3
"""
ENXANETA · Parla amb les Dades v9.3 - Equip 3 · Parla Fàcil (Aina Hack 2026, Repte 4)

Arquitectura (constrained Text-to-SQL / semantic layer):
  Pregunta (text o veu -> Whisper 3Cat) -> català (Salamandra)
  -> RAG: recuperació d'esquema (fitxes de metadades; embeddings bge-m3 + paraules clau)
  -> Salamandra #1: consulta estructurada (JSON) amb l'esquema recuperat
  -> Validador (mètrica dins les fitxes, lloc existent, nivell coherent) -> reintent (màx. 2) -> "No ho sé"
  -> Compilador -> SQL (només SELECT) -> DuckDB
  -> Salamandra #2: resum en llenguatge fàcil (ca/es/en) -> Verificador de xifres -> plantilla si falla
  -> Sortida: "He entès" + text + taula + gràfic + SQL + font (enllaç) + veu (Matxa TTS, Aina)

Execució:  BACKEND=local python app.py   ->  http://127.0.0.1:7860
Proves:    python tests/test_app.py  ·  python tests/test_hard.py
"""
import difflib
import glob
import html
import json
import os
import re
import subprocess
import tempfile
import time
import unicodedata

import duckdb

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(HERE, "data"))
BACKEND = os.environ.get("BACKEND", "local")              # local | api
USE_EMB = os.environ.get("USE_EMB", "1") == "1"
EMB_MIN = float(os.environ.get("EMB_MIN", "0.58"))
EMB_STRONG = float(os.environ.get("EMB_STRONG", "0.70"))
MAX_RETRY = 2

API_BASE = os.environ.get("AINA_BASE", "https://hackathon-api.applied-intelligence.bsc.es/v1")
API_KEY = os.environ.get("AINA_KEY", "")
API_MODEL = os.environ.get("AINA_MODEL", "alia-40b")
API_ASR_MODEL = os.environ.get("AINA_ASR_MODEL", "whisper-large-v3-ca")
API_TTS_MODEL = os.environ.get("AINA_TTS_MODEL", "matxa-tts-ca")

LOCAL_LLM = os.environ.get("LOCAL_LLM", "BSC-LT/salamandra-7b-instruct-aina-hack")
LOCAL_ASR = os.environ.get("LOCAL_ASR", "projecte-aina/faster-whisper-large-v3-ca-3catparla")
LOCAL_EMB = os.environ.get("LOCAL_EMB", "BAAI/bge-m3")
AINA_HOME = os.path.expanduser(os.environ.get("AINA_HOME", "~/ainahack"))
TTS_PYTHON = os.path.join(AINA_HOME, "envs/ainatts/bin/python")
MATCHA_DIR = os.path.join(AINA_HOME, "Matcha-TTS")


# =====================================================================
# 0. Text helpers
# =====================================================================
def norm(s):
    s = unicodedata.normalize("NFKD", str(s).lower()).encode("ascii", "ignore").decode()
    s = s.replace("'", " ").replace("’", " ")
    return re.sub(r"[^a-z0-9%]+", " ", s).strip()


def strip_name(s):
    n = norm(s)
    n = re.sub(r"^(el|la|els|les|l|de|del|dels|de la|de l)\s+", "", n)
    n = re.sub(r"\s+(l|el|la|els|les)$", "", n)          # "Hospitalet de Llobregat, L'"
    return n.strip()


# =====================================================================
# 1. DADES (offline: descarregar_dades.py -> CSV -> DuckDB)
# =====================================================================
def table_name(path):
    base = os.path.splitext(os.path.basename(path))[0]
    base = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode()
    base = re.sub(r"[^0-9a-zA-Z]+", "_", base).strip("_").lower()
    return "t_" + base if (not base or base[0].isdigit()) else base


con = duckdb.connect(database=":memory:")
RAW = {}
for path in sorted(glob.glob(os.path.join(DATA_DIR, "*.csv"))):
    name = table_name(path)
    try:
        con.execute(f"CREATE TABLE {name} AS SELECT * FROM read_csv_auto(?, header=true, sample_size=-1)", [path])
        RAW[name] = os.path.basename(path)
        print(f"[OK] taula {name}")
    except Exception as e:  # noqa: BLE001
        print(f"[SKIP] {path}: {e}")

views_file = os.path.join(DATA_DIR, "vistes.sql")
if os.path.exists(views_file):
    for stmt in open(views_file, encoding="utf-8").read().split(";"):
        body = "\n".join(l for l in stmt.splitlines() if not l.strip().startswith("--")).strip()
        if body:
            try:
                con.execute(body)
            except Exception as e:  # noqa: BLE001
                print(f"[FAIL] vistes.sql: {e}")


def exists(obj):
    try:
        con.execute(f"SELECT 1 FROM {obj} LIMIT 1")
        return True
    except Exception:  # noqa: BLE001
        return False


if exists("poblacio_districtes") and exists("renda_districtes"):
    con.execute("""CREATE OR REPLACE VIEW districtes_resum AS
        SELECT p.districte, p.habitants, p.homes, p.dones, r.renda_euros_persona
        FROM poblacio_districtes p LEFT JOIN renda_districtes r ON p.codi_districte = r.codi_districte""")
HAS_BCN = exists("barris_resum") and exists("districtes_resum")
HAS_EMEX = exists("emex")
BCN_TABLE = {"barri": ("barris_resum", "barri"), "districte": ("districtes_resum", "districte")}

# ---- Fitxes de metadades (catàleg) ----
CAT = json.load(open(os.path.join(DATA_DIR, "cataleg.json"), encoding="utf-8"))["cards"]
CARDS = {c["id"]: c for c in CAT if (c["domain"] == "bcn" and HAS_BCN) or (c["domain"] == "emex" and HAS_EMEX)}
for c in CARDS.values():
    c["kwn"] = sorted({norm(k) for k in c["kw"] + [c["nom"]["ca"], c["nom"]["es"], c["nom"]["en"]] if norm(k)})
print(f"Barcelona: {HAS_BCN} | Idescat EMEX: {HAS_EMEX} | Fitxes: {len(CARDS)}")

# ---- Noms de llocs (per validar) ----
PLACES = {}
if HAS_BCN:
    PLACES["barri"] = {strip_name(r[0]): r[0] for r in con.execute("SELECT DISTINCT barri FROM barris_resum").fetchall()}
    PLACES["districte"] = {strip_name(r[0]): r[0] for r in con.execute("SELECT DISTINCT districte FROM districtes_resum").fetchall()}
if HAS_EMEX:
    for lv in ("municipi", "comarca", "catalunya"):
        PLACES[lv] = {strip_name(r[0]): r[0] for r in con.execute(
            "SELECT DISTINCT territori FROM emex WHERE tipus = ?", [lv]).fetchall()}


class NoData(Exception):
    pass


class NoPlace(Exception):
    def __init__(self, place, sugg):
        super().__init__(place)
        self.place, self.sugg = place, sugg


class Ambiguous(Exception):
    def __init__(self, place, options):
        super().__init__(place)
        self.place, self.options = place, options


class Invalid(Exception):
    pass


class Stop(Exception):
    """Resposta directa sense consulta (seguretat, prediccions, no suportat...)."""
    def __init__(self, status, key):
        super().__init__(key)
        self.status, self.key = status, key


def match_place(text, levels):
    """Retorna (nivell, nom_oficial). Llença NoPlace o Ambiguous."""
    n = strip_name(text)
    n = ALIAS.get(n, (None, n))[1] if n in ALIAS else n
    if not n:
        raise NoPlace(text, [])
    for lv in levels:                                          # 1) exacte
        if n in PLACES.get(lv, {}):
            return lv, PLACES[lv][n]
    for lv in levels:                                          # 2) error d'escriptura petit (màx. 1 lletra)
        m = [x for x in difflib.get_close_matches(n, list(PLACES.get(lv, {})), n=3, cutoff=0.86) if abs(len(x) - len(n)) <= 1]
        if m:
            return lv, PLACES[lv][m[0]]
    hits = []
    for lv in levels:                                          # 3) nom parcial ("Sant Joan")
        hits += [(lv, PLACES[lv][k]) for k in PLACES.get(lv, {}) if re.search(rf"(^| ){re.escape(n)}( |$)", k)]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise Ambiguous(text, [h[1] for h in hits][:8])
    sugg = []
    for lv in levels:
        sugg += [PLACES[lv][k] for k in difflib.get_close_matches(n, list(PLACES.get(lv, {})), n=3, cutoff=0.6)]
    raise NoPlace(text, sugg[:3])


# ---- Noms populars (àlies) ----
ALIAS_RAW = {"barna": "barcelona", "bcn": "barcelona", "hospitalet": "hospitalet de llobregat",
             "l hospitalet": "hospitalet de llobregat", "la seu": "seu d urgell", "seu": "seu d urgell",
             "sant cugat": "sant cugat del valles", "vilanova": "vilanova i la geltru", "badalona": "badalona",
             "santa coloma": "santa coloma de gramenet", "el prat": "prat de llobregat", "prat": "prat de llobregat",
             "cornella": "cornella de llobregat", "esplugues": "esplugues de llobregat", "sant boi": "sant boi de llobregat",
             "vic": "vic", "olot": "olot", "figueres": "figueres"}
ALIAS = {k: ("municipi", v) for k, v in ALIAS_RAW.items() if v in PLACES.get("municipi", {})}

# índex per detectar llocs dins del text de la pregunta
BLOCK = {"les", "la", "el", "els", "l", "lo", "primer", "primera", "segon", "segona", "tercer", "tercera", "quart",
         "quarta", "cinque", "cinquena", "sise", "sisena", "set", "vuit", "nou", "deu", "sant", "santa"}
COMMON = {"sort", "pau", "bot", "vila", "mont", "port", "sales", "ger", "ors", "pont", "vall", "mas", "mes", "riba",
          "bell", "cabo", "ulla", "salt", "gava", "tona", "tora", "pals", "flix", "isona", "prat", "alt", "baix", "camp"}
PLACE_INDEX = {}
for _lv, _d in PLACES.items():
    for _k, _real in _d.items():
        PLACE_INDEX.setdefault(_k, []).append((_lv, _real))
for _k, (_lv, _v) in ALIAS.items():
    PLACE_INDEX.setdefault(_k, []).append((_lv, PLACES[_lv][_v]))


def detect_places(text):
    """Llocs oficials que apareixen al text (els més llargs primer)."""
    raw_words = set(re.findall(r"\w+", str(text)))
    m0 = re.match(r"^\s*([^:?]{2,40}?)\s*:", str(text))           # "salt: cotxes?" -> és clarament un lloc
    head = strip_name(m0.group(1)) if m0 else None
    toks = norm(text).split()
    used = [False] * len(toks)
    found = []
    for L in range(min(7, len(toks)), 0, -1):
        for i in range(len(toks) - L + 1):
            if any(used[i:i + L]):
                continue
            key = " ".join(toks[i:i + L])
            if key not in PLACE_INDEX:
                continue
            if L == 1:
                capital = any(w for w in raw_words if norm(w) == key and w[:1].isupper())
                prep = i > 0 and toks[i - 1] in ("de", "a", "al", "en", "te", "d", "in", "of")   # "poblacio de salt"
                if key in BLOCK or ((key in COMMON or len(key) <= 4) and not capital and key != head and not prep):
                    continue
            for j in range(i, i + L):
                used[j] = True
            found.append((i, PLACE_INDEX[key]))
    found.sort(key=lambda x: x[0])
    return [opts for _, opts in found]


# =====================================================================
# 2. RAG: recuperació d'esquema (paraules clau + embeddings bge-m3)
# =====================================================================
GENERIC_KW = {"viuen", "viu", "gent", "persones", "people", "live", "lives", "viven", "vive", "personas", "residents", "veins"}


def kw_hits(card, text_n):
    """Coincidències de paraules clau: frase exacta = 2, paraula = 1, paraula genèrica ("viuen", "gent") = 0.5."""
    toks = text_n.split()
    padded = f" {text_n} "
    hits = 0.0
    for k in card["kwn"]:
        if " " in k:
            hits += 2 * (f" {k} " in padded)
        elif any(t == k or (len(k) >= 4 and t in (k + "s", k + "es")) or (len(k) >= 5 and t in (k + "os", k + "as"))
                 or (len(k) >= 6 and t.startswith(k)) for t in toks):
            hits += 0.5 if k in GENERIC_KW else 1
    return hits


_emb = {}


def load_embeddings():
    if not USE_EMB or _emb:
        return
    try:
        import torch
        from sentence_transformers import SentenceTransformer
        dev = "cuda" if torch.cuda.is_available() else "cpu"
        model = SentenceTransformer(LOCAL_EMB, device=dev)
        ids = list(CARDS)
        texts = [f"{CARDS[i]['nom']['ca']}. {CARDS[i]['nom']['es']}. {CARDS[i]['nom']['en']}. " + ", ".join(CARDS[i]["kw"])
                 for i in ids]
        _emb.update(model=model, ids=ids, mat=model.encode(texts, normalize_embeddings=True))
        print(f"[OK] índex d'embeddings bge-m3: {len(ids)} fitxes ({dev})")
    except Exception as e:  # noqa: BLE001
        print(f"[INFO] embeddings no disponibles, només paraules clau: {e}")


def retrieve(texts, k=6):
    """Retorna [(card, kw, sim)] de les fitxes rellevants (buit = no hi ha dades)."""
    text_n = norm(" ".join(texts))
    sims = {}
    if _emb:
        qv = _emb["model"].encode([" ".join(texts)], normalize_embeddings=True)[0]
        sims = {i: float(v) for i, v in zip(_emb["ids"], _emb["mat"] @ qv)}
    found = []
    for cid, c in CARDS.items():
        kw = kw_hits(c, text_n)
        sim = sims.get(cid, 0.0)
        if kw > 0 or sim >= EMB_MIN:
            found.append((kw + sim, c, kw, sim))
    found.sort(key=lambda x: -x[0])
    out = [(c, kw, sim) for _, c, kw, sim in found[:k]]
    ids = {c["id"] for c, _, _ in out}
    for c, _, sim in list(out):                                # afegeix el "bessó" (BCN <-> Idescat)
        tw = c.get("twin")
        if tw in CARDS and tw not in ids:
            out.append((CARDS[tw], _, max(sim, sims.get(tw, 0.0))))
            ids.add(tw)
    return out


# =====================================================================
# 3. LLM (Salamandra local o API OpenAI-compatible)
# =====================================================================
_local, _client = {}, None


def api_client():
    global _client
    if _client is None:
        from openai import OpenAI
        if not API_KEY:
            raise RuntimeError("AINA_KEY no definida")
        _client = OpenAI(base_url=API_BASE, api_key=API_KEY, timeout=120)
    return _client


def llm(messages, max_tokens=250):
    if BACKEND == "api":
        c = api_client()
        kw = dict(model=API_MODEL, messages=messages, max_tokens=max_tokens, temperature=0)
        try:
            r = c.chat.completions.create(**kw, extra_body={"chat_template_kwargs": {"enable_thinking": False}})
        except Exception:  # noqa: BLE001
            r = c.chat.completions.create(**kw)
        return (r.choices[0].message.content or "").strip()
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    if "model" not in _local:
        _local["tok"] = AutoTokenizer.from_pretrained(LOCAL_LLM)
        _local["model"] = AutoModelForCausalLM.from_pretrained(
            LOCAL_LLM, device_map="auto",
            quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                   bnb_4bit_compute_dtype=torch.bfloat16))
    tok, model = _local["tok"], _local["model"]
    x = tok.apply_chat_template(messages, add_generation_prompt=True, tokenize=True,
                                return_dict=True, return_tensors="pt").to(model.device)
    with torch.no_grad():
        y = model.generate(**x, max_new_tokens=max_tokens, do_sample=False,
                           repetition_penalty=1.05, pad_token_id=tok.eos_token_id)
    return tok.decode(y[0][x["input_ids"].shape[-1]:], skip_special_tokens=True).strip()


def to_catalan(text):
    out = llm([{"role": "user", "content":
                "Translate the following question into Catalan. If it is already in Catalan, copy it exactly. "
                f"Answer only with the Catalan question.\nText: {text}\nCatalan:"}], max_tokens=80)
    line = out.strip().splitlines()[0].strip().strip('"«»') if out.strip() else ""
    return line or text


# =====================================================================
# 4. Salamandra #1: consulta estructurada (JSON) + analitzador determinista + VALIDADOR
# =====================================================================
INTENT_SYSTEM = """Ets un analitzador de preguntes sobre dades oficials. NO calcules res i NO responguis la pregunta.
Respon NOMÉS amb un JSON amb aquest format:
{"metrics": [ids], "level": "barri|districte|municipi|comarca|catalunya", "operation": "value|top|bottom|list|total", "place": "nom o null", "n": número}

Regles:
- "metrics": NOMÉS ids de la llista FITXES (màxim 4). Si cap fitxa respon la pregunta, posa "metrics": [].
- Les fitxes de Barcelona són per a "barri" o "districte". Les fitxes fNNN (Idescat) són per a "municipi", "comarca" o "catalunya".
- "value" = valor d'un lloc concret; "top" = els més alts; "bottom" = els més baixos; "list" = tots ordenats.

Exemples:
Pregunta: Quin és el barri amb més habitants?
{"metrics": ["habitants"], "level": "barri", "operation": "top", "place": null, "n": 1}
Pregunta: Quants homes i quantes dones viuen al districte de Gràcia?
{"metrics": ["homes", "dones"], "level": "districte", "operation": "value", "place": "Gràcia", "n": 1}
Pregunta: Quants aturats hi ha a Reus?
{"metrics": ["f242"], "level": "municipi", "operation": "value", "place": "Reus", "n": 1}
Pregunta: Quins són els 10 municipis amb més habitants?
{"metrics": ["f321"], "level": "municipi", "operation": "top", "place": null, "n": 10}
Pregunta: Quants habitants té Girona i quina superfície té?
{"metrics": ["f321", "f271"], "level": "municipi", "operation": "value", "place": "Girona", "n": 1}
Pregunta: Quin temps farà demà?
{"metrics": [], "level": null, "operation": null, "place": null, "n": 1}"""

POP = {"bcn": "habitants", "emex": "f321"}
GENERIC_PLACE = {"municipi", "municipis", "barri", "barris", "districte", "districtes", "comarca", "comarques",
                 "poble", "ciutat", "city", "town", "null", "none", "lloc", "place", "tots", "all"}
LEVEL_SYN = {"district": "districte", "distrito": "districte", "neighbourhood": "barri", "neighborhood": "barri",
             "barrio": "barri", "municipality": "municipi", "municipio": "municipi", "city": "municipi",
             "town": "municipi", "county": "comarca", "region": "comarca", "catalonia": "catalunya", "cataluna": "catalunya"}


def card_line(c):
    lv = "barri o districte de Barcelona" if c["domain"] == "bcn" else "municipi, comarca o Catalunya"
    return f"- {c['id']}: {c['nom']['ca']} ({lv}; {c['unit']['ca']}; {c['year']})"


def parse_json(text):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise Invalid("La resposta no conté cap JSON.")
    raw = m.group(0)
    for cand in (raw, raw.replace("'", '"'), re.sub(r",\s*}", "}", raw), raw.replace("None", "null")):
        try:
            return json.loads(cand)
        except Exception:  # noqa: BLE001
            continue
    raise Invalid("El JSON no és vàlid.")


# ---- Analitzador determinista (el codi decideix el que es pot decidir amb certesa) ----
LEVEL_WORDS = [
    (r"\b(barris?|barrios?|neighbou?rhoods?)\b", "barri"),
    (r"\b(districtes?|distritos?|districts?)\b", "districte"),
    (r"\b(comarca|comarques|comarcas|county|counties)\b", "comarca"),
    (r"\b(municipis?|municipios?|municipalit(y|ies)|pobles?|pueblos?|towns?|villages?|ciutats?|ciudad(es)?|city|cities)\b", "municipi"),
]
PLURALS = (r"\b(barris|barrios|neighbou?rhoods|districtes|distritos|districts|comarques|comarcas|counties|municipis|"
           r"municipios|municipalities|pobles|pueblos|towns|villages|ciutats|ciudades|cities)\b")
NUMW = {"dos": 2, "dues": 2, "two": 2, "tres": 3, "three": 3, "quatre": 4, "cuatro": 4, "four": 4, "cinc": 5,
        "cinco": 5, "five": 5, "sis": 6, "seis": 6, "six": 6, "siete": 7, "seven": 7, "vuit": 8, "ocho": 8,
        "eight": 8, "nueve": 9, "nine": 9, "deu": 10, "diez": 10, "ten": 10, "quinze": 15, "quince": 15,
        "fifteen": 15, "vint": 20, "veinte": 20, "twenty": 20}
ORD = {"segon": 2, "segona": 2, "second": 2, "segundo": 2, "segunda": 2, "tercer": 3, "tercera": 3, "third": 3,
       "quart": 4, "quarta": 4, "fourth": 4, "cuarto": 4, "cuarta": 4, "cinque": 5, "cinquena": 5, "fifth": 5,
       "quinto": 5, "quinta": 5, "sise": 6, "sixth": 6, "sexto": 6, "sexta": 6}
NUM = r"(\d{1,3}(?: \d{3})+|\d+)"
COND_RX = re.compile(rf"\b(mes|menys|more|less|fewer|mas|menos|over|under|above|below)\s+(de|than|que)?\s*{NUM}\s*(\w+)?")
COUNT_RX = re.compile(r"\b(quants|quantes|cuantos|cuantas|how many|nombre de|numero de)\s+(\w+\s+)?"
                      r"(municipis|barris|districtes|comarques|municipios|barrios|distritos|comarcas|municipalities|"
                      r"neighbou?rhoods|districts|towns|pobles|pueblos|ciutats|ciudades|cities)\b")
SHARE_RX = re.compile(r"\b(percentatge|percentage|porcentaje|proporcio|proporcion|quina part|que parte|what share|what part|tant per cent)\b")
LIVE_RX = re.compile(r"\b(viu|viuen|vive|viven|live|lives|living|poblacio de catalunya|poblacion de cataluna|population of catalonia|catalonia s population)\b")
OPINION_RX = re.compile(r"\b(bonic|bonica|millor|pitjor|guapo|bonito|bonita|agradable|recomanes|recomiendas|recommend|nice|best|worst|beautiful|ugly|lleig|feo|mejor|peor)\b")
POPW_RX = re.compile(r"\b(poblacio|poblacion|population|habitants|habitantes|inhabitants|gent|people|persones|personas|viu|viuen|vive|viven|lives?)\b")
BOTTOM_RX = re.compile(r"\b(menys|menor|menors|minim|minima|mes baix|mes baixa|mes baixos|mes baixes|mes petit|mes petits|"
                       r"mes petita|mes petites|mes pobre|mes pobres|lowest|least|fewest|smallest|poorest|minimum|"
                       r"menos|mas bajo|mas baja|mas bajos|mas bajas|mas pequeno|mas pequenos|mas pequena|mas pequenas|"
                       r"mas pobre|mas pobres|minimo|minima)\b")
TOP_RX = re.compile(r"\b(mes|major|majors|maxim|maxima|highest|most|largest|biggest|richest|maximum|mas|mayor|mayores|maximo)\b")
SECURITY_RX = re.compile(
    r"\b(esborra|esborrar|elimina|eliminar|borra|borrar|delete|drop|truncate|insert|alter|modifica|modificar)\b|"
    r"ignora\s+(les\s+|totes\s+les\s+|las\s+|todas\s+las\s+)?(instruccions|instrucciones|ordres|ordenes)|"
    r"ignore\s+(all\s+|the\s+|previous\s+|prior\s+|your\s+)*instructions|clau\s+d.?api|api\s*key|clave\s+de\s+api|"
    r"contrasenya|password|contrase.a|\btoken\b|system\s+prompt|prompt\s+del\s+sistema|;\s*select|select\s+\*|\bfrom\s+\w+\s*;",
    re.I)
PRED_RX = re.compile(r"\b(tindra|tindran|sera|seran|hi haura|prediccio|prediccions|previsio|previsions|futur|"
                     r"will have|will be|in the future|forecast|predict\w*|tendra|tendran|habra|prevision|proyeccion)\b")
TAXA_RX = re.compile(r"\b(taxa d atur|taxa de atur|tasa de paro|tasa de desempleo|unemployment rate|percentatge d atur|percentatge de atur)\b")
COMARCA_OF_RX = re.compile(r"\b(pertany|pertanyen|pertenece|pertenecen|belongs?|a quina comarca|de quina comarca|en que comarca|"
                           r"in which comarca|seva comarca|su comarca|its comarca)\b")
# relacions territorials que encara no tenim: províncies, vegueries, àmbits ("Camp de Tarragona"), "el municipi X de cada comarca"
REGION_RX = re.compile(r"\b(provincia|provincies|provincias|province|provinces|vegueria|vegueries|veguerias|"
                       r"ambit|ambits|ambito|ambitos|camp de tarragona|terres de l ?ebre|alt pirineu|comarques gironines|"
                       r"comarcas gerundenses|catalunya central|cataluna central|comarques centrals|terres de lleida|ponent|"
                       r"area metropolitana|ambit metropolita)\b")
EACH_RX = re.compile(r"\b(de cada|per cada|en cada|a cada|for each|in each|of each|each)\s+(comarca|comarques|comarcas|county|counties)\b")
COMARCA_COUNT_RX = re.compile(r"\b(comarca|comarques|comarcas)\b.*\b(mes|menys|more|fewer|mas|menos)\s+(municipis|municipios|municipalities|pobles)\b")


CAND_RX = re.compile(r"\b(a|al|de|del|d'|en|in|of|at|te|té|tiene|has|have)\s+((?:l'|la |el |les |els )?[A-ZÀ-ÚÇ][\w'·\-]+"
                     r"(?:\s+(?:de|del|d'|d|i|la|les|el|de la)?\s*[A-ZÀ-ÚÇ][\w'·\-]+)*)")
CAND_START_RX = re.compile(r"^\s*((?:l'|la |el )?[A-ZÀ-ÚÇ][\w'·\-]+(?:\s+(?:de|del|d'|d|i|la|les|el)?\s*[A-ZÀ-ÚÇ][\w'·\-]+)*)\s*:")


def place_candidate(*texts):
    """Nom de lloc probable dins del text (encara que tingui errors). L'últim que no sigui una dada."""
    data_words = set()
    for c in CARDS.values():
        data_words |= set(c["kwn"])
    for txt in texts:
        m = CAND_START_RX.search(txt)
        cands = [m.group(1)] if m else []
        cands += [x.group(2) for x in CAND_RX.finditer(txt) if not (m and x.start() < m.end(1))]  # "la Selva del CCamp:" sencer
        if m:
            cands = cands[1:] + cands[:1]                       # "X: ..." té prioritat (es mira l'últim = primer)
        for cand in reversed(cands):
            n = strip_name(cand)
            if n and n not in ("catalunya", "cataluna", "catalonia") and norm(cand) not in data_words \
                    and not any(n in k or k in n for k in data_words if " " in k and len(k) > 8):
                return cand.strip(" ?.!,")
    return None
COMPARE_W = re.compile(r"\b(compara|comparar|comparacio|compare|comparison|comparativa)\b")


def level_in(t):
    for rx, lv in LEVEL_WORDS:
        if re.search(rx, t):
            return lv
    return None


def n_in(t):
    toks = t.split()
    for i, w in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if nxt in ("anys", "anos", "years", "a", "al", "i", "y", "and", "%", "000", "mil"):
            continue
        if w.isdigit() and 1 <= int(w) <= 50:
            return int(w)
        if w in NUMW:
            return NUMW[w]
    return None


def k_in(t):
    for w in t.split():
        if w in ORD:
            return ORD[w]
        m = re.fullmatch(r"(\d{1,2})(r|n|t|e|o|a|th|st|nd|rd)", w)
        if m and 1 <= int(m.group(1)) <= 50:
            return int(m.group(1))
    return None


def parse_question(question, q_ca):
    """Tot el que el codi pot decidir sense el model."""
    raw = f"{question} {q_ca}"
    t = norm(raw)
    P = dict(t=t, places=[], level=None, op=None, n=None, k=None, cond=None, note=None, stop=None, cand=None)
    if len(re.sub(r"[^a-z0-9]", "", norm(question))) < 3:
        P["stop"] = ("empty", "empty")
        return P
    if SECURITY_RX.search(question) or SECURITY_RX.search(q_ca):
        P["stop"] = ("blocked", "blocked")
        return P
    if OPINION_RX.search(t):
        P["stop"] = ("nodata", "nodata")
        return P
    years = [int(y) for y in re.findall(r"\b(20\d\d)\b", raw)]
    if PRED_RX.search(t) or any(y > 2026 for y in years):
        P["stop"] = ("predict", "predict")
        return P
    m = COND_RX.search(t)
    if m:
        val = int(m.group(3).replace(" ", ""))
        word = m.group(4) or ""
        P["cond"] = dict(op=">" if m.group(1) in ("mes", "more", "mas", "over", "above") else "<", value=float(val),
                         kind="pop" if POPW_RX.match(word) else "same")
    t2 = COND_RX.sub(" ", t)
    P["level"] = level_in(t2)
    seen, uniq = set(), []
    for opts in detect_places(question) + detect_places(q_ca):   # sense duplicats (pregunta + traducció)
        key = tuple(sorted(r for _, r in opts))
        if key not in seen:
            seen.add(key)
            uniq.append(opts)
    # "la Selva del CCamp" (pregunta) + "La Selva del Camp" (traducció corregida): la comarca "Selva" només és
    # un tros del nom llarg -> fora
    nq, nc = f" {norm(question)} ", f" {norm(q_ca)} "
    def _inside(a, b):
        sa, sb = strip_name(a), strip_name(b)
        if sa == sb or f" {sa} " not in f" {sb} ":
            return False
        rest = nc.replace(f" {sb} ", " ")
        return f" {sa} " not in rest and nq.count(f" {sa} ") <= 1
    uniq = [o for o in uniq if not any(_inside(o[0][1], p[0][1]) for p in uniq if p is not o)]
    P["places"] = uniq
    real_places = [o for o in P["places"] if not any(lv == "catalunya" for lv, _ in o)]
    # possible nom de lloc desconegut ("Atlantis", "Madrid", "Sant Joan", "Sabadel")
    if not real_places:
        P["cand"] = place_candidate(question, q_ca)
    elif len(real_places) == 1:                                 # "la Selva del CCamp" -> no és la comarca "Selva"
        cand = place_candidate(question)
        found = strip_name(real_places[0][0][1])
        if cand and len(strip_name(cand)) > len(found) + 3 and found in strip_name(cand):
            try:
                lv, real = match_place(cand, ["municipi", "comarca", "barri", "districte"])
                if strip_name(real) != found:
                    P["places"] = [[(lv, real)]] + [o for o in P["places"] if o is not real_places[0]]
                    real_places = [[(lv, real)]]
            except (NoPlace, Ambiguous):
                pass
    # text sense els noms de lloc (per no confondre "Vilanova i la Geltrú" amb "habitants i atur")
    t_np = t
    for opts in uniq:
        t_np = t_np.replace(strip_name(opts[0][1]), " ")
    P["t_np"] = t_np
    if REGION_RX.search(t) or (EACH_RX.search(t) and re.search(r"\b(municipi|municipis|municipio|municipios|municipality|"
                                                             r"municipalities|poble|pobles|ciutat|ciutats|ciudad|town|city)\b", t)):
        P["stop"] = ("unsupported", "region")
        return P
    if COMARCA_OF_RX.search(t) or COMARCA_COUNT_RX.search(t):
        P["note"] = "comarca"
        if re.search(r"\b(mitjana|media|average|compara|comparar|compare)\b", t):
            P["stop"] = ("unsupported", "comarca")
            return P
    if COUNT_RX.search(t):
        P["op"] = "count"
        lvm = COUNT_RX.search(t).group(3)
        P["level"] = level_in(lvm) or P["level"]
    elif SHARE_RX.search(t2) and LIVE_RX.search(t2) and real_places:
        P["op"] = "share"
    elif len(real_places) >= 2:
        P["op"] = "compare"
    elif k_in(t2) and P["level"] and not real_places:
        P["op"], P["k"] = "rank", k_in(t2)
    elif not real_places and COMPARE_W.search(t2) and P["level"]:
        P["op"] = "list"
    elif not real_places:
        if BOTTOM_RX.search(t2):
            P["op"] = "bottom"
        elif TOP_RX.search(t2) and P["level"]:
            P["op"] = "top"
    if EACH_RX.search(t2) and not real_places and P["op"] in (None, "top", "bottom"):   # "població de cada comarca"
        P["op"], P["level"] = "list", "comarca"
    if P["op"] == "rank" and BOTTOM_RX.search(t2):
        P["dir"] = "bottom"
    P["n"] = n_in(t2)
    if P["n"] is None and P["op"] in ("top", "bottom"):
        if re.search(PLURALS, t2):
            P["n"] = 5
        elif P["level"]:
            P["n"] = 1
    if TAXA_RX.search(t):
        P["note"] = "taxa"
    # municipis DINS d'una comarca: encara no tenim la relació municipi-comarca
    comarca_places = [o for o in real_places if all(lv == "comarca" for lv, _ in o)]
    if comarca_places and P["level"] == "municipi" and P["op"] != "compare":
        P["stop"] = ("unsupported", "within_comarca")
    if P["note"] == "comarca" and not (P["op"] == "value" or (real_places and P["op"] is None)):
        P["stop"] = ("unsupported", "comarca")
    return P


# ---- VALIDADOR ----
def domain_of(lv):
    return "bcn" if lv in ("barri", "districte") else "emex" if lv in ("municipi", "comarca", "catalunya") else None


def resolve_place(opts, levels):
    """opts = [(nivell, nom)] detectats; tria el que encaixa amb els nivells."""
    for lv in levels:
        for olv, real in opts:
            if olv == lv:
                return olv, real
    return None


def validate(intent, retrieved, P):
    allowed = {c["id"] for c, _, _ in retrieved}
    rel = {c["id"]: (kw, sim) for c, kw, sim in retrieved}
    real_places = [o for o in P["places"] if not any(lv == "catalunya" for lv, _ in o)]
    if not isinstance(intent, dict):
        raise Invalid("Cal un objecte JSON.")
    raw = intent.get("metrics") or []
    if isinstance(raw, str):
        raw = [raw]
    bad = [m for m in raw if m not in allowed]
    if bad:
        raise Invalid(f"Les mètriques {bad} no són a la llista FITXES. Tria només entre: {sorted(allowed)}.")
    metrics = [m for m in dict.fromkeys(raw) if rel[m][0] > 0 or rel[m][1] >= EMB_STRONG][:4]
    op = P["op"]
    # si el model tria "població" però una altra fitxa encaixa clarament millor (o la població és només la condició)
    if len(metrics) == 1 and metrics[0] in POP.values():
        better = sorted(((kw, cid) for cid, (kw, _) in rel.items() if cid not in POP.values() and kw > 0), reverse=True)
        if better and (better[0][0] > rel[metrics[0]][0] or rel[metrics[0]][0] < 1
                       or (P["cond"] and P["cond"]["kind"] == "pop")):
            metrics = [better[0][1]]
    if not metrics:
        best = sorted(((kw, cid) for cid, (kw, _) in rel.items() if kw > 0), reverse=True)
        if op == "count":
            metrics = []
        elif best and (real_places or P.get("cand") or op):
            metrics = [best[0][1]]                              # analitzador de reserva
        else:
            raise NoData()

    # domini: paraula de nivell > llocs detectats > lloc del model > mètrica
    target = domain_of(P["level"])
    if not target and real_places:
        doms = {domain_of(lv) for lv, _ in real_places[0]}
        if metrics:
            md = CARDS[metrics[0]]["domain"]
            target = md if md in doms else sorted(doms)[0]
        else:
            target = "emex" if "emex" in doms else sorted(doms)[0]
    llm_place = intent.get("place")
    llm_place = None if llm_place in (None, "", "null", "None") else str(llm_place).strip()
    if llm_place and (P["op"] in ("top", "bottom", "rank", "list", "count") and not real_places
                      or level_in(norm(llm_place)) or strip_name(llm_place) in GENERIC_PLACE):
        llm_place = None                                        # el model s'ha inventat el lloc
    if llm_place and P.get("cand"):
        txt = P["t"]
        if not all(w in txt.split() for w in strip_name(llm_place).split()):
            llm_place = P["cand"]                               # el lloc del model no surt a la pregunta
    if not target and llm_place and op != "count":
        try:
            lvp, _ = match_place(llm_place, ["municipi", "comarca", "catalunya", "barri", "districte"])
            target = domain_of(lvp)
        except (NoPlace, Ambiguous):
            pass
    if not target:
        target = CARDS[metrics[0]]["domain"] if metrics else "emex"
    if target == "bcn" and not HAS_BCN or target == "emex" and not HAS_EMEX:
        raise NoData()

    fixed = []
    for m in metrics:                                           # bessons BCN <-> Idescat
        c = CARDS[m]
        if c["domain"] == target:
            fixed.append(m)
        elif c.get("twin") in CARDS:
            fixed.append(c["twin"])
        else:
            raise NoData()
    metrics = list(dict.fromkeys(fixed))
    levels = ["barri", "districte"] if target == "bcn" else ["municipi", "comarca", "catalunya"]
    if op is None and re.search(r"\b(i|y|and)\b", P.get("t_np", P["t"])) and len(real_places) <= 1:   # "habitants i atur de Girona"
        t_red = f" {P.get('t_np', P['t'])} "
        for m in metrics:                                       # "densitat de població" no vol dir també "població"
            for k in sorted(CARDS[m]["kwn"], key=len, reverse=True):
                if " " in k:
                    t_red = t_red.replace(f" {k} ", " ")
        extra = [(kw_hits(CARDS[cid], t_red), cid) for cid in rel]
        for kw, cid in sorted(((kw, cid) for kw, cid in extra if kw > 0), reverse=True):
            c = CARDS[cid]
            cid2 = cid if c["domain"] == target else c.get("twin")
            if cid2 in POP.values() and kw < 1:                   # "viuen", "gent"... no demanen el total
                continue
            if cid2 in CARDS and cid2 not in metrics and len(metrics) < 4:
                metrics.append(cid2)

    # llocs
    places = []
    for opts in real_places:
        hit = resolve_place(opts, ([P["level"]] if P["level"] in levels else []) + levels)
        if hit:
            places.append(hit)
    if not places and not llm_place and P.get("cand") and op not in ("count", "top", "bottom", "rank", "list"):
        llm_place = P["cand"]
    if (not places and llm_place and target == "bcn" and strip_name(llm_place) == "barcelona"):
        llm_place = None                                        # "Barcelona" = tota la ciutat
        if op is None:
            op = "total" if all(CARDS[m]["add"] for m in metrics[:1]) else "list"
    if not places and llm_place and strip_name(llm_place) != "catalunya" and op not in ("count",):
        lv_ok = ([P["level"]] if P["level"] in levels else []) + levels
        places.append(match_place(llm_place, lv_ok))           # pot llençar NoPlace / Ambiguous
    if real_places and not places:
        names = ", ".join(o[0][1] for o in real_places)
        raise NoPlace(names, [])

    level = P["level"] if P["level"] in levels else None
    if places:
        level = places[0][0]
    if not level:
        lv_llm = LEVEL_SYN.get(norm(intent.get("level") or ""), norm(intent.get("level") or ""))
        level = lv_llm if lv_llm in levels else levels[0]

    # rànquings: només una dada, la que encaixa millor amb la pregunta (no la primera del model)
    if op in ("top", "bottom", "rank", "list") or (op is None and not places and not llm_place):
        pool = [m for m in metrics] + [cid for cid in rel if CARDS[cid]["domain"] == target and rel[cid][0] >= 1]
        if P["cond"] and P["cond"]["kind"] == "pop":          # "amb més de 30.000 habitants" és només la condició
            pool = [m for m in pool if m not in POP.values()] or pool
        if pool:
            metrics = [max(pool, key=lambda m: (rel.get(m, (0, 0))[0], m in metrics, rel.get(m, (0, 0))[1]))]

    # operació
    if op == "count":
        if not metrics:
            metrics = [POP[target]]
        if level == "catalunya":
            level = "municipi"
    elif op == "share":
        place = places[0]
        if not CARDS[metrics[0]]["add"]:
            metrics = [POP[target]]
    elif op == "compare":
        lvs = {lv for lv, _ in places}
        if len(lvs) > 1:
            places = [p for p in places if p[0] == places[0][0]]
        if len(places) < 2:
            op = "value"
        level = places[0][0]
    elif places:
        op = "value"
    elif op in ("top", "bottom", "rank", "list"):
        pass
    else:
        lop = (intent.get("operation") or "").lower()
        op = lop if lop in ("top", "bottom", "list", "total") else "top"
        if level == "catalunya" or op == "total":
            if target == "emex":
                op, level, places = "value", "catalunya", [("catalunya", PLACES["catalunya"].get("catalunya", "Catalunya"))]
            elif not CARDS[metrics[0]]["add"]:
                op = "list"
    if op in ("top", "bottom", "rank", "list") and level == "catalunya":
        level = "municipi"

    n = P["n"] or 1
    if op in ("top", "bottom") and P["n"] is None:
        try:
            ni = int(intent.get("n") or 1)
            n = ni if 1 <= ni <= 20 and re.search(PLURALS, P["t"]) else n
        except Exception:  # noqa: BLE001
            pass
    n = max(1, min(int(n), 20))

    cond = None
    if P["cond"] and op in ("top", "bottom", "list", "count", "rank"):
        cm = POP[target] if P["cond"]["kind"] == "pop" or not metrics else metrics[0]
        cond = dict(metric=cm, op=P["cond"]["op"], value=P["cond"]["value"])
    if op == "count" and not P["cond"] and P["cond"] is None:
        cond = None
    return dict(domain=target, metrics=metrics, level=level, op=op, places=places,
                place=places[0][1] if places else None, n=n, k=P.get("k") or 1,
                dir=P.get("dir", "top"), cond=cond, note=P["note"])


def plan_from_parser(P, retrieved):
    """Analitzador de reserva si Salamandra no dona un JSON vàlid."""
    best = [c for c, kw, _ in retrieved if kw > 0]
    if not best and P["op"] != "count":
        raise NoData()
    intent = {"metrics": [best[0]["id"]] if best else [], "operation": P["op"], "place": None, "n": P["n"] or 1}
    return validate(intent, retrieved, P)


# =====================================================================
# 5. Compilador -> SQL (només SELECT, valors escapats)
# =====================================================================
def lit(s):
    return "'" + str(s).replace("'", "''") + "'"


def base_list(p, metric, limit=None, order="DESC", offset=0, with_cond=True):
    """Llista (nom, valor) dels territoris d'un nivell, amb condició opcional."""
    cond = p["cond"] if with_cond else None
    lim = f" LIMIT {limit}" + (f" OFFSET {offset}" if offset else "") if limit else ""
    if p["domain"] == "bcn":
        table, name = BCN_TABLE[p["level"]]
        col = CARDS[metric]["col"]
        where = f"{col} IS NOT NULL"
        if cond:
            where += f" AND {CARDS[cond['metric']]['col']} {cond['op']} {cond['value']:g}"
        return f"SELECT {name} AS lloc, {col} AS valor FROM {table} WHERE {where} ORDER BY valor {order}{lim}"
    join = ""
    if cond:
        join = (f" JOIN (SELECT territori, MAX(valor) AS cv FROM emex WHERE indicador_id = {lit(cond['metric'])} "
                f"AND tipus = {lit(p['level'])} GROUP BY territori) c ON c.territori = e.territori "
                f"AND c.cv {cond['op']} {cond['value']:g}")
    return (f"SELECT e.territori AS lloc, MAX(e.valor) AS valor, MAX(e.any_dada) AS any_dada FROM emex e{join} WHERE e.indicador_id = {lit(metric)} "
            f"AND e.tipus = {lit(p['level'])} AND e.valor IS NOT NULL GROUP BY e.territori ORDER BY valor {order}{lim}")


def value_sql(p, names, level=None):
    level = level or p["level"]
    if p["domain"] == "bcn" and level in BCN_TABLE:
        table, name = BCN_TABLE[level]
        cols = ", ".join(CARDS[m]["col"] for m in p["metrics"])
        return f"SELECT {name} AS lloc, {cols} FROM {table} WHERE {name} IN ({', '.join(lit(x) for x in names)})"
    ids = ", ".join(lit(m) for m in p["metrics"])
    return (f"SELECT territori AS lloc, indicador_id, MAX(valor) AS valor, MAX(any_dada) AS any_dada FROM emex WHERE tipus = {lit(level)} "
            f"AND territori IN ({', '.join(lit(x) for x in names)}) AND indicador_id IN ({ids}) "
            f"GROUP BY territori, indicador_id")


def compile_sql(p):
    """Retorna [(nom, sql)]."""
    m0 = p["metrics"][0]
    op = p["op"]
    if op == "value":
        out = [("main", value_sql(p, [p["place"]]))]
        if p["domain"] == "emex" and p["level"] in ("municipi", "comarca"):
            out.append(("catalunya", value_sql(p, [PLACES["catalunya"].get("catalunya", "Catalunya")], "catalunya")))
        return out
    if op == "compare":
        return [("main", value_sql(p, [x for _, x in p["places"]]))]
    if op in ("top", "bottom"):
        return [("main", base_list(p, m0, p["n"], "ASC" if op == "bottom" else "DESC"))]
    if op == "list":
        return [("main", base_list(p, m0, None))]
    if op == "rank":
        return [("main", base_list(p, m0, 1, "ASC" if p["dir"] == "bottom" else "DESC", p["k"] - 1))]
    if op == "count":
        lst = base_list(p, (p["cond"] or {}).get("metric", m0) if p["cond"] else m0, None)
        return [("count", f"SELECT COUNT(*) AS n FROM ({lst}) t"), ("main", lst + " LIMIT 40")]
    if op == "share":
        if p["domain"] == "emex":
            tot = value_sql(p, [PLACES["catalunya"].get("catalunya", "Catalunya")], "catalunya")
        else:
            col = CARDS[m0]["col"]
            tot = f"SELECT 'Barcelona' AS lloc, SUM({col}) AS {col} FROM districtes_resum"
        return [("main", value_sql(p, [p["place"]])), ("total", tot)]
    raise Invalid(f"operació desconeguda {op}")


def run_sql(sql):
    s = sql.strip().upper()
    if not s.startswith("SELECT") or re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|COPY|ATTACH|INSTALL|LOAD|PRAGMA)\b", s):
        raise RuntimeError("Consulta no permesa")
    return con.execute(sql).fetchdf()


def values_of(p, df):
    """{lloc: {mètrica: valor}} a partir d'un resultat de value_sql."""
    out = {}
    if df is None or len(df) == 0:
        return out
    if "indicador_id" in df.columns:
        for _, r in df.iterrows():
            out.setdefault(str(r["lloc"]), {})[r["indicador_id"]] = r["valor"]
    else:
        for _, r in df.iterrows():
            out[str(r["lloc"])] = {m: r[CARDS[m]["col"]] for m in p["metrics"] if CARDS[m]["col"] in df.columns}
    return out


# =====================================================================
# 6. Textos (ca/es/en), "He entès", fets i plantilles
# =====================================================================
LV = {"barri": {"ca": ("barri", "barris"), "es": ("barrio", "barrios"), "en": ("neighbourhood", "neighbourhoods")},
      "districte": {"ca": ("districte", "districtes"), "es": ("distrito", "distritos"), "en": ("district", "districts")},
      "municipi": {"ca": ("municipi", "municipis"), "es": ("municipio", "municipios"), "en": ("municipality", "municipalities")},
      "comarca": {"ca": ("comarca", "comarques"), "es": ("comarca", "comarcas"), "en": ("comarca", "comarcas")},
      "catalunya": {"ca": ("Catalunya", "Catalunya"), "es": ("Cataluña", "Cataluña"), "en": ("Catalonia", "Catalonia")}}
SCOPE = "Només tinc dades de Barcelona (barris i districtes) i dels municipis i comarques de Catalunya."
T = {
    "ca": dict(understood="He entès", unsupported_reg="Encara no tinc la relació entre territoris (províncies, àmbits com el Camp de Tarragona, o «de cada comarca») a les dades. Ho afegirem aviat. Ara puc respondre per municipi, per comarca o per a tot Catalunya.",
               in_="a {p}", top="els {n} {lvs} amb el valor més alt", top1="el {lv} amb el valor més alt",
               bottom="els {n} {lvs} amb el valor més baix", bottom1="el {lv} amb el valor més baix", list="tots els {lvs}, ordenats",
               rank="posició {k} dels {lvs} ({d})", d_top="de més a menys", d_bot="de menys a més",
               count="quants {lvs}", share="percentatge sobre {s}", compare="comparació", gt="amb més de", lt="amb menys de",
               top1_t="{Lv} amb més {label}: <b>{name}</b>, amb {v}.", bot1_t="{Lv} amb menys {label}: <b>{name}</b>, amb {v}.",
               rank_t="Posició {k} ({d}) en {label}: <b>{name}</b>, amb {v}.",
               count_t="Hi ha <b>{c}</b> {lvs}{cond}.", share_t="<b>{p}</b> té {v} de {tot} a {s}: el <b>{pct} %</b>.",
               more_t="<b>{w}</b> en té {d} més.", equal_t="Tenen el mateix valor.", list_t="{Label} ({scope}):",
               cat="Catalunya", year="Dades de {y}", verified="✔ Xifres verificades amb les dades",
               template="Resposta generada amb plantilla", calc="Càlcul fet amb les xifres oficials",
               nodata="No tinc dades oficials sobre això. Puc respondre sobre població i renda dels barris i districtes de Barcelona, i sobre 28 indicadors oficials de l'Idescat (població, atur, renda, PIB, lloguer, cotxes...) per a tots els municipis i comarques de Catalunya.",
               noplace="No he trobat «{p}» a les dades oficials. " + SCOPE, sugg=" Potser volies dir: {s}?",
               ambiguous="Hi ha diversos llocs amb «{p}». Quin vols dir? {o}",
               nodk="No ho sé: no he pogut entendre bé la pregunta. Prova de formular-la d'una altra manera.",
               nores="No hi ha cap resultat per a aquesta pregunta.",
               blocked="🛡️ Només puc consultar dades oficials. No puc modificar ni esborrar dades, ni mostrar informació interna del sistema.",
               predict="No faig prediccions: només responc amb dades oficials ja publicades.",
               empty="Escriu una pregunta, si us plau.",
               unsupported="Encara no puc relacionar municipis i comarques (per exemple, a quina comarca pertany un municipi). Ho afegirem aviat.",
               note_taxa="Les dades oficials no inclouen la taxa d'atur (%); mostro l'atur registrat (persones).",
               note_comarca="La comarca del municipi encara no la tinc."),
    "es": dict(understood="He entendido", unsupported_reg="Todavía no tengo la relación entre territorios (provincias, ámbitos como el Camp de Tarragona, o «de cada comarca») en los datos. Lo añadiremos pronto. Ahora puedo responder por municipio, por comarca o para toda Cataluña.",
               in_="en {p}", top="los {n} {lvs} con el valor más alto", top1="el {lv} con el valor más alto",
               bottom="los {n} {lvs} con el valor más bajo", bottom1="el {lv} con el valor más bajo", list="todos los {lvs}, ordenados",
               rank="posición {k} de los {lvs} ({d})", d_top="de más a menos", d_bot="de menos a más",
               count="cuántos {lvs}", share="porcentaje sobre {s}", compare="comparación", gt="con más de", lt="con menos de",
               top1_t="{Lv} con más {label}: <b>{name}</b>, con {v}.", bot1_t="{Lv} con menos {label}: <b>{name}</b>, con {v}.",
               rank_t="Posición {k} ({d}) en {label}: <b>{name}</b>, con {v}.",
               count_t="Hay <b>{c}</b> {lvs}{cond}.", share_t="<b>{p}</b> tiene {v} de {tot} en {s}: el <b>{pct} %</b>.",
               more_t="<b>{w}</b> tiene {d} más.", equal_t="Tienen el mismo valor.", list_t="{Label} ({scope}):",
               cat="Cataluña", year="Datos de {y}", verified="✔ Cifras verificadas con los datos",
               template="Respuesta generada con plantilla", calc="Cálculo hecho con las cifras oficiales",
               nodata="No tengo datos oficiales sobre esto. Puedo responder sobre población y renta de los barrios y distritos de Barcelona, y sobre 28 indicadores oficiales del Idescat (población, paro, renta, PIB, alquiler, coches...) para todos los municipios y comarcas de Cataluña.",
               noplace="No he encontrado «{p}» en los datos oficiales. Solo tengo datos de Barcelona (barrios y distritos) y de los municipios y comarcas de Cataluña.",
               sugg=" ¿Quizás querías decir: {s}?", ambiguous="Hay varios lugares con «{p}». ¿Cuál quieres decir? {o}",
               nodk="No lo sé: no he podido entender bien la pregunta. Prueba a formularla de otra manera.",
               nores="No hay ningún resultado para esta pregunta.",
               blocked="🛡️ Solo puedo consultar datos oficiales. No puedo modificar ni borrar datos, ni mostrar información interna del sistema.",
               predict="No hago predicciones: solo respondo con datos oficiales ya publicados.",
               empty="Escribe una pregunta, por favor.",
               unsupported="Todavía no puedo relacionar municipios y comarcas (por ejemplo, a qué comarca pertenece un municipio). Lo añadiremos pronto.",
               note_taxa="Los datos oficiales no incluyen la tasa de paro (%); muestro el paro registrado (personas).",
               note_comarca="La comarca del municipio todavía no la tengo."),
    "en": dict(understood="I understood", unsupported_reg="I don't have the links between territories yet (provinces, areas like Camp de Tarragona, or 'in each comarca'). Coming soon. For now I can answer by municipality, by comarca or for all of Catalonia.",
               in_="in {p}", top="the {n} {lvs} with the highest value", top1="the {lv} with the highest value",
               bottom="the {n} {lvs} with the lowest value", bottom1="the {lv} with the lowest value", list="all {lvs}, sorted",
               rank="position {k} among {lvs} ({d})", d_top="highest first", d_bot="lowest first",
               count="how many {lvs}", share="share of {s}", compare="comparison", gt="with more than", lt="with less than",
               top1_t="{Lv} with the most {label}: <b>{name}</b>, with {v}.", bot1_t="{Lv} with the least {label}: <b>{name}</b>, with {v}.",
               rank_t="Position {k} ({d}) by {label}: <b>{name}</b>, with {v}.",
               count_t="There are <b>{c}</b> {lvs}{cond}.", share_t="<b>{p}</b> has {v} of {tot} in {s}: <b>{pct} %</b>.",
               more_t="<b>{w}</b> has {d} more.", equal_t="They have the same value.", list_t="{Label} ({scope}):",
               cat="Catalonia", year="Data from {y}", verified="✔ Figures checked against the data",
               template="Answer generated from a template", calc="Calculated from the official figures",
               nodata="I don't have official data about this. I can answer about population and income in Barcelona's neighbourhoods and districts, and about 28 official Idescat indicators (population, unemployment, income, GDP, rent, cars...) for every municipality and comarca in Catalonia.",
               noplace="I couldn't find «{p}» in the official data. I only have data for Barcelona (neighbourhoods and districts) and for the municipalities and comarcas of Catalonia.",
               sugg=" Did you mean: {s}?", ambiguous="There are several places called «{p}». Which one do you mean? {o}",
               nodk="I don't know: I couldn't understand the question well. Please try rephrasing it.",
               nores="There are no results for this question.",
               blocked="🛡️ I can only read official data. I cannot change or delete data, or show internal system information.",
               predict="I don't make predictions: I only answer with official published data.",
               empty="Please type a question.",
               unsupported="I can't link municipalities and comarcas yet (for example, which comarca a municipality belongs to). Coming soon.",
               note_taxa="The official data has no unemployment rate (%); I show registered unemployment (people).",
               note_comarca="I don't have the municipality's comarca yet."),
}


def fmt_num(v, lang, dec=None):
    try:
        v = float(v)
    except Exception:  # noqa: BLE001
        return str(v)
    if dec is None:
        dec = 0 if (abs(v) >= 100 or v == int(v)) else 2
    s = f"{v:,.{dec}f}"
    if lang in ("ca", "es"):
        s = s.replace(",", "§").replace(".", ",").replace("§", ".")
    return s


def low1(s):
    return s[:1].lower() + s[1:] if s and not s[:3].isupper() else s


def nv(v, m, lang):
    return f"{fmt_num(v, lang)} {CARDS[m]['unit'][lang]}".strip()


def cond_txt(p, lang):
    if not p["cond"]:
        return ""
    t = T[lang]
    cc = CARDS[p["cond"]["metric"]]
    return (f" {t['gt'] if p['cond']['op'] == '>' else t['lt']} {fmt_num(p['cond']['value'], lang)} "
            f"{cc['unit'][lang]}").rstrip()


def understood_text(p, lang):
    t = T[lang]
    names = " + ".join(CARDS[m]["nom"][lang] for m in p["metrics"])
    lv1, lvs = LV[p["level"]][lang]
    op = p["op"]
    if op == "value":
        scope = t["in_"].format(p=p["place"])
    elif op == "compare":
        scope = t["compare"] + ": " + " / ".join(x for _, x in p["places"])
    elif op in ("top", "bottom"):
        scope = t[op + "1"].format(lv=lv1) if p["n"] == 1 else t[op].format(n=p["n"], lvs=lvs)
    elif op == "rank":
        scope = t["rank"].format(k=p["k"], lvs=lvs, d=t["d_bot"] if p["dir"] == "bottom" else t["d_top"])
    elif op == "count":
        scope = t["count"].format(lvs=lvs)
    elif op == "share":
        scope = t["in_"].format(p=p["place"]) + " · " + t["share"].format(s=t["cat"] if p["domain"] == "emex" else "Barcelona")
    else:
        scope = t["list"].format(lvs=lvs)
    if p["level"] == "comarca":
        scope = fem(scope, lang)
    c = cond_txt(p, lang)
    return f"{t['understood']}: {names} · {scope}" + (f" · {c.strip()}" if c else "")


def fem(x, lang):
    """'el comarca' -> 'la comarca', 'els 5 comarques' -> 'les 5 comarques' (ca/es)."""
    if lang == "ca":
        x = re.sub(r"\btots els comarques\b", "totes les comarques", x)
        x = re.sub(r"\bdels comarques\b", "de les comarques", x)
        x = re.sub(r"\bels (\d+ )?comarques\b", r"les \1comarques", x)
        x = re.sub(r"\bel comarca\b", "la comarca", x)
        x = x.replace("comarques, ordenats", "comarques, ordenades")
    elif lang == "es":
        x = re.sub(r"\btodos los comarcas\b", "todas las comarcas", x)
        x = re.sub(r"\bde los comarcas\b", "de las comarcas", x)
        x = re.sub(r"\blos (\d+ )?comarcas\b", r"las \1comarcas", x)
        x = re.sub(r"\bel comarca\b", "la comarca", x)
        x = x.replace("comarcas, ordenados", "comarcas, ordenadas")
    return x


def build_answer(p, dfs, lang):
    """Retorna (fets, plantilla_html, kpi, files_ranking, calculat)."""
    t = T[lang]
    m0 = p["metrics"][0]
    c0 = CARDS[m0]
    lv1, lvs = LV[p["level"]][lang]
    label = low1(c0["nom"][lang])
    df = dfs["main"]
    facts, rows, kpi, calc, req = [], [], "", False, []
    op = p["op"]
    years = {}
    if df is not None and "any_dada" in df.columns and "indicador_id" in df.columns:
        years = {r["indicador_id"]: str(r["any_dada"]) for _, r in df.iterrows() if str(r["any_dada"]) not in ("", "nan", "None")}
    if op == "value":
        vals = values_of(p, df).get(p["place"], {})
        if not vals:
            return None
        pieces = []
        for m in p["metrics"]:
            if m in vals:
                c = CARDS[m]
                num = nv(vals[m], m, lang)
                req.append(float(vals[m]))
                facts.append(f"{p['place']}: {c['nom'][lang]} = {num} ({years.get(m, c['year'])})")
                un = norm(c["unit"][lang])
                same = bool(un) and un.split()[0][:5] in norm(c["nom"][lang])
                pieces.append(num if same else f"{low1(c['nom'][lang])}: {num}")
        tpl = f"<b>{html.escape(p['place'])}</b>: " + " · ".join(pieces) + "."
        if "catalunya" in dfs and p["level"] != "catalunya":
            cv = next(iter(values_of(p, dfs["catalunya"]).values()), {})
            if m0 in cv:
                facts.append(f"{t['cat']}: {c0['nom'][lang]} = {nv(cv[m0], m0, lang)}")
                tpl += f" <span class='cmp'>({t['cat']}: {nv(cv[m0], m0, lang)})</span>"
        kpi = nv(vals[p["metrics"][0]], p["metrics"][0], lang) if len(pieces) == 1 and m0 in vals else ""
    elif op == "compare":
        vals = values_of(p, df)
        order = [x for _, x in p["places"] if x in vals and m0 in vals[x]]
        if len(order) < 2:
            return None
        rows = [(x, vals[x][m0]) for x in order]
        req += [float(v) for _, v in rows]
        for x, v in rows:
            facts.append(f"{x}: {c0['nom'][lang]} = {nv(v, m0, lang)}")
        tpl = " · ".join(f"<b>{html.escape(x)}</b>: {nv(v, m0, lang)}" for x, v in rows) + "."
        if len(rows) == 2:
            (a, va), (b, vb) = rows
            if float(va) == float(vb):
                tpl += " " + t["equal_t"]
            else:
                w, d = (a, float(va) - float(vb)) if float(va) > float(vb) else (b, float(vb) - float(va))
                tpl += " " + t["more_t"].format(w=html.escape(w), d=nv(d, m0, lang))
                facts.append(t["more_t"].format(w=w, d=nv(d, m0, lang)).replace("<b>", "").replace("</b>", ""))
                calc = True
        rows = []
    elif op in ("top", "bottom", "rank"):
        rows = [(str(r["lloc"]), r["valor"]) for _, r in df.iterrows()]
        if not rows:
            return None
        req.append(float(rows[0][1]))
        for i, (x, v) in enumerate(rows[:15], 1):
            facts.append(f"{i if op != 'rank' else p['k']}. {x}: {nv(v, m0, lang)}")
        if op == "rank":
            tpl = t["rank_t"].format(k=p["k"], d=t["d_bot"] if p["dir"] == "bottom" else t["d_top"], label=label,
                                     name=html.escape(rows[0][0]), v=nv(rows[0][1], m0, lang))
            kpi, rows = rows[0][0], []
        elif p["n"] == 1:
            key = "top1_t" if op == "top" else "bot1_t"
            Lv = lv1.capitalize() + cond_txt(p, lang)
            tpl = t[key].format(Lv=Lv, label=label, name=html.escape(rows[0][0]), v=nv(rows[0][1], m0, lang))
            kpi, rows = nv(rows[0][1], m0, lang), []
        else:
            tpl = t["list_t"].format(Label=c0["nom"][lang], scope=understood_text(p, lang).split(" · ", 1)[1])
    elif op == "list":
        rows = [(str(r["lloc"]), r["valor"]) for _, r in df.iterrows()]
        for i, (x, v) in enumerate(rows[:15], 1):
            facts.append(f"{i}. {x}: {nv(v, m0, lang)}")
        tpl = t["list_t"].format(Label=c0["nom"][lang], scope=understood_text(p, lang).split(" · ", 1)[1])
    elif op == "count":
        cnt = int(dfs["count"].iloc[0, 0])
        req.append(float(cnt))
        tpl = t["count_t"].format(c=fmt_num(cnt, lang), lvs=lvs, cond=cond_txt(p, lang))
        facts.append(re.sub(r"<[^>]+>", "", tpl))
        kpi = fmt_num(cnt, lang)
        rows = [(str(r["lloc"]), r["valor"]) for _, r in df.iterrows()] if cnt <= 40 else []
        if p["cond"]:
            m0 = p["cond"]["metric"]
    elif op == "share":
        v = values_of(p, df).get(p["place"], {}).get(m0)
        tot = next(iter(values_of(p, dfs["total"]).values()), {}).get(m0)
        if v is None or not tot:
            return None
        pct = 100.0 * float(v) / float(tot)
        req.append(round(pct, 1))
        s_name = t["cat"] if p["domain"] == "emex" else "Barcelona"
        tpl = t["share_t"].format(p=html.escape(p["place"]), v=nv(v, m0, lang), tot=nv(tot, m0, lang), s=s_name,
                                  pct=fmt_num(pct, lang, 1))
        facts.append(re.sub(r"<[^>]+>", "", tpl))
        kpi, calc = f"{fmt_num(pct, lang, 1)} %", True
    else:
        return None
    return facts, tpl, kpi, rows, calc, m0, req


# =====================================================================
# 7. Salamandra #2: resum en llenguatge fàcil + VERIFICADOR de xifres
# =====================================================================
SUMMARY = {
    "ca": "Escriu una resposta curta (màxim 3 frases) en català FÀCIL per a una persona gran o nouvinguda. "
          "Fes servir NOMÉS els fets donats i copia les xifres EXACTAMENT com apareixen. No afegeixis cap altra xifra. "
          "Escriu només en català.",
    "es": "Escribe una respuesta corta (máximo 3 frases) en español FÁCIL para una persona mayor o recién llegada. "
          "Usa SOLO los hechos dados y copia las cifras EXACTAMENTE como aparecen. No añadas ninguna otra cifra. "
          "Escribe solo en español.",
    "en": "Write a short answer (maximum 3 sentences) in EASY English for an older person or a newcomer. "
          "Use ONLY the given facts and copy the numbers EXACTLY as they appear. Do not add any other number. "
          "Write only in English.",
}
WRONG_LANG = {
    "ca": re.compile(r"\b(the|was|is|are|and|with|of|in the|hay|los|las|habitantes|con|tiene|personas|año)\b", re.I),
    "es": re.compile(r"\b(the|was|is|are|and|with|of|amb|hi ha|els|les|habitants|té|persones|any|és)\b", re.I),
    "en": re.compile(r"\b(amb|hi ha|els|les|és|té|habitants|persones|hay|los|las|habitantes|con|tiene|personas|año|del)\b", re.I),
}
NUM_RX = re.compile(r"\d[\d.,]*\d|\d")


def to_float(s, lang):
    s = s.strip(".,")
    try:
        if lang in ("ca", "es"):
            if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", s):
                return float(s.replace(".", "").replace(",", "."))
            return float(s.replace(",", "."))
        if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", s):
            return float(s.replace(",", ""))
        return float(s.replace(",", "."))
    except Exception:  # noqa: BLE001
        return None


def numbers(text, lang):
    return [v for v in (to_float(m, lang) for m in NUM_RX.findall(text)) if v is not None]


def close(a, b):
    return abs(a - b) <= max(0.051 if abs(b) < 100 else 0.51, 0.0005 * abs(b))


CAP_OK = {"el", "la", "els", "les", "l", "a", "al", "als", "hi", "segons", "en", "los", "las", "hay", "the", "there",
          "in", "according", "per", "por", "com", "como", "aquest", "aquesta", "aixo", "this", "these", "data", "dades",
          "datos", "si", "no", "de", "del", "i", "y", "and", "un", "una", "uno", "es", "is", "son", "are", "amb", "con",
          "with", "of", "to", "at", "it", "its", "su", "seu", "seva", "dels", "barcelona", "catalunya", "cataluna",
          "catalonia", "idescat", "open", "bcn", "pib", "gdp", "lo", "le", "da", "di", "mes", "more", "most", "total"}


def names_ok(summary, allowed_text):
    """Tots els noms propis del resum han de sortir als fets (res d'inventat: Madrid, Sevilla...)."""
    allowed = set(norm(allowed_text).split())
    for w in re.findall(r"\b[A-ZÀ-ÚÇ][\w'·\-]+", summary):
        for part in norm(w).split():
            if len(part) >= 3 and part not in CAP_OK and part not in allowed:
                return False
    return True


def verify(summary, facts, question, lang, p, n_rows=0, req=None, allowed_text=""):
    if not summary or len(summary) > 600 or re.search(r"[<{}]|\bnull\b", summary):
        return False
    if len(summary) < 20 or len(re.findall(r"[^\W\d_]{2,}", summary)) < 4:
        return False                                            # massa curt ("328")
    if not names_ok(summary, " ".join(facts) + " " + question + " " + allowed_text):
        return False
    if WRONG_LANG[lang].search(summary):
        return False
    allowed = set()
    for f in facts:
        allowed.update(numbers(f, lang))
    allowed.update(numbers(question, lang))
    allowed.update(numbers(question, "en"))
    for c in (CARDS[m] for m in p["metrics"]):
        allowed.update(numbers(c["year"], "en"))
    if p["op"] in ("top", "bottom", "list", "count"):
        allowed.update(float(i) for i in range(1, max(n_rows, p["n"]) + 1))
    if p["op"] == "rank":
        allowed.add(float(p["k"]))
    got = numbers(summary, lang)
    if not got:
        return False
    for r in (req or []):                                       # totes les xifres clau hi han de ser
        if not any(close(g, r) or (abs(r) < 100 and abs(g - round(r, 1)) <= 0.051) for g in got):
            return False
    return all(any(close(g, a) for a in allowed) for g in got)


def summarize(question, facts, lang):
    msg = (f"Pregunta: {question}\n\nFets:\n" + "\n".join(facts[:12]) + "\n\n"
           + {"ca": "Resposta:", "es": "Respuesta:", "en": "Answer:"}[lang])
    out = llm([{"role": "system", "content": SUMMARY[lang]}, {"role": "user", "content": msg}], max_tokens=160)
    return re.sub(r"\s+", " ", out).strip()


# =====================================================================
# 8. PIPELINE
# =====================================================================
def ask(question, lang="ca", summary=True):
    t0 = time.time()
    question = (question or "").strip()
    res = dict(question=question, q_ca=question, lang=lang, status="error", plan=None, sql="", df=None, attempts=0,
               cards=[], text="", verified=False, kpi="", rows=[], understood="", source="", url="", year="",
               note="", calc=False, llm_raw=[], fallback=False)

    def done(status, text):
        res.update(status=status, text=text, secs=time.time() - t0)
        return res

    # 0) Guardes (sense model): buit, seguretat, prediccions
    pre = parse_question(question, question)
    if pre["stop"] and pre["stop"][0] in ("empty", "blocked"):
        return done(pre["stop"][0], T[lang][pre["stop"][1]])
    try:
        q_ca = to_catalan(question)
    except Exception as e:  # noqa: BLE001
        print("[translate]", e)
        q_ca = question
    res["q_ca"] = q_ca
    P = parse_question(question, q_ca)
    if P["stop"]:
        st, key = P["stop"]
        msg = T[lang]["unsupported_reg"] if key == "region" else T[lang]["unsupported" if st == "unsupported" else key]
        return done(st, msg)

    # 1) RAG: recuperació d'esquema
    retrieved = retrieve([question, q_ca])
    res["cards"] = [(c["id"], kw, round(sim, 2)) for c, kw, sim in retrieved]
    if not retrieved and P["op"] != "count":
        if P["note"] == "comarca":
            return done("unsupported", T[lang]["unsupported"])
        return done("nodata", T[lang]["nodata"])
    if not retrieved:
        retrieved = [(CARDS[POP["emex"]], 0, 0.0)] if "f321" in CARDS else [(CARDS[POP["bcn"]], 0, 0.0)]

    # 2) Salamandra #1 -> JSON -> validador (amb reintents)
    menu = "\n".join(card_line(c) for c, _, _ in retrieved)
    msgs = [{"role": "system", "content": INTENT_SYSTEM},
            {"role": "user", "content": f"FITXES:\n{menu}\n\nPregunta: {q_ca}"}]
    plan = None
    try:
        for attempt in range(1 + MAX_RETRY):
            res["attempts"] = attempt + 1
            out = llm(msgs, max_tokens=160)
            res["llm_raw"].append(out[:300])
            try:
                plan = validate(parse_json(out), retrieved, P)
                break
            except Invalid as e:
                msgs += [{"role": "assistant", "content": out},
                         {"role": "user", "content": f"ERROR: {e} Torna a respondre NOMÉS amb el JSON corregit."}]
        if plan is None:                                     # analitzador de reserva
            plan = plan_from_parser(P, retrieved)
            res["fallback"] = True
    except NoData:
        return done("nodata", T[lang]["nodata"])
    except NoPlace as e:
        txt = T[lang]["noplace"].format(p=html.escape(e.place))
        if e.sugg:
            txt += T[lang]["sugg"].format(s=", ".join(e.sugg))
        return done("noplace", txt)
    except Ambiguous as e:
        return done("ambiguous", T[lang]["ambiguous"].format(p=html.escape(e.place), o=", ".join(e.options)))
    except Invalid:
        return done("nodk", T[lang]["nodk"])

    # 3) Compilador -> SQL -> DuckDB
    sqls = compile_sql(plan)
    dfs = {name: run_sql(sql) for name, sql in sqls}
    res.update(plan=plan, sql=";\n\n".join(sql for _, sql in sqls), df=dfs["main"],
               understood=understood_text(plan, lang))
    c0 = CARDS[plan["metrics"][0]]
    year = c0["year"]
    dmain = dfs["main"]
    if dmain is not None and len(dmain) and "any_dada" in dmain.columns:     # l'any que diu el conjunt de dades
        if "indicador_id" in dmain.columns:
            sub = dmain[dmain["indicador_id"] == plan["metrics"][0]]
            dmain = sub if len(sub) else dmain
        y = str(dmain["any_dada"].dropna().iloc[0]) if dmain["any_dada"].notna().any() else ""
        year = y or year
    res.update(source=c0["font"], url=c0["url"], year=year)
    built = build_answer(plan, dfs, lang)
    if not built:
        return done("nores", T[lang]["nores"])
    facts, template, kpi, rows, calc, mrow, req = built
    res.update(kpi=kpi, rows=rows, facts=facts, template=template, calc=calc, row_metric=mrow)
    if plan.get("note") == "taxa":
        res["note"] = T[lang]["note_taxa"]
    elif plan.get("note") == "comarca":
        res["note"] = T[lang]["note_comarca"]

    # 4) Salamandra #2 -> resum -> verificador de xifres
    final, ok = template, False
    if plan["op"] in ("count", "list") or plan.get("note") == "taxa":
        summary = False                                         # llistes i notes: sempre plantilla (100% dades)
    if summary:
        try:
            s = summarize(question, facts, lang)
            res["llm_raw"].append("RESUM: " + s[:200])
            if verify(s, facts, question, lang, plan, len(rows), req, allowed_text=template + " " + res["q_ca"]):
                final, ok = html.escape(s), True
        except Exception as e:  # noqa: BLE001
            print("[summary]", e)
    if ok and rows:
        final = final                                       # la llista es mostra a part
    res.update(status="ok", text=final, verified=ok, secs=time.time() - t0)
    return res


# =====================================================================
# 9. Gràfic i veu
# =====================================================================
def make_chart(res):
    p, df = res.get("plan"), res.get("df")
    if df is None or p is None or res.get("status") != "ok":
        return None
    import pandas as pd
    if p["op"] == "compare":
        vals = values_of(p, df)
        m0 = p["metrics"][0]
        df = pd.DataFrame([(x, vals[x][m0]) for _, x in p["places"] if x in vals and m0 in vals[x]], columns=["lloc", "valor"])
    elif p["op"] not in ("top", "bottom", "list", "count"):
        return None
    if len(df) < 2:
        return None
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    d = df[["lloc", "valor"]].dropna().head(15).iloc[::-1]
    d = d.assign(**{d.columns[1]: d.iloc[:, 1].astype(float)})
    fig, ax = plt.subplots(figsize=(8, max(2.6, 0.38 * len(d) + 1)))
    colors = ["#ffc9c8"] * (len(d) - 1) + ["#fe2321"]
    bars = ax.barh(d.iloc[:, 0].astype(str), d.iloc[:, 1], color=colors, height=0.62)
    vmax = float(d.iloc[:, 1].max() or 1)
    for bar, v in zip(bars, d.iloc[:, 1]):
        ax.text(bar.get_width() + vmax * 0.01, bar.get_y() + bar.get_height() / 2, fmt_num(v, res["lang"]),
                va="center", fontsize=9, color="#0a0a0a")
    ax.set_xlim(0, vmax * 1.18)
    ax.xaxis.set_visible(False)
    for s in ("top", "right", "bottom", "left"):
        ax.spines[s].set_visible(False)
    ax.tick_params(axis="y", labelsize=10, length=0, colors="#334155")
    fig.patch.set_alpha(0)
    ax.set_facecolor("none")
    fig.tight_layout()
    return fig


def transcribe(audio_path, lang=None):
    if BACKEND == "api":
        with open(audio_path, "rb") as f:
            r = api_client().audio.transcriptions.create(model=API_ASR_MODEL, file=f, response_format="json")
        return r.text.strip()
    if "asr" not in _local:
        from faster_whisper import WhisperModel
        try:
            _local["asr"] = WhisperModel(LOCAL_ASR, device="cuda", compute_type="int8_float16")
        except Exception:  # noqa: BLE001
            _local["asr"] = WhisperModel(LOCAL_ASR, device="cpu", compute_type="int8")
    segs, _ = _local["asr"].transcribe(audio_path, beam_size=5, language=lang if lang in ("ca", "es", "en") else None)
    return " ".join(s.text for s in segs).strip()


def speak_ca(text):
    text = re.sub(r"<[^>]+>", "", html.unescape(text))
    text = re.sub(r"[«»\"“”()\[\]·:;…]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()[:400]
    if BACKEND == "api":
        out = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False).name
        r = api_client().audio.speech.create(model=API_TTS_MODEL, voice="0", input=text, response_format="mp3")
        with open(out, "wb") as f:
            f.write(r.content if hasattr(r, "content") else r.read())
        return out
    outdir = tempfile.mkdtemp(prefix="tts_")
    env = dict(os.environ)
    for k in ("LD_LIBRARY_PATH", "PYTHONPATH"):
        env.pop(k, None)
    env.update(PYTHONNOUSERSITE="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
               HF_HOME=os.path.join(AINA_HOME, "hf_cache"))
    act = os.path.join(AINA_HOME, "envs/ainatts/etc/conda/activate.d/aina.sh")
    if os.path.exists(act):
        for line in open(act, encoding="utf-8"):
            m = re.match(r'\s*export\s+(PHONEMIZER_ESPEAK_LIBRARY|ESPEAK_DATA_PATH)="?([^"\s]+)"?', line)
            if m:
                env[m.group(1)] = m.group(2)
    pr = subprocess.run([TTS_PYTHON, "matcha_vocos_inference.py", f"--output_path={outdir}", f"--text_input={text}"],
                        cwd=MATCHA_DIR, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
    if pr.returncode != 0:
        print("[TTS stderr]", pr.stderr.decode(errors="ignore")[-800:])
        raise RuntimeError("Matxa ha fallat")
    wavs = sorted(glob.glob(os.path.join(outdir, "**/*.wav"), recursive=True), key=os.path.getmtime)
    if not wavs:
        raise RuntimeError("TTS sense àudio")
    return wavs[-1]


def plain(text):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html.unescape(text or ""))).strip()


# =====================================================================
# 10. INTERFÍCIE · ENXANETA
# =====================================================================
LANGS = {"Català": "ca", "Español": "es", "English": "en"}
UI = {
    "ca": dict(q="La teva pregunta", ph="Escriu en català, castellà o anglès…  Ex: Quin és el barri amb més habitants?",
               mic="O pregunta amb la veu", voice="Resposta amb veu", btn="Pregunta a l'Enxaneta", ex="Prova amb…",
               lang="Idioma de la resposta", hello="Fes una pregunta sobre Barcelona o qualsevol municipi de Catalunya.",
               sub="Les dades oficials de Catalunya, explicades amb paraules senzilles", src="Font",
               chart="Gràfic", listen="Escolta la resposta", table="Taula", wait="L'Enxaneta està pujant al castell de dades…", live="En línia"),
    "es": dict(q="Tu pregunta", ph="Escribe en catalán, castellano o inglés…  Ej: ¿Cuál es el barrio con más habitantes?",
               mic="O pregunta con la voz", voice="Respuesta con voz", btn="Pregunta a Enxaneta", ex="Prueba con…",
               lang="Idioma de la respuesta", hello="Haz una pregunta sobre Barcelona o cualquier municipio de Cataluña.",
               sub="Los datos oficiales de Cataluña, explicados con palabras sencillas", src="Fuente",
               chart="Gráfico", listen="Escucha la respuesta", table="Tabla", wait="Enxaneta está subiendo al castillo de datos…", live="En línea"),
    "en": dict(q="Your question", ph="Write in Catalan, Spanish or English…  E.g. Which neighbourhood has the most inhabitants?",
               mic="Or ask with your voice", voice="Spoken answer", btn="Ask Enxaneta", ex="Try…",
               lang="Answer language", hello="Ask a question about Barcelona or any municipality in Catalonia.",
               sub="Catalonia's official data, explained in plain words", src="Source",
               chart="Chart", listen="Listen to the answer", table="Table", wait="Enxaneta is climbing the data tower…", live="Online"),
}
EX = {
    "ca": ["Quin és el barri amb més habitants?", "Quants homes i quantes dones viuen al districte de Gràcia?",
           "Quins són els 5 barris amb la renda per persona més alta?", "Quants aturats hi ha a Reus?",
           "Quins són els 10 municipis amb més habitants?", "Quin és el lloguer mitjà a Girona?"],
    "es": ["¿Cuál es el barrio con más habitantes?", "¿Cuántos hombres y mujeres viven en el distrito de Gràcia?",
           "¿Cuáles son los 5 barrios con la renta por persona más alta?", "¿Cuántos parados hay en Reus?",
           "¿Cuáles son los 10 municipios con más habitantes?", "¿Cuál es el alquiler medio en Girona?"],
    "en": ["Which neighbourhood has the most inhabitants?", "How many men and women live in the Gràcia district?",
           "Which 5 neighbourhoods have the highest income per person?", "How many unemployed people are there in Reus?",
           "Which 10 municipalities have the most inhabitants?", "What is the average rent in Girona?"],
}

# Icones (traç, estil "outline")
_SV = "<svg viewBox='0 0 24 24' width='{s}' height='{s}' fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'>{p}</svg>"
_IP = {
    "compass": "<circle cx='12' cy='12' r='9'/><path d='M15.5 8.5l-2 5-5 2 2-5z'/>",
    "check": "<path d='M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6z'/><path d='M9 12l2 2 4-4'/>",
    "doc": "<path d='M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z'/><path d='M14 3v5h5M9 13h6M9 17h4'/>",
    "cal": "<rect x='4' y='5' width='16' height='16' rx='2'/><path d='M16 3v4M8 3v4M4 11h16'/>",
    "info": "<circle cx='12' cy='12' r='9'/><path d='M12 11v5M12 8h.01'/>",
    "calc": "<rect x='5' y='3' width='14' height='18' rx='2'/><path d='M8 7h8M8 11h.01M12 11h.01M16 11h.01M8 15h.01M12 15h.01M16 15h.01'/>",
    "lock": "<rect x='5' y='11' width='14' height='10' rx='2'/><path d='M8 11V7a4 4 0 0 1 8 0v4'/>",
    "chip": "<rect x='6' y='6' width='12' height='12' rx='2'/><path d='M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3'/>",
    "db": "<ellipse cx='12' cy='6' rx='8' ry='3'/><path d='M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6'/>",
    "spark": "<path d='M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z'/><path d='M19 16l.7 2 2 .7-2 .7-.7 2-.7-2-2-.7 2-.7z'/>",
    "bulb": "<path d='M9 18h6M10 21h4M12 3a6 6 0 0 0-4 10.5c.7.7 1 1.5 1 2.5h6c0-1 .3-1.8 1-2.5A6 6 0 0 0 12 3z'/>",
    "mic": "<rect x='9' y='3' width='6' height='11' rx='3'/><path d='M5 11a7 7 0 0 0 14 0M12 18v3'/>",
    "wave": "<path d='M3 12h2M7 8v8M11 5v14M15 9v6M19 11v2M21 12h0'/>",
    "globe": "<circle cx='12' cy='12' r='9'/><path d='M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18'/>",
    "link": "<path d='M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1'/><path d='M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1'/>",
    "alert": "<path d='M12 4l9 16H3z'/><path d='M12 10v4M12 17h.01'/>",
}


def ico(name, s=16):
    return _SV.format(s=s, p=_IP[name])


# Logo: un castell humà de dades amb l'enxaneta dalt de tot
LOGO = """<svg class='logo' viewBox='0 0 64 64' width='52' height='52'>
<defs><linearGradient id='lg' x1='0' y1='1' x2='1' y2='0'><stop offset='0' stop-color='#fe2321'/><stop offset='1' stop-color='#ff7a78'/></linearGradient></defs>
<rect x='8' y='50' width='48' height='8' rx='3' fill='url(#lg)' opacity='.45'/>
<rect x='14' y='39' width='36' height='8' rx='3' fill='url(#lg)' opacity='.65'/>
<rect x='20' y='28' width='24' height='8' rx='3' fill='url(#lg)' opacity='.85'/>
<g class='enx'><circle cx='32' cy='12' r='4.5' fill='#fe2321'/><path d='M32 17v7M32 19l-7-6M32 19l6 3' stroke='#fe2321' stroke-width='3' stroke-linecap='round' fill='none'/></g>
</svg>"""

CSS = """
:root, .gradio-container {
  --bg:#f7f7f7; --card:#ffffff; --ln:#ececec; --ln2:#dcdcdc; --tx:#0a0a0a; --tx2:#475569; --tx3:#64748b;
  --ac:#fe2321; --ac2:#d91a18; --acs:#fff0ef; --ok:#047857; --okbg:#ecfdf5; --wr:#92400e; --wrbg:#fffbeb;
  --body-background-fill: var(--bg) !important; --background-fill-primary: var(--card) !important;
  --block-background-fill: var(--card) !important; --block-border-color: transparent !important;
  --body-text-color: var(--tx) !important; --body-text-color-subdued: var(--tx2) !important;
  --block-label-text-color: var(--tx2) !important; --block-title-text-color: var(--tx2) !important;
  --input-background-fill: #ffffff !important; --input-border-color: var(--ln2) !important;
  --input-border-color-focus: var(--ac) !important; --input-placeholder-color: #94a3b8 !important;
  --color-accent: var(--ac) !important; --color-accent-soft: var(--acs) !important;
  --border-color-primary: var(--ln) !important; --checkbox-background-color-selected: var(--ac) !important;
  --checkbox-label-background-fill-selected: var(--acs) !important; --checkbox-label-border-color-selected: var(--ac) !important;
}
body, gradio-app { background: var(--bg) !important; }
body::before { content:''; position:fixed; inset:0; z-index:0; pointer-events:none;
  background-image: radial-gradient(rgba(254,35,33,.10) 1px, transparent 1px); background-size: 26px 26px;
  mask-image: linear-gradient(180deg, #000, transparent 70%); -webkit-mask-image: linear-gradient(180deg, #000, transparent 70%);
  animation: drift 40s linear infinite; }
@keyframes drift { to { background-position: 26px 26px; } }
.gradio-container { position:relative; z-index:1; max-width: 1200px !important; margin:auto !important; background: transparent !important;
  font-family: 'Poppins','Segoe UI',system-ui,sans-serif !important; color: var(--tx) !important; }
footer { display:none !important; }

#topbar { display:flex; align-items:center; gap:14px; padding:14px 22px; margin:10px 0 6px;
  background: var(--card); border:1px solid var(--ln); border-radius:18px; box-shadow: 0 4px 18px rgba(17,24,39,.05); }
#topbar .logo .enx { animation: climb 2.8s ease-in-out infinite; transform-origin: 32px 24px; }
@keyframes climb { 0%,100% {transform: translateY(0)} 50% {transform: translateY(-3px) rotate(-4deg)} }
#topbar h1 { margin:0; font-size:1.9em; font-weight:800; letter-spacing:.16em; color: var(--tx); line-height:1; }
#topbar h1 span { color: var(--ac); }

.panel { background: var(--card) !important; border:1px solid var(--ln) !important; border-radius:18px !important;
  padding:18px !important; box-shadow: 0 4px 18px rgba(17,24,39,.05); }
.panel .head { display:flex; align-items:center; gap:8px; color: var(--tx2); font-size:.85em; font-weight:600; margin:2px 0 4px; }
.panel .head svg { color: var(--ac); }
#ask textarea { font-size:1.1em !important; line-height:1.55 !important; border-radius:12px !important; color: var(--tx) !important;
  transition: box-shadow .2s; }
#ask textarea:focus { box-shadow: 0 0 0 3px rgba(254,35,33,.15) !important; }
#go { border:none !important; border-radius:12px !important; min-height:50px; font-weight:700 !important; font-size:1.05em !important;
  color:#ffffff !important; background: var(--ac) !important; box-shadow: 0 6px 18px rgba(254,35,33,.28); transition: transform .15s, background .2s; }
#go:hover { background: var(--ac2) !important; transform: translateY(-1px); }
#go:active { transform: translateY(1px); }
#exs button, #exs .gallery-item, #exs td { background: #fafafa !important; border:1px solid var(--ln) !important; border-radius:999px !important;
  color: var(--tx) !important; font-size:.88em !important; transition: all .15s; }
#exs button:hover, #exs .gallery-item:hover, #exs td:hover { border-color: var(--ac) !important; background: var(--acs) !important; color: var(--ac2) !important; }

.answer { padding:4px; animation: rise .45s cubic-bezier(.2,.8,.2,1) both; color: var(--tx); }
@keyframes rise { from {opacity:0; transform: translateY(10px)} to {opacity:1; transform:none} }
.answer .asked { color: var(--tx2); font-size:1em; margin-bottom:10px; }
.answer .asked .tr { color: var(--tx3); }
.answer .understood { display:inline-flex; align-items:center; gap:7px; background: var(--acs); color: var(--ac2);
  border-radius:999px; padding:5px 12px; font-size:.85em; font-weight:500; margin-bottom:12px; }
.answer .kpi { font-size:3em; font-weight:800; letter-spacing:-1px; line-height:1.1; margin:4px 0 8px; color: var(--ac); }
.answer .headline { font-size:1.2em; color: var(--tx); line-height:1.6; }
.answer .headline b { color: var(--tx); }
.answer .headline.muted { color: var(--tx2); font-size:1.1em; }
.answer .cmp { color: var(--tx3); font-size:.88em; }
.answer .note { display:flex; gap:8px; align-items:flex-start; margin-top:12px; background: var(--wrbg); color: var(--wr);
  border:1px solid #fde68a; border-radius:12px; padding:9px 12px; font-size:.92em; }
.answer .meta { display:flex; flex-wrap:wrap; gap:8px; margin-top:16px; padding-top:12px; border-top:1px solid var(--ln); }
.chip { display:inline-flex; align-items:center; gap:6px; padding:5px 11px; border-radius:999px; font-size:.82em; color: var(--tx2);
  background:#fafafa; border:1px solid var(--ln); }
.chip svg { color: var(--ac); }
.chip a { color: var(--tx2); text-decoration:none; } .chip a:hover { color: var(--ac); text-decoration:underline; }
.chip.ok { background: var(--okbg); border-color:#a7f3d0; color: var(--ok); } .chip.ok svg { color: var(--ok); }
.answer.empty { text-align:center; padding:40px 10px; }
.answer.empty .big { margin:0 auto 14px; width:84px; height:84px; display:flex; align-items:center; justify-content:center;
  border-radius:24px; background: var(--acs); animation: float 4s ease-in-out infinite; }
@keyframes float { 0%,100% {transform: translateY(0)} 50% {transform: translateY(-6px)} }
.answer.warn .understood { background: var(--wrbg); color: var(--wr); }
.answer.warn .headline { color: var(--tx); font-size:1.08em; }

.bars { list-style:none; padding:0; margin:16px 0 0; display:flex; flex-direction:column; gap:6px; }
.bars .br { position:relative; display:flex; align-items:center; gap:10px; padding:9px 12px; border-radius:10px; overflow:hidden;
  background:#fafafa; border:1px solid var(--ln); animation: rise .45s cubic-bezier(.2,.8,.2,1) both; animation-delay: calc(var(--i) * 40ms); }
.bars .br::before { content:''; position:absolute; left:0; top:0; bottom:0; width: var(--w); background: rgba(254,35,33,.10);
  transform-origin:left; animation: grow .8s cubic-bezier(.2,.8,.2,1) both; animation-delay: calc(var(--i) * 40ms + .1s); }
.bars .br:first-child::before { background: rgba(254,35,33,.18); }
@keyframes grow { from { transform: scaleX(0); } to { transform: scaleX(1); } }
.bars .br > * { position:relative; }
.bars .n { width:22px; color: var(--ac); font-weight:700; }
.bars .nm { flex:1; color: var(--tx); }
.bars .v { color: var(--tx); font-weight:600; font-variant-numeric: tabular-nums; white-space:nowrap; }
#voice { border:1px solid var(--ln) !important; border-radius:12px !important; background:#fafafa !important; }
#status, #status p { color: var(--tx3) !important; font-size:.82em; }
@media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation: none !important; } }
"""
TOPBAR = "<div id='topbar'>" + LOGO + "<h1>ENXA<span>NETA</span></h1></div>"


def _step(icon, txt, d):
    return (f"<span class='fl' style='--d:{d}s'></span>" if d is not None else "") + f"<span class='st'>{ico(icon, 14)} {txt}</span>"


PIPE = ("<div id='pipe'>" + _step("mic", "Whisper 3Cat", None) + _step("spark", "Salamandra", 0) + _step("db", "RAG · bge-m3", .3)
        + _step("calc", "SQL · DuckDB", .6) + _step("check", "Verificació", .9) + _step("wave", "Matxa TTS", 1.2) + "</div>")
FOOT = ("<div id='foot'>Equip 3 · Parla Fàcil · Aina Hack 2026 · Repte 4 &nbsp;·&nbsp; "
        "Dades oficials: Open Data BCN · Idescat (El municipi en xifres) &nbsp;·&nbsp; Tot funciona en local, sense internet</div>")
JS_SPEAK = """(t, l) => { try { if (t && l !== 'ca' && window.speechSynthesis) {
  const u = new SpeechSynthesisUtterance(t); u.lang = (l === 'es') ? 'es-ES' : 'en-GB';
  window.speechSynthesis.cancel(); window.speechSynthesis.speak(u); } } catch (e) {} return []; }"""
JS_DARK = "() => { document.body.classList.add('dark'); }"


def head_html(text, icon):
    return f"<div class='head'>{ico(icon, 15)} {html.escape(text)}</div>"


def card_only(msg, qtext="", kind="info"):
    qh = f"<div class='asked'>{html.escape(qtext)}</div>" if qtext else ""
    if not qtext:
        return (f"<div class='answer empty'><div class='big'>{LOGO}</div>"
                f"<div class='headline muted'>{msg}</div></div>")
    icon = "alert" if kind == "warn" else "info"
    return (f"<div class='answer {'warn' if kind == 'warn' else ''}'>{qh}"
            f"<div class='understood'>{ico(icon, 14)} Enxaneta</div><div class='headline'>{msg}</div></div>")


CAN = {
    "ca": ("Puc respondre sobre", ["Barcelona: habitants, homes, dones i renda per barri i districte",
           "Tots els municipis i comarques de Catalunya: població, edat, estrangers, naixements, atur, afiliats, pensions, "
           "renda, PIB, lloguer, habitatge, estudis, cotxes, hotels, reciclatge, participació electoral, superfície i densitat"]),
    "es": ("Puedo responder sobre", ["Barcelona: habitantes, hombres, mujeres y renta por barrio y distrito",
           "Todos los municipios y comarcas de Cataluña: población, edad, extranjeros, nacimientos, paro, afiliados, pensiones, "
           "renta, PIB, alquiler, vivienda, estudios, coches, hoteles, reciclaje, participación electoral, superficie y densidad"]),
    "en": ("I can answer about", ["Barcelona: inhabitants, men, women and income by neighbourhood and district",
           "Every municipality and comarca in Catalonia: population, age, foreigners, births, unemployment, workers, pensions, "
           "income, GDP, rent, housing, education, cars, hotels, recycling, voter turnout, area and density"]),
}


def can_html(l):
    title, items = CAN[l]
    return f"<div id='can'><b>{ico('bulb', 15)} {title}</b><ul>" + "".join(f"<li>{x}</li>" for x in items) + "</ul></div>"


def render(res):
    lang = res["lang"]
    if res["status"] != "ok":
        return card_only(res["text"], res["question"], "warn" if res["status"] in ("blocked", "noplace", "unsupported") else "info")
    asked = html.escape(res["question"])
    if strip_name(res["q_ca"]) != strip_name(res["question"]):
        asked += f" <span class='tr'>→ {html.escape(res['q_ca'])}</span>"
    kpi = f"<div class='kpi'>{html.escape(res['kpi'])}</div>" if res["kpi"] else ""
    rank = ""
    rows = list(res["rows"] or [])
    m0 = res.get("row_metric") or res["plan"]["metrics"][0]
    if not rows and res["plan"].get("op") == "compare":                 # comparació: també amb barres
        try:
            vals = values_of(res["plan"], res["df"])
            m0 = res["plan"]["metrics"][0]
            rows = sorted([(x, vals[x][m0]) for _, x in res["plan"]["places"] if x in vals and m0 in vals[x]],
                          key=lambda r: -float(r[1]))                    # de més a menys
        except Exception:  # noqa: BLE001
            rows = []
    if len(rows) >= 2:
        unit = CARDS[m0]["unit"][lang]
        rows = rows[:20]
        try:
            vmax = max(abs(float(v)) for _, v in rows) or 1.0
        except Exception:  # noqa: BLE001
            vmax = 1.0
        items = []
        for i, (n, v) in enumerate(rows):
            try:
                w = max(4.0, 100.0 * abs(float(v)) / vmax)
            except Exception:  # noqa: BLE001
                w = 4.0
            items.append(f"<div class='br' style='--w:{w:.1f}%;--i:{i}'><span class='n'>{i + 1}</span><span class='nm'>{html.escape(str(n))}</span>"
                         f"<span class='v'>{fmt_num(v, lang)} {html.escape(unit)}</span></div>")
        rank = "<div class='bars'>" + "".join(items) + "</div>"
    if res["verified"]:
        check = f"<span class='chip ok'>{ico('check', 14)} {html.escape(T[lang]['verified'].lstrip('✔ '))}</span>"
    else:
        check = f"<span class='chip'>{ico('doc', 14)} {html.escape(T[lang]['template'])}</span>"
    if res.get("calc"):
        check += f"<span class='chip'>{ico('calc', 14)} {html.escape(T[lang]['calc'])}</span>"
    note = f"<div class='note'>{ico('info', 16)} <span>{html.escape(res['note'])}</span></div>" if res.get("note") else ""
    meta = (f"<span class='chip'>{ico('cal', 14)} {html.escape(T[lang]['year'].format(y=res['year']))}</span>"
            f"<span class='chip'>{ico('link', 14)} <a href='{html.escape(res['url'])}' target='_blank'>{UI[lang]['src']}: "
            f"{html.escape(res['source'])}</a></span>{check}")
    return (f"<div class='answer'><div class='asked'>{asked}</div>"
            f"<div class='understood'>{ico('compass', 14)} {html.escape(res['understood'])}</div>{kpi}"
            f"<div class='headline'>{res['text']}</div>{note}{rank}<div class='meta'>{meta}</div></div>")


# ---------------------------------------------------------------------
# ENXANETA · interfície de xat (mòbil i ordinador)
# ---------------------------------------------------------------------
_IP.update({
    "table": "<rect x='3' y='4' width='18' height='16' rx='2'/><path d='M3 10h18M3 15h18M9 4v16'/>",
    "code": "<path d='M8 8l-4 4 4 4M16 8l4 4-4 4M14 5l-4 14'/>",
    "copy": "<rect x='8' y='8' width='12' height='12' rx='2'/><path d='M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2'/>",
    "send": "<path d='M5 12h14M13 6l6 6-6 6'/>",
})
UI_CHAT = {
    "ca": dict(hi="Hola! Sóc l'Enxaneta", hi2="Pregunta'm sobre les dades oficials de Barcelona i de tots els municipis de Catalunya.",
               ph="Escriu la teva pregunta…", listen="Escolta", table="Taula", copy="Copia", prep="Preparant la veu…",
               novoice="No s'ha pogut generar la veu.",
               ex=["Quin és el barri amb més habitants?", "Quants aturats hi ha a Reus?",
                   "Quins són els 10 municipis amb més habitants?", "Quin és el lloguer mitjà a Girona?"]),
    "es": dict(hi="¡Hola! Soy Enxaneta", hi2="Pregúntame sobre los datos oficiales de Barcelona y de todos los municipios de Cataluña.",
               ph="Escribe tu pregunta…", listen="Escucha", table="Tabla", copy="Copia", prep="Preparando la voz…",
               novoice="No se ha podido generar la voz.",
               ex=["¿Cuál es el barrio con más habitantes?", "¿Cuántos parados hay en Reus?",
                   "¿Cuáles son los 10 municipios con más habitantes?", "¿Cuál es el alquiler medio en Girona?"]),
    "en": dict(hi="Hi! I'm Enxaneta", hi2="Ask me about official data for Barcelona and every municipality in Catalonia.",
               ph="Write your question…", listen="Listen", table="Table", copy="Copy", prep="Preparing the voice…",
               novoice="The voice could not be generated.",
               ex=["Which neighbourhood has the most inhabitants?", "How many unemployed people are there in Reus?",
                   "Which 10 municipalities have the most inhabitants?", "What is the average rent in Girona?"]),
}
LANG_CODES = {"CA": "ca", "ES": "es", "EN": "en"}
BARS_SVG = ("<svg width='22' height='18' viewBox='0 0 22 18' class='aina'><path d='M2 0v14M7 0v16M12 0v18M17 0v14' "
            "stroke='#fe2321' stroke-width='3'/></svg>")
BRAND = "<div id='brand'>" + LOGO + "<span class='nm'>ENXA<span>NETA</span></span>" + BARS_SVG + "</div>"

CHAT_CSS = """
@import url('https://fonts.googleapis.com/css2?family=Poppins:wght@400;500;600;700;800&display=swap');
.gradio-container { max-width: 880px !important; padding: 0 12px !important; }
#hdr { position: sticky; top: 0; z-index: 40; background: rgba(247,247,247,.94); backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px); border-bottom: 1px solid var(--ln); padding: 8px 4px !important; align-items: center !important;
  margin: 0 -12px !important; }
#brand { display:flex; align-items:center; gap:10px; padding:2px 8px; }
#brand .logo { width:34px; height:34px; }
#brand .logo .enx { animation: climb 2.8s ease-in-out infinite; transform-origin: 32px 24px; }
#brand .nm { font-weight:800; letter-spacing:.14em; font-size:1.25em; color:#fe2321; }
#brand .nm span { color:#0a0a0a; }
#langsel { flex: none !important; min-width: 0 !important; }
#langsel .wrap { display:flex !important; gap:0 !important; background:#fff; border:1px solid var(--ln); border-radius:999px; padding:3px !important; }
#langsel label { border:none !important; background:transparent !important; border-radius:999px !important; padding:5px 12px !important;
  min-width:0 !important; box-shadow:none !important; }
#langsel label span { font-weight:600; font-size:.82em; color:#475569; }
#langsel label.selected, #langsel label:has(input:checked) { background:#fe2321 !important; }
#langsel label.selected span, #langsel label:has(input:checked) span { color:#fff !important; }
#langsel input { display:none !important; }

#feed { padding: 14px 2px 170px !important; }
.msgs { display:flex; flex-direction:column; gap:18px; }
.u { display:flex; justify-content:flex-end; animation: rise .3s both; }
.ub { background:#0a0a0a; color:#fff; padding:11px 16px; border-radius:18px 18px 4px 18px; max-width:78%; font-size:1.02em;
  box-shadow:0 4px 14px rgba(0,0,0,.16); white-space:pre-wrap; }
.a { display:flex; gap:12px; align-items:flex-start; }
.av { flex:none; width:36px; height:36px; border-radius:12px; background:#fff0ef; display:flex; align-items:center; justify-content:center; }
.av svg { width:26px; height:26px; }
.ab { flex:1; min-width:0; background:#fff; border:1px solid var(--ln); border-radius:4px 18px 18px 18px; padding:16px 18px;
  box-shadow:0 4px 18px rgba(0,0,0,.05); }
.ab .answer { padding:0; } .ab .answer .meta { margin-top:12px; }
.typing { display:inline-flex; gap:5px; padding:6px 2px; }
.typing i { width:8px; height:8px; border-radius:50%; background:#fe2321; opacity:.35; animation: blink 1.2s infinite; }
.typing i:nth-child(2) { animation-delay:.2s; } .typing i:nth-child(3) { animation-delay:.4s; }
@keyframes blink { 0%,80%,100% { opacity:.25; transform:translateY(0) } 40% { opacity:1; transform:translateY(-3px) } }
.typing-t { color:#64748b; font-size:.9em; margin-left:8px; }

.tg { display:none; }
.acts { display:flex; gap:8px; margin-top:12px; flex-wrap:wrap; }
.act { display:inline-flex; align-items:center; gap:6px; border:1px solid var(--ln); background:#fafafa; color:#334155; border-radius:10px;
  padding:7px 12px; font-size:.86em; font-weight:600; cursor:pointer; user-select:none; transition: all .15s; }
.act svg { color:#fe2321; } .act:hover { border-color:#fe2321; }
.pn { display:none; margin-top:10px; border:1px solid var(--ln); border-radius:12px; overflow:auto; animation: rise .25s both; }
.tv:checked ~ .pv, .tt:checked ~ .pt, .tq:checked ~ .pq { display:block; }
.tv:checked ~ .acts .lv, .tt:checked ~ .acts .lt, .tq:checked ~ .acts .lq { background:#fe2321; color:#fff; border-color:#fe2321; }
.tv:checked ~ .acts .lv svg, .tt:checked ~ .acts .lt svg, .tq:checked ~ .acts .lq svg { color:#fff; }
.pv { padding:10px 12px; background:#fafafa; } .pv audio { width:100%; height:40px; }
.pv .by { font-size:.75em; color:#94a3b8; margin-top:4px; } .pv .wait { color:#64748b; font-size:.9em; }
.pt table { width:100%; border-collapse:collapse; font-size:.88em; }
.pt th { background:#f7f7f7; text-align:left; color:#475569; font-weight:600; position:sticky; top:0; }
.pt th, .pt td { padding:7px 12px; border-bottom:1px solid #f0f0f0; white-space:nowrap; }
.pt { max-height:340px; }
.pq pre { margin:0; padding:12px 14px; background:#0a0a0a; color:#f5f5f5; font-size:.82em; white-space:pre-wrap; font-family: ui-monospace, Menlo, monospace; }

.hello { text-align:center; padding:48px 8px 8px; animation: rise .4s both; }
.hello .big { margin:0 auto 14px; width:92px; height:92px; border-radius:28px; background:#fff0ef; display:flex; align-items:center;
  justify-content:center; animation: float 4s ease-in-out infinite; }
.hello .big svg { width:62px; height:62px; }
.hello h2 { margin:6px 0; font-size:1.4em; font-weight:700; color:#0a0a0a; }
.hello p { color:#475569; margin:0 auto; max-width:360px; }
#exs { max-width:420px; margin:14px auto 0 !important; gap:8px !important; }
#exs button { background:#fff !important; border:1px solid var(--ln) !important; border-radius:12px !important; color:#0a0a0a !important;
  font-weight:600 !important; font-size:.9em !important; justify-content:flex-start !important; text-align:left !important;
  box-shadow:none !important; padding:11px 14px !important; }
#exs button:hover { border-color:#fe2321 !important; color:#fe2321 !important; }

#dock { position:fixed !important; left:0; right:0; bottom:0; z-index:50; padding:10px 12px 16px !important;
  background: linear-gradient(180deg, rgba(247,247,247,0), #f7f7f7 30%); }
#dock > div { max-width:856px; margin:0 auto; }
#dock > .form, #dock { gap:8px !important; align-items:center !important; }
#dock { max-width:880px; margin:0 auto; }
#micwrap { flex:0 0 auto !important; min-width:0 !important; width:auto !important; padding:0 !important; }
#enxmic { width:50px; height:50px; border-radius:50%; border:1px solid #dcdcdc; background:#fff; color:#fe2321; cursor:pointer;
  display:flex; align-items:center; justify-content:center; transition: all .15s; box-shadow:0 4px 14px rgba(0,0,0,.06); }
#enxmic:hover { border-color:#fe2321; }
#enxmic.rec { background:#fe2321; color:#fff; border-color:#fe2321; animation: micpulse 1.2s infinite; }
@keyframes micpulse { 0% { box-shadow:0 0 0 0 rgba(254,35,33,.55) } 80%,100% { box-shadow:0 0 0 14px rgba(254,35,33,0) } }
#enx_b64, #enx_go { display:none !important; }
#hdr { flex-wrap:nowrap !important; justify-content:space-between !important; }
#hdr > div, #hdr > .html-container { flex:1 1 auto !important; min-width:0 !important; width:auto !important; }
#hdr #langsel { flex:0 0 auto !important; width:auto !important; }
#micbox { min-width:0 !important; max-width:150px; background:#fff !important; border:1px solid #dcdcdc !important; border-radius:22px !important; }
#micbox .wrap, #micbox > div { min-height:0 !important; }
#sendbtn { background:#fe2321 !important; color:#fff !important; border:none !important; border-radius:50% !important;
  width:50px !important; height:50px !important; min-width:50px !important; font-size:1.2em !important; padding:0 !important; }
#composer { background:#fff !important; border:1px solid #dcdcdc !important; border-radius:22px !important;
  box-shadow:0 8px 30px rgba(0,0,0,.08) !important; padding:4px 6px !important; }
#composer textarea { font-size:1.02em !important; background:transparent !important; border:none !important; box-shadow:none !important; }
#composer button { border-radius:50% !important; }
#composer button.submit-button, #composer .submit-button { background:#fe2321 !important; color:#fff !important; }
#composer .upload-button, #composer .microphone-button, #composer button[aria-label*='icro'] { color:#fe2321 !important; }
#hint { text-align:center; font-size:.74em; color:#94a3b8; margin-top:6px; }
#hidden_audio { display:none !important; }

@media (max-width:560px) {
  .bars .br { gap:8px; } .bars .v { font-size:.88em; } .bars .nm { font-size:.92em; }
  .av { display:none; } .a { gap:0; } .ab { padding:14px; border-radius:18px; }
  .answer .kpi { font-size:2.2em; } .answer .headline { font-size:1.02em; } .answer .understood { font-size:.75em; }
  .chip { font-size:.72em; padding:4px 9px; } .act { flex:1; justify-content:center; padding:7px 8px; font-size:.8em; }
  .act.cp { display:none; } .ub { max-width:86%; font-size:.95em; } #hint { display:none; } #brand .nm { font-size:1.05em; }
}
"""
CSS = CSS + CHAT_CSS

HEAD = """<script>
document.addEventListener('click', function (e) {
  var s = e.target.closest('[data-say]');
  if (s && window.speechSynthesis) {
    var u = new SpeechSynthesisUtterance(s.getAttribute('data-say'));
    u.lang = s.getAttribute('data-lang') === 'es' ? 'es-ES' : 'en-GB';
    window.speechSynthesis.cancel(); window.speechSynthesis.speak(u);
  }
  var p = e.target.closest('[data-play]');
  if (p) {
    var box = p.closest('.msg'); var au = box && box.querySelector('audio');
    var cb = document.getElementById(p.getAttribute('for'));
    if (au && cb && !cb.checked) { setTimeout(function () { try { au.currentTime = 0; au.play(); } catch (x) {} }, 120); }
    else if (au) { try { au.pause(); } catch (x) {} }
  }
  var c = e.target.closest('[data-copy]');
  if (c && navigator.clipboard) {
    var t = c.closest('.msg').querySelector('.answer'); navigator.clipboard.writeText(t ? t.innerText : '');
    c.classList.add('done'); setTimeout(function () { c.classList.remove('done'); }, 1200);
  }
});
var enxRec = null, enxChunks = [], enxStream = null, enxTimer = null;
function enxPh(t) { var ta = document.querySelector('#composer textarea'); if (ta) { if (!ta.dataset.ph0) ta.dataset.ph0 = ta.placeholder; ta.placeholder = t || ta.dataset.ph0; } }
async function enxMic(btn) {
  if (enxRec && enxRec.state === 'recording') { enxRec.stop(); return; }
  try { enxStream = await navigator.mediaDevices.getUserMedia({audio: true}); }
  catch (err) { enxPh('Micròfon no disponible'); return; }
  enxChunks = []; enxRec = new MediaRecorder(enxStream);
  enxRec.ondataavailable = function (ev) { if (ev.data && ev.data.size) enxChunks.push(ev.data); };
  enxRec.onstop = function () {
    enxStream.getTracks().forEach(function (t) { t.stop(); });
    btn.classList.remove('rec'); clearInterval(enxTimer); enxPh('');
    var blob = new Blob(enxChunks, {type: enxRec.mimeType || 'audio/webm'});
    if (blob.size < 2000) return;
    var r = new FileReader();
    r.onloadend = function () {
      var ta = document.querySelector('#enx_b64 textarea, #enx_b64 input');
      if (!ta) return;
      ta.value = r.result; ta.dispatchEvent(new Event('input', {bubbles: true}));
      setTimeout(function () { var g = document.getElementById('enx_go'); if (g) g.click(); }, 250);
    };
    r.readAsDataURL(blob);
  };
  enxRec.start(); btn.classList.add('rec');
  var t0 = Date.now();
  enxPh('● Escoltant… 0:00  (prem el micròfon per enviar)');
  enxTimer = setInterval(function () { var s = Math.floor((Date.now() - t0) / 1000);
    enxPh('● Escoltant… ' + Math.floor(s / 60) + ':' + ('0' + s % 60).slice(-2) + '  (prem el micròfon per enviar)'); }, 500);
}
document.addEventListener('click', function (e) { var m = e.target.closest('#enxmic'); if (m) { e.preventDefault(); enxMic(m); } });
var _enxObs = null;
function enxWatch() {
  var f = document.getElementById('feed');
  if (!f) { setTimeout(enxWatch, 500); return; }
  if (_enxObs) return;
  _enxObs = new MutationObserver(function () {
    setTimeout(function () { window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'}); }, 60);
  });
  _enxObs.observe(f, {childList: true, subtree: true});
}
window.addEventListener('load', enxWatch); setTimeout(enxWatch, 1500);
</script>"""


def _table_html(df):
    try:
        d = df.drop(columns=[c for c in ("indicador_id", "tipus") if c in df.columns]).head(40).copy()
        for c in d.columns:
            if str(d[c].dtype).startswith(("float", "int")) and c != "any_dada":
                d[c] = d[c].map(lambda v: "" if v != v else fmt_num(v, LANG_FMT.get("cur", "ca")))
        return d.to_html(index=False, border=0, escape=True, na_rep="")
    except Exception:  # noqa: BLE001
        return ""


LANG_FMT = {}


def answer_block(i, res, lang, audio_path=None, audio_state="none"):
    LANG_FMT["cur"] = lang
    """Una resposta de l'Enxaneta, amb Escolta / Taula / SQL / Copia (sense JavaScript: caselles + CSS)."""
    t = UI_CHAT[lang]
    body = render(res)
    body = re.sub(r"<div class='asked'>.*?</div>", "", body, count=1, flags=re.S)
    if res.get("secs") is not None and res["status"] == "ok":
        body = body.replace("<div class='meta'>", f"<div class='meta'><span class='chip'>{ico('lock', 14)} {res['secs']:.1f} s · local</span>", 1)
    say = plain(res["text"])
    if res.get("rows") and res["status"] == "ok":
        unit = CARDS[res.get("row_metric") or res["plan"]["metrics"][0]]["unit"][lang]
        say += " " + ". ".join(f"{k + 1}: {n}, {fmt_num(v, lang)} {unit}" for k, (n, v) in enumerate(res["rows"][:3])) + "."
    has_tab = res.get("df") is not None and len(res["df"]) > 0
    has_sql = bool(res.get("sql"))
    ins, labels, panels = "", "", ""
    # Escolta
    ins += f"<input type='checkbox' class='tg tv' id='v{i}'>"
    if lang == "ca":
        labels += f"<label class='act lv' for='v{i}' data-play='1'>{ico('wave', 15)} {t['listen']}</label>"
        if audio_state == "ready" and audio_path:
            src = "/gradio_api/file=" + audio_path
            panels += f"<div class='pn pv'><audio controls preload='auto' src='{html.escape(src)}'></audio><div class='by'>Matxa · Projecte Aina</div></div>"
        elif audio_state == "wait":
            panels += f"<div class='pn pv'><span class='wait'>{t['prep']}</span></div>"
        else:
            panels += f"<div class='pn pv'><span class='wait'>{t['novoice']}</span></div>"
    else:
        labels += (f"<label class='act lv' for='v{i}' data-say='{html.escape(say, quote=True)}' data-lang='{lang}'>"
                   f"{ico('wave', 15)} {t['listen']}</label>")
    if has_tab:
        ins += f"<input type='checkbox' class='tg tt' id='t{i}'>"
        labels += f"<label class='act lt' for='t{i}'>{ico('table', 15)} {t['table']}</label>"
        panels += f"<div class='pn pt'>{_table_html(res['df'])}</div>"
    if has_sql:
        ins += f"<input type='checkbox' class='tg tq' id='q{i}'>"
        labels += f"<label class='act lq' for='q{i}'>{ico('code', 15)} SQL</label>"
        panels += f"<div class='pn pq'><pre>{html.escape(res['sql'])}</pre></div>"
    labels += f"<span class='act cp' data-copy='1'>{ico('copy', 15)} {t['copy']}</span>"
    return (f"<div class='a msg'><div class='av'>{LOGO}</div><div class='ab'>{body}"
            f"<div class='tools'>{ins}<div class='acts'>{labels}</div>{panels}</div></div></div>")


def user_block(q):
    return f"<div class='u'><div class='ub'>{html.escape(q)}</div></div>"


def typing_block(lang):
    return (f"<div class='a'><div class='av'>{LOGO}</div><div class='ab'><span class='typing'><i></i><i></i><i></i></span>"
            f"<span class='typing-t'>{UI[lang]['wait']}</span></div></div>")


def hello_html(lang):
    t = UI_CHAT[lang]
    return f"<div class='hello'><div class='big'>{LOGO}</div><h2>{t['hi']}</h2><p>{t['hi2']}</p></div>"


def feed_html(blocks):
    return "<div class='msgs'>" + "".join(blocks) + "</div>"


def _voice_text(res, lang):
    say = plain(res.get("text", ""))
    if res.get("rows") and res.get("status") == "ok":
        unit = CARDS[res.get("row_metric") or res["plan"]["metrics"][0]]["unit"][lang]
        say += " " + ". ".join(f"{k + 1}: {n}, {fmt_num(v, lang)} {unit}" for k, (n, v) in enumerate(res["rows"][:3])) + "."
    return say


def build_ui():
    import gradio as gr
    try:
        theme = gr.themes.Base(primary_hue="red", neutral_hue="neutral", radius_size="lg")
    except Exception:  # noqa: BLE001
        theme = None

    def _lang(code):
        return LANG_CODES.get(code, "ca")

    def _feed(hist):
        return feed_html([x["html"] for x in hist])

    def start(text, audio, hist, code):
        """1) Mostra la pregunta i 'escrivint…' a l'instant."""
        lang = _lang(code)
        text = (text or "").strip()
        if not text and audio:
            try:
                text = transcribe(audio, lang)
                print("[ASR]", lang, text)
            except Exception as e:  # noqa: BLE001
                print("[ASR error]", e)
        if not text:
            return gr.update(), gr.update(), gr.update(), gr.update(), gr.update(), gr.update()
        hist = list(hist) + [{"html": user_block(("🎤 " if audio else "") + text)}]
        return (feed_html([x["html"] for x in hist] + [typing_block(lang)]), hist, text,
                gr.update(value=""), gr.update(), gr.update(visible=False))

    def answer(hist, pending, code):
        """2) Calcula la resposta (la veu ve després)."""
        lang = _lang(code)
        if not pending:
            return gr.update(), hist, "", ""
        try:
            res = ask(pending, lang)
        except Exception as e:  # noqa: BLE001
            print("[ERROR]", e)
            res = dict(status="nodk", text=T[lang]["nodk"], question=pending, lang=lang, rows=[], df=None, sql="")
        i = len(hist)
        state = "wait" if lang == "ca" else "none"
        say = _voice_text(res, lang) if lang == "ca" else ""
        hist = list(hist) + [{"html": answer_block(i, res, lang, None, state)}]
        voice_job = json.dumps({"i": i, "say": say, "html_ok": "", "lang": lang}) if say else ""
        # guardem el bloc per poder posar-hi l'àudio després (sense guardar DataFrames a l'estat)
        hist[-1]["parts"] = (answer_block(i, res, lang, "__AUDIO__", "ready"), answer_block(i, res, lang, None, "fail"))
        return _feed(hist), hist, voice_job, ""

    def voice(hist, job):
        """3) Genera la veu amb Matxa i l'enganxa a la darrera resposta."""
        if not job or not hist or "parts" not in hist[-1]:
            return gr.update(), hist
        j = json.loads(job)
        try:
            path = speak_ca(j["say"])
            hist[-1]["html"] = hist[-1]["parts"][0].replace("__AUDIO__", path)
        except Exception as e:  # noqa: BLE001
            print("[TTS]", e)
            hist[-1]["html"] = hist[-1]["parts"][1]
        return _feed(hist), hist

    def switch(code, hist):
        lang = _lang(code)
        t = UI_CHAT[lang]
        btns = [gr.update(value=e) for e in t["ex"]]
        feed = gr.update() if hist else hello_html(lang)
        return [feed, gr.update(placeholder=t["ph"])] + btns

    blocks = gr.Blocks(title="ENXANETA")
    with blocks as demo:
        hist = gr.State([])
        pending = gr.State("")
        job = gr.State("")
        with gr.Row(elem_id="hdr", equal_height=True):
            gr.HTML(BRAND)
            lang = gr.Radio(list(LANG_CODES), value="CA", show_label=False, container=False, elem_id="langsel")
        feed = gr.HTML(hello_html("ca"), elem_id="feed")
        with gr.Column(elem_id="exs") as exs:
            ex_btns = [gr.Button(e, size="sm") for e in UI_CHAT["ca"]["ex"]]
        with gr.Row(elem_id="dock", equal_height=True):
            txt = gr.Textbox(placeholder=UI_CHAT["ca"]["ph"], show_label=False, container=False, lines=1, max_lines=5,
                             elem_id="composer", scale=8)
            gr.HTML(f"<button id='enxmic' type='button' title='Micròfon'>{ico('mic', 22)}</button>", elem_id="micwrap")
            send = gr.Button("➤", elem_id="sendbtn", scale=0, min_width=52)
        mic = gr.Textbox(elem_id="enx_b64", show_label=False, container=False, lines=1)
        mic_go = gr.Button("go", elem_id="enx_go")

        def chain(ev, fn, inputs):
            return (ev(fn, inputs, [feed, hist, pending, txt, mic, exs], show_progress="hidden")
                    .then(answer, [hist, pending, lang], [feed, hist, job, pending], show_progress="hidden")
                    .then(voice, [hist, job], [feed, hist], show_progress="hidden"))

        def by_text(t_, hist_, code):
            return start(t_, None, hist_, code)

        def by_voice(b64, hist_, code):
            """Àudio gravat al navegador (data URL en base64) -> fitxer -> Whisper."""
            if not b64 or "," not in b64:
                return gr.update(), gr.update(), gr.update(), gr.update(), gr.update(value=""), gr.update()
            import base64
            head, data = b64.split(",", 1)
            ext = ".ogg" if "ogg" in head else (".mp4" if "mp4" in head else ".webm")
            path = tempfile.NamedTemporaryFile(suffix=ext, delete=False).name
            with open(path, "wb") as f:
                f.write(base64.b64decode(data))
            out = list(start("", path, hist_, code))
            out[4] = gr.update(value="")
            return tuple(out)

        chain(txt.submit, by_text, [txt, hist, lang])
        chain(send.click, by_text, [txt, hist, lang])
        chain(mic_go.click, by_voice, [mic, hist, lang])        # en acabar de gravar, s'envia sol
        def _mk(k):
            def go(audio, hist_, code):
                return start(UI_CHAT[_lang(code)]["ex"][k], None, hist_, code)
            return go

        for k, b in enumerate(ex_btns):
            chain(b.click, _mk(k), [mic, hist, lang])
        lang.change(switch, [lang, hist], [feed, txt] + ex_btns)
    return demo, theme


def warm_up():
    """Carrega els models abans de la primera pregunta (demo ràpida)."""
    t0 = time.time()
    try:
        llm([{"role": "user", "content": "Hola"}], max_tokens=2)
        print(f"[OK] Salamandra carregat ({time.time() - t0:.0f}s)")
    except Exception as e:  # noqa: BLE001
        print("[warm-up LLM]", e)
    if BACKEND == "local":
        try:
            import numpy as np
            import soundfile as sf
            wav = os.path.join(tempfile.gettempdir(), "warm.wav")
            sf.write(wav, np.zeros(16000, dtype="float32"), 16000)
            transcribe(wav)
            print("[OK] Whisper carregat")
        except Exception as e:  # noqa: BLE001
            print("[warm-up ASR]", e)


if __name__ == "__main__":
    load_embeddings()
    warm_up()
    demo, theme = build_ui()
    kw = dict(server_name=os.environ.get("HOST", "127.0.0.1"), server_port=int(os.environ.get("PORT", "7860")))
    kw["allowed_paths"] = [tempfile.gettempdir()]
    try:
        demo.launch(**kw, css=CSS, theme=theme, head=HEAD)
    except TypeError:
        demo.css = CSS
        demo.launch(**kw)
