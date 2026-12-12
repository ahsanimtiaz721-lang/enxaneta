#!/usr/bin/env bash
# ============================================================
#  ENXANETA · instal·lació al servidor (una sola vegada, amb internet)
#  Crea dos entorns conda i descarrega els models d'Aina a ~/ainahack
#    - ainahack (Python 3.11): app, Salamandra, Whisper, bge-m3, DuckDB, Gradio
#    - ainatts  (Python 3.10): Matxa TTS (veu catalana)
#  Ús:  bash scripts/setup_server.sh 2>&1 | tee setup.log
#  Després l'app funciona sense internet.
# ============================================================
set -euo pipefail

BASE="${AINA_HOME:-$HOME/ainahack}"
ENV_MAIN="$BASE/envs/ainahack"
ENV_TTS="$BASE/envs/ainatts"
export HF_HOME="$BASE/hf_cache"
mkdir -p "$BASE"
source "$(conda info --base)/etc/profile.d/conda.sh"

# ---------- 1) Entorn principal ----------
[ -d "$ENV_MAIN" ] || conda create -y -p "$ENV_MAIN" -c conda-forge --override-channels python=3.11 ffmpeg git
conda activate "$ENV_MAIN"
python -m pip install -U pip wheel setuptools
python -c "import torch" 2>/dev/null || pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128
pip install -r "$(dirname "$0")/../requirements.txt"
pip uninstall -y kernels >/dev/null 2>&1 || true   # evita un error de transformers amb 4 bits

# ---------- 2) Models (Hugging Face) ----------
python - <<'PY'
from huggingface_hub import snapshot_download
for repo in ["BSC-LT/salamandra-7b-instruct-aina-hack",
             "projecte-aina/faster-whisper-large-v3-ca-3catparla",
             "BAAI/bge-m3",
             "projecte-aina/matxa-tts-cat-multiaccent",
             "projecte-aina/alvocat-vocos-22khz"]:
    print("->", repo)
    snapshot_download(repo, ignore_patterns=["onnx/*", "*.onnx"] if repo == "BAAI/bge-m3" else None)
PY
conda deactivate

# ---------- 3) Entorn de veu (Matxa TTS) ----------
[ -d "$ENV_TTS" ] || conda create -y -p "$ENV_TTS" -c conda-forge --override-channels python=3.10 ffmpeg git
conda activate "$ENV_TTS"
python -m pip install -U pip wheel setuptools Cython numpy
pip install -U phonemizer espeakng-loader tqdm
mkdir -p "$ENV_TTS/etc/conda/activate.d"
echo 'export PYTHONNOUSERSITE=1' > "$ENV_TTS/etc/conda/activate.d/nousersite.sh"
cd "$BASE"
[ -d Matcha-TTS ] || git clone -b dev-cat https://github.com/langtech-bsc/Matcha-TTS.git
cd Matcha-TTS && pip install -e .
conda deactivate

echo "Fet. Ara: conda activate $ENV_MAIN && BACKEND=local python app.py"
