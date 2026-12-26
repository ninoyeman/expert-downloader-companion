#!/usr/bin/env python3
"""Compagnon Firefox : reçoit une playlist HLS et écrit un vrai MP4."""

import base64
import json
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

MAX_MESSAGE = 1024 * 1024
FFMPEG_CANDIDATES = ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg")
if os.name == "nt":
    _local = os.environ.get("LOCALAPPDATA", "")
    _profile = os.environ.get("USERPROFILE", "")
    _programdata = os.environ.get("ProgramData", "")
    FFMPEG_CANDIDATES = tuple(
        candidate for candidate in (
            os.path.join(_local, "Microsoft", "WinGet", "Links", "ffmpeg.exe") if _local else "",
            os.path.join(_profile, "scoop", "shims", "ffmpeg.exe") if _profile else "",
            os.path.join(_programdata, "chocolatey", "bin", "ffmpeg.exe") if _programdata else "",
            r"C:\ffmpeg\bin\ffmpeg.exe",
        ) if candidate
    ) + FFMPEG_CANDIDATES

WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"}
NO_WINDOW_FLAGS = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")
TIME_RE = re.compile(r"time=(\d+):(\d\d):(\d\d(?:\.\d+)?)")

current_proc = None
muted = False
send_lock = threading.Lock()
cancel_event = threading.Event()
finished = threading.Event()
stdin_closed = threading.Event()
watcher_started = False


def send(obj):
    global muted
    if muted:
        return
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    try:
        with send_lock:
            sys.stdout.buffer.write(struct.pack("<I", len(data)))
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
    except BrokenPipeError:
        muted = True


def read_message():
    raw = sys.stdin.buffer.read(4)
    if len(raw) < 4:
        return None
    size = struct.unpack("<I", raw)[0]
    if size <= 0 or size > MAX_MESSAGE:
        raise ValueError("message trop long")
    data = sys.stdin.buffer.read(size)
    if len(data) < size:
        raise ValueError("message coupé")
    return json.loads(data.decode("utf-8"))


def wait_stdin_close():
    try:
        select.select([sys.stdin], [], [], 5)
    except Exception:
        return


def find_tool(name, candidates):
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return shutil.which(name)


def find_ffprobe(ffmpeg_path):
    if ffmpeg_path:
        base = Path(ffmpeg_path)
        # Sous Windows, ffmpeg.exe est accompagné de ffprobe.exe. Le suffixe
        # (vide sur macOS/Linux, .exe sous Windows) doit donc être conservé.
        sibling = base.with_name("ffprobe" + base.suffix)
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return str(sibling)
    return shutil.which("ffprobe")


def clean(value, limit):
    text = re.sub(r"[\r\n\x00]", "", str(value or ""))
    return text[:limit]


def safe_filename(name, extension=".mp4"):
    text = clean(name, 200)
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    for suffix in (".mp4", ".webm", ".mkv", ".mov", ".m4v"):
        if text.lower().endswith(suffix):
            text = text[: -len(suffix)].strip(" .")
            break
    text = text[:140].strip(" .")
    stem = text.split(".", 1)[0].strip().upper()
    if stem in WINDOWS_RESERVED_NAMES or re.fullmatch(r"(?:COM|LPT)[1-9]", stem):
        text = "_" + text
    return (text or "video") + extension


def extension_of(filename):
    lower = str(filename or "").lower()
    for suffix in (".mp4", ".webm", ".mkv", ".mov", ".m4v"):
        if lower.endswith(suffix):
            return suffix
    return ".mp4"


def windows_downloads_dir():
    """Dossier Téléchargements connu de Windows (y compris s'il est déplacé)."""
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        value = uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}")
        identifier = GUID(
            value.time_low,
            value.time_mid,
            value.time_hi_version,
            (ctypes.c_ubyte * 8)(*value.bytes[8:]),
        )
        path_ptr = ctypes.c_wchar_p()
        result = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(identifier), 0, None, ctypes.byref(path_ptr)
        )
        if result != 0:
            return None
        try:
            return Path(path_ptr.value) if path_ptr.value else None
        finally:
            ctypes.windll.ole32.CoTaskMemFree(path_ptr)
    except Exception:
        return None


def default_download_dir():
    if os.name == "nt":
        known = windows_downloads_dir()
        if known and known.is_dir():
            return known.resolve()
    return (Path.home() / "Downloads").resolve()


