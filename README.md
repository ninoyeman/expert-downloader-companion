# Companion Expert_Downloader

Companion local (Python + ffmpeg) de l’extension Firefox **Expert_Downloader**.
Il sert uniquement à télécharger les flux HLS et à les enregistrer en MP4,
sans réencodage. Les fichiers MP4 et WebM directs passent par Firefox et
n’ont pas besoin de ce companion.

Ce dépôt contient **uniquement le companion**, pas l’extension Firefox.
L’extension est distribuée par Mozilla Add-ons :
https://addons.mozilla.org/fr/firefox/addon/expert_downloader/

## Contenu

- `com.nino.downloadhelper.py` — le companion (bibliothèque standard Python uniquement)
- `install-companion-macos.sh` — installeur macOS
- `install-companion-windows.bat` — installeur Windows
- `companion-1.3.1.zip` — la même chose, prête à télécharger
- `com.nino.downloadhelper.json` — exemple de manifeste macOS seulement (les
  installateurs génèrent eux-mêmes leur manifeste avec le bon chemin pour la machine)

## Téléchargement HLS par fragments (correctif du 26 décembre 2026)

Le companion gère aussi les playlists HLS dont les segments sont des plages
d’octets (`EXT-X-BYTERANGE`) : il télécharge lui-même les fragments (vidéo et
piste audio par défaut), les assemble en fMP4 local, puis muxe le tout avec
ffmpeg sans réencodage. La durée réelle du fichier est vérifiée ; un fichier
tronqué est supprimé au lieu d’être annoncé comme terminé.

Pour les masters HLS classiques que ffmpeg lit mal (variante vue sans vidéo),
le companion lit directement la variante vidéo quand ffprobe confirme qu’elle
contient l’audio.

## Prérequis

- **Python 3**
- **ffmpeg** (avec ffprobe), à installer séparément.

## Installation — macOS

```bash
brew install ffmpeg
bash install-companion-macos.sh
```

Le script copie le companion dans
`~/Library/Application Support/Mozilla/NativeMessagingHosts/` et génère un
manifeste avec le chemin de votre compte. Redémarrez Firefox, puis vérifiez
dans l’extension : **Paramètres et aide → Vérifier le companion**.

Désinstallation :

```bash
rm ~/Library/Application\ Support/Mozilla/NativeMessagingHosts/com.nino.downloadhelper.*
```

## Installation — Windows

```powershell
winget install Gyan.FFmpeg
```

puis double-cliquer sur `install-companion-windows.bat`. Le script installe
dans `%LOCALAPPDATA%\Expert_Downloader\companion`, crée un lanceur `.cmd` et
enregistre la clé de registre utilisateur exigée par Firefox :

`HKCU\Software\Mozilla\NativeMessagingHosts\com.nino.downloadhelper`

Redémarrez Firefox, puis : **Paramètres et aide → Vérifier le companion**.

Désinstallation :

```powershell
reg delete "HKCU\Software\Mozilla\NativeMessagingHosts\com.nino.downloadhelper" /f
rmdir /s "%LOCALAPPDATA%\Expert_Downloader\companion"
```

## Vie privée

Le companion fonctionne en local. Il n’a pas de serveur, pas de télémétrie.
Il appelle ffmpeg pour le média demandé ; le referer, le user-agent et les
cookies du média servent uniquement à ce téléchargement.

## Sécurité

Le companion n’accepte que les adresses `http://` et `https://`.
Les protocoles `file:` et `data:` ne sont pas autorisés dans les playlists HLS.
Il ne contourne aucune protection DRM.
