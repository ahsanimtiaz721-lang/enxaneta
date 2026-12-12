# ENXANETA · Pugem fins a la resposta

**Pregunta en català a les dades obertes oficials i rep una resposta exacta, amb la font.**
Per text o per veu, en català (i també en castellà i anglès). Tot funciona en local, sense internet.

Equip 03 · Aina Hack 2026 (2a edició, 11 i 12 de desembre de 2026) · **Repte 4: Anàlisi de dades amb llenguatge natural en català**
Tasaduque Hussain Shah · Ahsan Imtiaz

![ENXANETA en funcionament](docs/img/app_demo.gif)

> L'enxaneta és la canalla que corona el castell i fa l'aleta quan la torre és completa.
> ENXANETA fa el mateix amb les dades: hi puja pis a pis i et porta la resposta.

---

## Què fa

- **Preguntes en llenguatge natural** sobre dades oficials: *«Quants habitants té Girona?»*, *«Quins són els 5 barris amb més renda per persona?»*, *«Compara l'atur de Reus i Tarragona»*.
- **Respon amb**: una explicació senzilla, la xifra, un gràfic de barres, la taula, la consulta **SQL** i l'**enllaç a la font oficial**.
- **Veu**: pregunta amb el micròfon (Whisper 3CatParla) i escolta la resposta (Matxa TTS).
- **Mostra què ha entès** (*«He entès: Població total · Girona»*) perquè ho puguis comprovar.
- **Diu quan no ho sap**: prediccions, opinions, llocs fora de Catalunya o dades que no té → refús honest, **cap xifra inventada**.

### Dades que cobreix
| Font | Què hi ha |
|---|---|
| **Idescat · El municipi en xifres (EMEX)** | 28 indicadors per als **947 municipis**, les **42 comarques** i Catalunya: població, edat, estrangers, naixements, defuncions, atur, afiliats, pensions, renda, PIB, lloguer, estudis, cotxes, hotels, reciclatge, participació electoral, superfície, densitat… |
| **Open Data BCN** | Habitants, homes, dones i renda per persona dels **73 barris** i **10 districtes** de Barcelona |

Tipus de preguntes: un valor, diverses dades alhora, comparacions, rànquings (top / bottom N), posició (*el tercer més poblat*), recomptes amb condició (*quants municipis tenen menys de 500 habitants*) i percentatges sobre Catalunya.

---

## Com funciona: un castell, pis a pis

![Arquitectura](docs/img/architecture.svg)

| Pis | Què passa | Recursos |
|---|---|---|
| **Pinya** | Dades oficials carregades a DuckDB + 32 fitxes de metadades (`data/cataleg.json`) | Idescat EMEX · Open Data BCN |
| **1 · Pregunta** | Text o veu → text; castellà/anglès → català | **Whisper 3CatParla** · **Salamandra 7B** |
| **2 · Guardes** | Bloqueja injeccions, prediccions i peticions fora d'abast | regles |
| **3 · Comprensió** | Analitzador de regles + RAG d'esquema (tria les fitxes rellevants) + intenció en JSON | bge-m3 · **Salamandra 7B** |
| **4 · Càlcul segur** | Validador (lloc, nivell, mètrica; fins a 2 reintents) → compilador SQL **només SELECT** → DuckDB | DuckDB |
| **5 · Resposta verificada** | Resum en llenguatge fàcil + **verificador de xifres** (si una xifra no coincideix amb la base de dades, s'usa la plantilla) + veu | **Salamandra 7B** · **Matxa TTS** |

**Decisió clau: Salamandra entén, DuckDB calcula.** El model de llenguatge mai no calcula cap xifra: només entén la pregunta. Totes les xifres surten d'una consulta SQL sobre les dades oficials, i es comproven abans de mostrar-les.

### Recursos del Projecte Aina (Aina Kit)
- [`BSC-LT/salamandra-7b-instruct-aina-hack`](https://huggingface.co/BSC-LT/salamandra-7b-instruct-aina-hack): traducció, comprensió de la pregunta i resum (en 4 bits, una sola GPU de 16 GB)
- [`projecte-aina/faster-whisper-large-v3-ca-3catparla`](https://huggingface.co/projecte-aina/faster-whisper-large-v3-ca-3catparla): veu → text
- [`projecte-aina/matxa-tts-cat-multiaccent`](https://huggingface.co/projecte-aina/matxa-tts-cat-multiaccent) + [`alvocat-vocos-22khz`](https://huggingface.co/projecte-aina/alvocat-vocos-22khz): text → veu

Altres: [`BAAI/bge-m3`](https://huggingface.co/BAAI/bge-m3) (cerca de fitxes) · DuckDB (càlcul) · Gradio (interfície).

---

## Posada en marxa

Requisits: Linux amb GPU NVIDIA (≥ 16 GB), conda, ~25 GB de disc per als models.

```bash
# 1) Instal·lació (una sola vegada, amb internet)
bash scripts/setup_server.sh

# 2) Dades oficials (amb internet; es pot fer en un altre ordinador i copiar data/)
python scripts/descarregar_dades.py

# 3) Executar (ja sense internet)
conda activate ~/ainahack/envs/ainahack
BACKEND=local python app.py
# -> http://127.0.0.1:7860
```

Si l'app corre en un servidor remot, obriu un túnel des del vostre ordinador:
```bash
ssh -N -L 7861:localhost:7860 usuari@servidor
# i obriu http://localhost:7861
```

### Variables d'entorn
| Variable | Per defecte | Ús |
|---|---|---|
| `BACKEND` | `local` | `local` (models a la GPU) o `api` (API compatible amb OpenAI) |
| `DATA_DIR` | `./data` | Carpeta amb els CSV i `cataleg.json` |
| `AINA_HOME` | `~/ainahack` | On són els entorns i Matcha-TTS |
| `AINA_KEY` | — | Només per a `BACKEND=api`. **Mai no la poseu al codi.** |
| `HOST` / `PORT` | `127.0.0.1` / `7860` | Adreça del servidor web |

---

## Proves

```bash
python tests/test_app.py    # 70 preguntes de referència + comprovacions de dades
python tests/test_hard.py   # 200 preguntes generades (errors d'ortografia, minúscules, es/en,
                            # rànquings, comparacions, injeccions, prediccions, llocs fora de Catalunya…)
```
Cada xifra de les respostes es **recalcula de manera independent directament des dels CSV oficials** (sense passar pel codi de l'app) i es compara amb la resposta.
Resultat amb els models reals: **70/70** i **200/200**.

---

## Estructura

```
app.py                     aplicació: guardes, analitzador, RAG, validador, SQL, verificador, interfície de xat
data/cataleg.json          32 fitxes de metadades (indicador, unitat, paraules clau, font)
data/vistes.sql            vistes DuckDB (barris, districtes, EMEX); unions pel codi oficial
scripts/descarregar_dades.py   descàrrega de les dades oficials
scripts/setup_server.sh    instal·lació d'entorns i models
tests/                     proves automàtiques (70 + 200 preguntes)
docs/ENXANETA_show.html    presentació animada (obriu-la al navegador)
```

---

## Estat

**Prototip** fet en 24 hores a l'Aina Hack 2026. El següent pas: connectar-lo a més dades oficials i actualitzades (més fonts obertes, sèries temporals i la relació municipi–comarca–província).

Desenvolupament amb suport de Claude.

Llicència del codi: MIT. Els models i les dades conserven les seves pròpies llicències.