def target_folder(folder):
    if not folder:
        path = default_download_dir()
        path.mkdir(parents=True, exist_ok=True)
        return path
    path = Path(str(folder)).expanduser()
    if not path.is_absolute():
        raise ValueError("Dossier refusé")
    path = path.resolve()
    if not path.is_dir() or not os.access(path, os.W_OK):
        raise ValueError("Dossier inaccessible")
    return path


def output_path(filename, folder=None, extension=".mp4"):
    directory = target_folder(folder)
    name = safe_filename(filename, extension)
    candidate = (directory / name).resolve()
    if candidate.parent != directory:
        raise ValueError("Nom de fichier refusé")
    stem = candidate.stem
    # On réserve le nom en créant le fichier de façon atomique (O_EXCL).
    # Deux téléchargements simultanés ne peuvent plus choisir le même nom.
    for index in range(1, 1000):
        nxt = candidate if index == 1 else directory / f"{stem} ({index}){extension}"
        try:
            descriptor = os.open(nxt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.close(descriptor)
            return nxt
        except FileExistsError:
            continue
    raise ValueError("Trop de fichiers du même nom")


def choose_folder():
    script = 'POSIX path of (choose folder with prompt "Choisis le dossier des vidéos")'
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300,
            **NO_WINDOW_FLAGS,
        )
    except subprocess.TimeoutExpired:
        send({"type": "error", "detail": "Le choix du dossier a expiré"})
        return
    if proc.returncode != 0:
        detail = (proc.stderr or "") + (proc.stdout or "")
        if "-128" in detail or "user canceled" in detail.lower():
            send({"type": "cancel"})
            return
        send({"type": "error", "detail": "Impossible d'ouvrir le sélecteur de dossier"})
        return
    chosen = proc.stdout.strip()
    if chosen.endswith("/") and len(chosen) > 1:
        chosen = chosen[:-1]
    try:
        folder = target_folder(chosen)
    except (OSError, ValueError):
        send({"type": "error", "detail": "Dossier inaccessible"})
        return
    send({"type": "folder", "path": str(folder)})


def header_block(referer, origin, cookie):
    lines = []
    referer = clean(referer, 4000)
    origin = clean(origin, 4000)
    cookie = clean(cookie, 12000)
    if referer.lower().startswith(("http://", "https://")):
        lines.append("Referer: " + referer)
    if origin.lower().startswith(("http://", "https://")):
        lines.append("Origin: " + origin)
    if cookie:
        lines.append("Cookie: " + cookie)
    if not lines:
        return ""
    return "\r\n".join(lines) + "\r\n"


def http_url(value):
    url = clean(value, 8000).strip()
    if url.lower().startswith(("http://", "https://")) and " " not in url:
        return url
    return ""


def build_command(ffmpeg, url, headers, user_agent, output, use_bsf):
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel", "info",
        "-rw_timeout", "60000000",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_on_network_error", "1",
        "-reconnect_delay_max", "4",
        "-reconnect_max_retries", "8",
        "-protocol_whitelist", "http,https,tcp,tls,crypto",
        "-extension_picky", "0",
        "-allowed_extensions", "ALL",
    ]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    if headers:
        cmd += ["-headers", headers]
    cmd += ["-i", url, "-sn", "-dn", "-c", "copy", "-movflags", "+faststart"]
    if use_bsf:
        cmd += ["-bsf:a", "aac_adtstoasc"]
    cmd.append(str(output))
    return cmd


class HlsErreur(Exception):
    """Erreur lisible pendant le téléchargement de fragments HLS."""


class HlsAnnule(Exception):
    """Téléchargement HLS interrompu par l'utilisateur."""


def _hls_attributs(texte):
    """Attributs d'une balise HLS : NAME="valeur" ou NAME=valeur."""
    resultat = {}
    for m in re.finditer(r'([A-Za-z0-9-]+)\s*=\s*("(?:\\.|[^"])*"|[^,]*)', texte):
        valeur = m.group(2).strip()
        if len(valeur) >= 2 and valeur[0] == '"' and valeur[-1] == '"':
            valeur = valeur[1:-1]
        resultat[m.group(1)] = valeur
    return resultat


