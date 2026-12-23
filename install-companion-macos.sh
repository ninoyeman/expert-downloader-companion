#!/bin/bash
# Installation du companion Expert_Downloader 1.3.1 pour Firefox (macOS).
set -euo pipefail

HOST_DIR="$HOME/Library/Application Support/Mozilla/NativeMessagingHosts"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SOURCE_PY="$SCRIPT_DIR/com.nino.downloadhelper.py"
HOST_PY="$HOST_DIR/com.nino.downloadhelper.py"
HOST_JSON="$HOST_DIR/com.nino.downloadhelper.json"

if [ ! -f "$SOURCE_PY" ]; then
  echo "Fichier com.nino.downloadhelper.py introuvable à côté du script."
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 est introuvable. Installez les outils de ligne de commande d’Apple :"
  echo "  xcode-select --install"
  exit 1
fi

mkdir -p "$HOST_DIR"
cp "$SOURCE_PY" "$HOST_PY"
chmod 755 "$HOST_PY"

# Le manifeste contient un chemin absolu : on le génère pour CE compte, au lieu
# de recopier un chemin codé en dur (/Users/nino/…).
python3 - "$HOST_PY" "$HOST_JSON" <<'PY'
import json
import sys

host_path, json_path = sys.argv[1], sys.argv[2]
manifest = {
    "name": "com.nino.downloadhelper",
    "description": "Companion pour Expert_Downloader",
    "path": host_path,
    "type": "stdio",
    "allowed_extensions": ["{d8ce70ff-457f-4bba-82ed-5f172228b319}"],
}
with open(json_path, "w", encoding="utf-8") as handle:
    json.dump(manifest, handle, ensure_ascii=False, indent=2)
    handle.write("\n")
PY
chmod 644 "$HOST_JSON"

echo
echo "Companion installé dans :"
echo "  $HOST_DIR"
echo
echo "Vérifiez que ffmpeg est bien installé (Homebrew : brew install ffmpeg),"
echo "puis redémarrez Firefox."
echo
echo "Pour vérifier : icône de l’extension → menu ☰ → Paramètres et aide →"
echo "« Vérifier le companion »."