def _hls_entetes(block, user_agent):
    """Transforme le bloc « Referer: …\r\nOrigin: … » en dictionnaire HTTP."""
    entetes = {"Accept": "*/*", "Accept-Encoding": "identity"}
    if user_agent:
        entetes["User-Agent"] = user_agent
    for ligne in (block or "").splitlines():
        if ":" not in ligne:
            continue
        nom, valeur = ligne.split(":", 1)
        nom = nom.strip()
        if nom:
            entetes[nom] = valeur.strip()
    return entetes


def _hls_lire(url, entetes, limite=8 * 1024 * 1024):
    """Lit une playlist HLS (petit fichier texte)."""
    try:
        requete = urllib.request.Request(url, headers=entetes)
        with urllib.request.urlopen(requete, timeout=30) as reponse:
            if getattr(reponse, "status", 200) not in (200, 206):
                raise HlsErreur("Playlist HLS refusée")
            donnees = reponse.read(limite + 1)
    except HlsErreur:
        raise
    except urllib.error.HTTPError as exc:
        raise HlsErreur("Playlist HLS refusée (HTTP " + str(exc.code) + ")")
    except Exception as exc:
        raise HlsErreur("Playlist HLS illisible : " + str(exc)[:100])
    if len(donnees) > limite:
        raise HlsErreur("Playlist HLS trop grande")
    return donnees.decode("utf-8-sig", "replace")


def _hls_analyser_media(texte, base):
    """Liste les segments et leur plage d'octets d'une playlist HLS média.

    Gère EXT-X-MAP (init fMP4) et EXT-X-BYTERANGE avec ou sans offset.
    Un segment sans BYTERANGE est accepté (length = None, téléchargement entier).
    """
    segments = []
    init = None
    attente = None
    duree_attente = 0.0
    duree_totale = 0.0
    prochain_offset = 0

    for brut in texte.splitlines():
        ligne = brut.strip()
        if not ligne:
            continue
        if ligne.startswith("#EXT-X-MAP:"):
            a = _hls_attributs(ligne.split(":", 1)[1])
            uri = a.get("URI") or ""
            if not uri:
                continue
            url = urllib.parse.urljoin(base, uri)
            if not url.startswith(("http://", "https://")):
                raise HlsErreur("Adresse de playlist refusée")
            longueur = offset = None
            if a.get("BYTERANGE"):
                m = re.fullmatch(r"(\d+)(?:@(\d+))?", a["BYTERANGE"].strip())
                if not m:
                    raise HlsErreur("Plage d'octets HLS invalide")
                longueur = int(m.group(1))
                offset = int(m.group(2)) if m.group(2) else 0
            init = {"url": url, "length": longueur, "offset": offset}
        elif ligne.startswith("#EXT-X-BYTERANGE:"):
            m = re.fullmatch(r"(\d+)(?:@(\d+))?", ligne.split(":", 1)[1].strip())
            if not m:
                raise HlsErreur("Plage d'octets HLS invalide")
            longueur = int(m.group(1))
            offset = int(m.group(2)) if m.group(2) else prochain_offset
            attente = (longueur, offset)
            prochain_offset = offset + longueur
        elif ligne.startswith("#EXTINF:"):
            try:
                duree_attente = float(ligne.split(":", 1)[1].split(",", 1)[0])
            except ValueError:
                duree_attente = 0.0
        elif ligne.startswith("#"):
            continue
        else:
            url = urllib.parse.urljoin(base, ligne)
            if not url.startswith(("http://", "https://")):
                raise HlsErreur("Adresse de segment refusée")
            if attente is None:
                longueur = offset = None
            else:
                longueur, offset = attente
            segments.append({
                "url": url,
                "length": longueur,
                "offset": offset,
                "duration": duree_attente,
            })
            duree_totale += duree_attente
            attente = None
            duree_attente = 0.0

    return {"init": init, "segments": segments, "duration": duree_totale}


def _hls_choisir_master(texte, base):
    """Choisit la meilleure variante vidéo et sa piste audio par défaut."""
    audios = []
    variantes = []
    lignes = texte.splitlines()
    for i, brut in enumerate(lignes):
        ligne = brut.strip()
        if ligne.startswith("#EXT-X-MEDIA:"):
            a = _hls_attributs(ligne.split(":", 1)[1])
            if a.get("TYPE") == "AUDIO" and a.get("URI"):
                audios.append(a)
        elif ligne.startswith("#EXT-X-STREAM-INF:"):
            a = _hls_attributs(ligne.split(":", 1)[1])
            j = i + 1
            while j < len(lignes) and (not lignes[j].strip() or lignes[j].lstrip().startswith("#")):
                j += 1
            if j < len(lignes):
                try:
                    bande = int(a.get("BANDWIDTH") or 0)
                except ValueError:
                    bande = 0
                variantes.append((bande, a, urllib.parse.urljoin(base, lignes[j].strip())))
    if not variantes:
        return None

    _, meilleur, video_url = max(variantes, key=lambda item: item[0])
    groupe = meilleur.get("AUDIO") or ""
    candidates = [a for a in audios if groupe and a.get("GROUP-ID") == groupe]
    if not candidates:
        candidates = audios
    audio_url = None
    if candidates:
        defaut = next((a for a in candidates if (a.get("DEFAULT") or "").upper() == "YES"), None)
        choix = defaut or candidates[0]
        audio_url = urllib.parse.urljoin(base, choix["URI"])
    return {"video_url": video_url, "audio_url": audio_url}


def _hls_arret(arret):
    return cancel_event.is_set() or (arret is not None and arret.is_set())


def _hls_telecharger_partie(url, offset, length, destination, entetes, arret, essais=3):
    """Télécharge un fragment (ou une plage d'octets) et le vérifie en taille."""
    for essai in range(essais):
        if _hls_arret(arret):
            raise HlsAnnule()
        try:
            h = dict(entetes)
            if length is not None:
                h["Range"] = "bytes=" + str(offset) + "-" + str(offset + length - 1)
            requete = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(requete, timeout=30) as reponse:
                if length is not None and getattr(reponse, "status", 200) != 206:
                    raise HlsErreur("Le CDN ignore la plage d'octets demandée")
                reste = length
                with destination.open("wb") as sortie:
                    while True:
                        if _hls_arret(arret):
                            raise HlsAnnule()
                        bloc = reponse.read(65536 if reste is None else min(65536, reste))
                        if not bloc:
                            break
                        sortie.write(bloc)
                        if reste is not None:
                            reste -= len(bloc)
                            if reste <= 0:
                                break
            if length is not None and reste != 0:
                raise HlsErreur("Fragment HLS incomplet")
            return
        except HlsAnnule:
            raise
        except Exception as exc:
            if essai == essais - 1:
                if isinstance(exc, urllib.error.HTTPError):
                    detail = "HTTP " + str(exc.code)
                elif isinstance(exc, urllib.error.URLError):
                    detail = str(exc.reason)[:100]
                else:
                    detail = str(exc)[:100]
                raise HlsErreur("Fragment HLS : " + detail)
            time.sleep(0.5 * (essai + 1))


def _hls_telecharger_piste(info, entetes, destination, libelle):
    """Télécharge tous les fragments d'une playlist dans un fMP4 concaténé."""
    morceaux = info.get("segments") or []
    if not morceaux:
        raise HlsErreur("Playlist HLS vide")
    dossier = destination.parent / (".fragments-" + destination.stem)
    dossier.mkdir(exist_ok=True)
    arret = threading.Event()
    fait = 0.0
    dernier = time.monotonic()
    total = float(info.get("duration") or 0.0)

    if info.get("init"):
        init = info["init"]
        _hls_telecharger_partie(
            init["url"], init.get("offset") or 0, init.get("length"),
            dossier / "init.bin", entetes, arret,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        taches = {}
        try:
            for i, morceau in enumerate(morceaux):
                taches[pool.submit(
                    _hls_telecharger_partie,
                    morceau["url"], morceau.get("offset") or 0, morceau.get("length"),
                    dossier / (str(i).zfill(6) + ".bin"), entetes, arret,
                )] = i
            for future in as_completed(taches):
                i = taches[future]
                future.result()
                fait += float(morceaux[i].get("duration") or 0.0)
                maintenant = time.monotonic()
                if maintenant - dernier >= 0.75:
                    dernier = maintenant
                    pct = int(fait * 100 / total) if total > 0 else 0
                    send({
                        "type": "progress",
                        "detail": "Téléchargement " + libelle + " " + str(pct) + " % · " + clock(fait),
                    })
        except BaseException:
            arret.set()
            raise

    with destination.open("wb") as sortie:
        init_path = dossier / "init.bin"
        if init_path.exists():
            with init_path.open("rb") as entree:
                shutil.copyfileobj(entree, sortie, 1024 * 1024)
        for i in range(len(morceaux)):
            with (dossier / (str(i).zfill(6) + ".bin")).open("rb") as entree:
                shutil.copyfileobj(entree, sortie, 1024 * 1024)

    if total > 0:
        send({"type": "progress", "detail": "Téléchargement " + libelle + " 100 % · " + clock(total)})
    return total


def _hls_pistes(ffprobe, url, headers, user_agent):
    """Ensemble des types de pistes (video, audio…) lus par ffprobe, ou None."""
    if not ffprobe:
        return None
    cmd = [ffprobe, "-v", "error", "-extension_picky", "0", "-allowed_extensions", "ALL"]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    if headers:
        cmd += ["-headers", headers]
    cmd += ["-show_entries", "stream=codec_type", "-of", "csv=p=0", url]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=30,
            **NO_WINDOW_FLAGS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return {ligne.strip() for ligne in proc.stdout.splitlines() if ligne.strip()}


def convert_hls_par_plages(ffmpeg, ffprobe, url, headers, user_agent, output):
    """Contourne le bug ffmpeg des playlists HLS en EXT-X-BYTERANGE.

    Retourne None si la playlist n'utilise pas de byte-range (on garde alors
    le chemin ffmpeg historique), True si le MP4 a été écrit, False en erreur.
    """
    if ".m3u8" not in url.lower():
        return None
    entetes = _hls_entetes(headers, user_agent)
    temporaire = None
    try:
        texte = _hls_lire(url, entetes)
        if "#EXTM3U" not in texte[:100]:
            return None
        audio_info = None
        if "#EXT-X-STREAM-INF" in texte:
            choix = _hls_choisir_master(texte, url)
            if not choix:
                return None
            video_url = choix.get("video_url")
            audio_url = choix.get("audio_url")
            if not video_url:
                return None
            video_texte = _hls_lire(video_url, entetes)
            if "#EXT-X-BYTERANGE" not in video_texte:
                # Certains masters HLS font échouer le démultiplexeur HLS de
                # ffmpeg (il ne voit alors que les pistes audio du groupe).
                # Si la variante vidéo contient elle-même l'audio, on la lit
                # directement : même contenu, sans passer par le master.
                if "#EXT-X-STREAM-INF" in video_texte:
                    return None
                pistes = _hls_pistes(ffprobe, video_url, headers, user_agent)
                if pistes and "video" in pistes and "audio" in pistes:
                    return convert(ffmpeg, ffprobe, video_url, headers, user_agent, output)
                return None
            if "#EXT-X-KEY:" in video_texte:
                return None
            video_info = _hls_analyser_media(video_texte, video_url)
            if audio_url:
                audio_texte = _hls_lire(audio_url, entetes)
                if "#EXT-X-BYTERANGE" in audio_texte and "#EXT-X-KEY:" not in audio_texte:
                    audio_info = _hls_analyser_media(audio_texte, audio_url)
        else:
            if "#EXT-X-BYTERANGE" not in texte or "#EXT-X-KEY:" in texte:
                return None
            video_info = _hls_analyser_media(texte, url)

        if not video_info.get("segments"):
            return None

        temporaire = Path(tempfile.mkdtemp(prefix="expert-hls-"))
        video_local = temporaire / "video.mp4"
        audio_local = temporaire / "audio.mp4" if audio_info else None
        duree = _hls_telecharger_piste(video_info, entetes, video_local, "vidéo")
        if audio_local:
            _hls_telecharger_piste(audio_info, entetes, audio_local, "audio")

        if cancel_event.is_set():
            raise HlsAnnule()
        send({"type": "progress", "detail": "Assemblage vidéo + audio…"})
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(video_local)]
        if audio_local:
            cmd += ["-i", str(audio_local), "-map", "0:v:0", "-map", "1:a:0"]
        cmd += ["-c", "copy", "-movflags", "+faststart", str(output)]
        code, tail = run_ffmpeg(cmd, lambda ligne: None)
        if cancel_event.is_set():
            raise HlsAnnule()
        if code != 0:
            remove_file(output)
            send({"type": "error", "detail": short_error(tail)})
            return False
        probleme = validate_output(ffprobe, output, duree)
        if probleme:
            remove_file(output)
            send({"type": "error", "detail": probleme})
            return False
        return True
    except HlsAnnule:
        remove_file(output)
        send({"type": "cancel"})
        return False
    except HlsErreur as exc:
        remove_file(output)
        send({"type": "error", "detail": str(exc)[:160]})
        return False
    finally:
        if temporaire is not None:
            shutil.rmtree(temporaire, ignore_errors=True)


def seconds_of(match):
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))


def clock(seconds):
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_progress(duration, current):
    if duration and duration > 0:
        percent = max(0, min(99, int(current * 100 / duration)))
        return f"Téléchargement {percent} % · {clock(current)}"
    return f"Téléchargement {clock(current)}"


def kill_child():
    proc = current_proc
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def stop_child(signum=None, frame=None):
    cancel_event.set()
    kill_child()
    if signum is not None:
        raise SystemExit(0)


def watch_stop():
    while not finished.is_set():
        try:
            message = read_message()
        except Exception:
            stdin_closed.set()
            if not finished.is_set():
                cancel_event.set()
                kill_child()
            return
        if message is None:
            stdin_closed.set()
            if not finished.is_set():
                cancel_event.set()
                kill_child()
            return
        if str(message.get("action") or "") == "stop":
            cancel_event.set()
            kill_child()
            stdin_closed.set()
            return


def run_ffmpeg(cmd, on_line):
    global current_proc
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        **NO_WINDOW_FLAGS,
    )
    current_proc = proc
    if cancel_event.is_set():
        # Un « stop » a pu arriver pendant le Popen (current_proc était encore
        # vide) : on vient de le rater, il faut arrêter ffmpeg maintenant.
        try:
            proc.terminate()
        except OSError:
            pass
    tail = bytearray()
    pending = bytearray()
    try:
        while True:
            # read1() rend la main dès qu'un morceau est disponible. read()
            # attendait d'avoir 512 octets : la progression sautait par blocs.
            chunk = proc.stderr.read1(4096)
            if not chunk:
                break
            pending.extend(chunk)
            while True:
                cuts = [i for i in (pending.find(b"\r"), pending.find(b"\n")) if i != -1]
                if not cuts:
                    if len(pending) > 8192:
                        piece = bytes(pending[:8192])
                        del pending[:8192]
                        on_line(piece.decode("utf-8", "replace"))
                        tail.extend(piece + b"\n")
                    break
                cut = min(cuts)
                piece = bytes(pending[:cut])
                del pending[: cut + 1]
                if not piece:
                    continue
                on_line(piece.decode("utf-8", "replace"))
                tail.extend(piece + b"\n")
                if len(tail) > 65536:
                    del tail[:-65536]
        if pending:
            piece = bytes(pending)
            on_line(piece.decode("utf-8", "replace"))
            tail.extend(piece)
        code = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
        current_proc = None
    return code, tail.decode("utf-8", "replace")


def short_error(text):
    chosen = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("frame=") or line.startswith("size="):
            continue
        if re.search(r"error|invalid|failed|refused|denied|forbidden|not found|no such", line, re.I):
            chosen = line
    if not chosen:
        for raw in reversed(text.splitlines()):
            line = raw.strip()
            if line and not line.startswith(("frame=", "size=")):
                chosen = line
                break
    chosen = re.sub(r"^\[[^\]]+\]\s*", "", chosen)
    return (chosen[:160] or "ffmpeg a échoué")


def bsf_rejected(text):
    low = text.lower()
    return "aac_adtstoasc" in low or "bitstream filter" in low


def stream_types(ffprobe, path):
    try:
        proc = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-show_entries", "stream=codec_type",
                "-of", "csv=p=0",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=30,
            **NO_WINDOW_FLAGS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def validate_output(ffprobe, path, expected_duration=None):
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return "Fichier vide"
    except OSError:
        return ""
    if size < 32:
        return "Fichier vide"
    head = b""
    try:
        with path.open("rb") as handle:
            head = handle.read(12)
    except OSError:
        head = b""
    if head and (len(head) < 8 or head[4:8] != b"ftyp"):
        return "Le fichier produit n'est pas un MP4"
    if not ffprobe:
        return ""
    kinds = stream_types(ffprobe, path)
    if not kinds:
        return ""
    if "video" not in kinds:
        return "Le MP4 n'a pas de vidéo, il a été supprimé."
    if expected_duration and expected_duration > 0:
        try:
            proc = subprocess.run(
                [
                    ffprobe, "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=nw=1:nk=1",
                    str(path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=30,
                **NO_WINDOW_FLAGS,
            )
            duree_reelle = float((proc.stdout or "").strip()) if proc.returncode == 0 else 0
        except (OSError, subprocess.TimeoutExpired, ValueError):
            duree_reelle = 0
        if duree_reelle and duree_reelle < expected_duration * 0.95:
            return (
                "Téléchargement incomplet : "
                + clock(duree_reelle) + " sur " + clock(expected_duration)
            )
    return ""


def remove_file(path):
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError:
        return


def convert(ffmpeg, ffprobe, url, headers, user_agent, output):
    par_plages = convert_hls_par_plages(ffmpeg, ffprobe, url, headers, user_agent, output)
    if par_plages is not None:
        return par_plages

    state = {"duration": None, "last": 0.0}

    def on_line(line):
        found = DURATION_RE.search(line)
        if found:
            state["duration"] = seconds_of(found)
        clocked = TIME_RE.search(line)
        if not clocked:
            return
        now = time.monotonic()
        if now - state["last"] < 0.8:
            return
        state["last"] = now
        send({
            "type": "progress",
            "detail": format_progress(state["duration"], seconds_of(clocked)),
        })

    last_tail = ""
    for use_bsf in (True, False):
        if cancel_event.is_set():
            remove_file(output)
            send({"type": "cancel"})
            return False
        cmd = build_command(ffmpeg, url, headers, user_agent, output, use_bsf)
        code, tail = run_ffmpeg(cmd, on_line)
        last_tail = tail
        if cancel_event.is_set():
            remove_file(output)
            send({"type": "cancel"})
            return False
        try:
            problem = validate_output(ffprobe, output, state["duration"]) if code == 0 else "échec"
        except OSError:
            problem = "" if code == 0 else "échec"
        if code == 0 and not problem:
            return True
        remove_file(output)
        if code == 0 and problem:
            send({"type": "error", "detail": problem})
            return False
        if use_bsf and bsf_rejected(tail):
            send({"type": "progress", "detail": "Nouvel essai sans le filtre audio…"})
            continue
        break
    send({"type": "error", "detail": short_error(last_tail)})
    return False


def save_copy(ffmpeg, url, headers, user_agent, output):
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel", "error",
        "-rw_timeout", "60000000",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_on_network_error", "1",
        "-reconnect_delay_max", "4",
        "-reconnect_max_retries", "8",
    ]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    if headers:
        cmd += ["-headers", headers]
    cmd += ["-i", url, "-c", "copy"]
    if str(output).lower().endswith(".mp4"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(output))
    code, tail = run_ffmpeg(cmd, lambda line: None)
    if cancel_event.is_set():
        remove_file(output)
        send({"type": "cancel"})
        return False
    try:
        size = output.stat().st_size if output.is_file() else 0
    except OSError:
        size = 32 if code == 0 else 0
    if code != 0 or size < 32:
        remove_file(output)
        send({"type": "error", "detail": short_error(tail)})
        return False
    return True


def begin_watch():
    global watcher_started
    if watcher_started:
        return
    watcher_started = True
    threading.Thread(target=watch_stop, daemon=True).start()


def run_job(message):
    begin_watch()
    try:
        run_job_body(message)
    finally:
        finished.set()
        stdin_closed.wait(5)


def run_job_body(message):
    if not isinstance(message, dict):
        send({"type": "error", "detail": "Message illisible"})
        return
    url = http_url(message.get("url"))
    if not url:
        send({"type": "error", "detail": "Adresse refusée"})
        return
    ffmpeg = find_tool("ffmpeg", FFMPEG_CANDIDATES)
    if not ffmpeg:
        send({"type": "error", "detail": "ffmpeg introuvable"})
        return
    mode = str(message.get("mode") or "hls")
    extension = extension_of(message.get("filename")) if mode == "file" else ".mp4"
    try:
        destination = output_path(message.get("filename"), message.get("folder") or "", extension)
    except OSError:
        send({"type": "error", "detail": "Dossier inaccessible"})
        return
    except ValueError as exc:
        send({"type": "error", "detail": str(exc)})
        return
    headers = header_block(
        message.get("referer"),
        message.get("origin"),
        message.get("cookie"),
    )
    user_agent = clean(message.get("userAgent"), 500)
    send({"type": "progress", "detail": "Téléchargement…"})
    saved = False
    try:
        saved = (
            save_copy(ffmpeg, url, headers, user_agent, destination)
            if mode == "file"
            else convert(ffmpeg, find_ffprobe(ffmpeg), url, headers, user_agent, destination)
        )
    finally:
        if not saved:
            remove_file(destination)
    if saved:
        send({"type": "done", "path": str(destination)})


def read_duration(ffprobe, url, headers, user_agent):
    if not ffprobe:
        return 0
    cmd = [
        ffprobe, "-v", "error",
        "-rw_timeout", "15000000",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
    ]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    if headers:
        cmd += ["-headers", headers]
    cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto"]
    cmd.append(url)
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=20,
            **NO_WINDOW_FLAGS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    try:
        value = float((proc.stdout or "").strip())
    except ValueError:
        return 0
    if value != value or value <= 0 or value > 48 * 3600:
        return 0
    return value


def render_preview(ffmpeg, ffprobe, url, headers, user_agent):
    duration = read_duration(ffprobe, url, headers, user_agent)
    start = 0 if duration < 8 else max(0, duration / 2 - 1.5)
    handle = tempfile.NamedTemporaryFile(prefix="expert-apercu-", suffix=".mp4", delete=False)
    output = Path(handle.name)
    handle.close()
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel", "error",
        "-rw_timeout", "20000000",
        "-ss", f"{start:.3f}",
    ]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    if headers:
        cmd += ["-headers", headers]
    cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto"]
    cmd += [
        "-i", url,
        "-t", "3",
        "-an",
        "-vf", "scale=336:-2",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "32",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(output),
    ]
    try:
        code, tail = run_ffmpeg(cmd, lambda line: None)
        if cancel_event.is_set():
            raise ValueError("Annulé")
        try:
            size = output.stat().st_size if output.is_file() else 0
        except OSError:
            size = 0
        if code != 0 or size < 32:
            raise ValueError(short_error(tail))
        data = output.read_bytes()
        if len(data) < 32 or data[4:8] != b"ftyp":
            raise ValueError("Aperçu illisible")
        return data
    finally:
        remove_file(output)


def send_preview(data):
    step = 480000
    for index in range(0, len(data), step):
        piece = data[index:index + step]
        send({"type": "chunk", "b64": base64.b64encode(piece).decode("ascii")})
    send({"type": "preview"})


def run_preview_job(message):
    begin_watch()
    try:
        run_preview_body(message)
    finally:
        finished.set()
        stdin_closed.wait(5)


def run_preview_body(message):
    url = http_url(message.get("url"))
    if not url:
        send({"type": "error", "detail": "Adresse refusée"})
        return
    ffmpeg = find_tool("ffmpeg", FFMPEG_CANDIDATES)
    if not ffmpeg:
        send({"type": "error", "detail": "ffmpeg introuvable"})
        return
    headers = header_block(
        message.get("referer"),
        message.get("origin"),
        message.get("cookie"),
    )
    user_agent = clean(message.get("userAgent"), 500)
    try:
        data = render_preview(ffmpeg, find_ffprobe(ffmpeg), url, headers, user_agent)
    except ValueError as exc:
        detail = str(exc).strip()[:160] or "Aperçu impossible"
        if cancel_event.is_set() or detail == "Annulé":
            send({"type": "cancel"})
        else:
            send({"type": "error", "detail": detail})
        return
    except OSError:
        send({"type": "error", "detail": "Aperçu impossible"})
        return
    send_preview(data)


def dispatch(message):
    if not isinstance(message, dict):
        send({"type": "error", "detail": "Message illisible"})
        return
    action = str(message.get("action") or "download")
    if action == "choose-folder":
        choose_folder()
        return
    if action == "info":
        send({"type": "info", "ffmpeg": find_tool("ffmpeg", FFMPEG_CANDIDATES) or ""})
        return
    if action == "preview":
        run_preview_job(message)
        return
    run_job(message)


def main():
    signal.signal(signal.SIGTERM, stop_child)
    signal.signal(signal.SIGINT, stop_child)
    try:
        message = read_message()
    except Exception:
        send({"type": "error", "detail": "Message illisible"})
        return
    if message is None:
        return
    try:
        dispatch(message)
    except Exception as exc:
        detail = str(exc).strip()[:160] or "Échec"
        send({"type": "error", "detail": detail})
    if not watcher_started:
        wait_stdin_close()


if __name__ == "__main__":
    main()
