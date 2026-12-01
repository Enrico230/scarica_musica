
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

import requests
import yt_dlp
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, USLT, SYLT, Encoding

# Controlla che ffmpeg sia installato
if not shutil.which("ffmpeg"):
    print("❌ ffmpeg non trovato. Installalo con:")
    print("   sudo apt install ffmpeg        (Linux)")
    print("   winget install ffmpeg          (Windows)")
    sys.exit(1)
else:
    v = subprocess.check_output(["ffmpeg", "-version"], stderr=subprocess.STDOUT).decode().splitlines()[0]
    print(f"✅ ffmpeg trovato: {v}")

# Rileva runtime JavaScript disponibili (richiesti dalle versioni recenti di yt-dlp per YouTube)
JS_RUNTIMES = {}
if shutil.which("deno"):
    JS_RUNTIMES["deno"] = {}
if shutil.which("node"):
    JS_RUNTIMES["node"] = {}

print(f"ℹ️  yt-dlp versione: {yt_dlp.version.__version__}")
if JS_RUNTIMES:
    print(f"✅ Runtime JS attivi per yt-dlp: {', '.join(JS_RUNTIMES.keys())}")
else:
    print("⚠️  Nessun runtime JS (deno/node) trovato: alcuni video YouTube potrebbero fallire.")

COOKIES_FILE = "cookies.txt"
if os.path.exists(COOKIES_FILE):
    print(f"🍪 File cookies trovato: {COOKIES_FILE}\n")
else:
    print()

# Cartella di output
OUTPUT_DIR = "canzoni"
os.makedirs(OUTPUT_DIR, exist_ok=True)

# Legge le canzoni rimuovendo i duplicati mantenendo l'ordine originale
with open("canzoni.txt", "r", encoding="utf-8-sig") as f:
    canzoni_grezze = [line.strip() for line in f if line.strip()]
    canzoni = list(dict.fromkeys(canzoni_grezze))

# Lock per stampare sulla console in modo ordinato
print_lock = threading.Lock()

def safe_print(msg):
    with print_lock:
        print(msg)


def cerca_copertina_deezer(query):
    """
    Cerca la copertina su Deezer.
    Restituisce (cover_url, details_str) o (None, None).
    """
    try:
        query_pulita = re.sub(r'\s*[\(\[](feat|ft)\..*?[\)\]]', '', query, flags=re.IGNORECASE).strip()
        r = requests.get(
            "https://api.deezer.com/search",
            params={"q": query_pulita},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json().get("data", [])
        if data:
            album = data[0].get("album", {})
            cover_url = album.get("cover_xl") or album.get("cover_big")
            if cover_url:
                artista = data[0].get("artist", {}).get("name", "?")
                traccia = data[0].get("title", "?")
                return cover_url, f"{artista} - {traccia}"
    except Exception:
        pass
    return None, None


def cerca_testo_lrclib(artista, titolo):
    """
    Cerca il testo sincronizzato (LRC) su LRCLIB.
    Restituisce (synced_lyrics, plain_lyrics) o (None, None).
    """
    if not artista or not titolo:
        return None, None
    try:
        artista_p = re.sub(r'\s*[\(\[](feat|ft)\..*?[\)\]]', '', artista, flags=re.IGNORECASE).strip()
        titolo_p  = re.sub(r'\s*[\(\[](feat|ft)\..*?[\)\]]', '', titolo,  flags=re.IGNORECASE).strip()
        titolo_p  = re.sub(r'\s*-\s*(Remaster|Remastered|Radio Edit|Edit).*', '', titolo_p, flags=re.IGNORECASE).strip()

        r = requests.get(
            "https://lrclib.net/api/search",
            params={"artist_name": artista_p, "track_name": titolo_p},
            headers={"User-Agent": "ScaricaMusica/1.0"},
            timeout=10,
        )
        if r.status_code == 200:
            results = r.json()
            if results:
                return results[0].get("syncedLyrics"), results[0].get("plainLyrics")
    except Exception:
        pass
    return None, None


def formatta_titolo(info, canzone_originale):
    """
    Costruisce il nome file nel formato: Titolo - Artista
    Esempio: Italiano Anthem - Sfera Ebbasta
    """
    # Normalizza tutti i tipi di trattino (–, —, −) al trattino standard -
    canzone_originale = re.sub(r'\s*[\u2013\u2014\u2212]\s*', ' - ', canzone_originale)

    if " - " in canzone_originale:
        parti = canzone_originale.split(" - ", 1)
        artista = parti[0].strip()
        titolo  = parti[1].strip()
        return f"{titolo} - {artista}", artista, titolo

    artista = (info.get("artist") or info.get("uploader") or "").replace(" - Topic", "").strip()
    titolo  =  info.get("track") or info.get("title") or canzone_originale
    if artista and artista.lower() in titolo.lower():
        titolo = re.sub(re.escape(artista), "", titolo, flags=re.IGNORECASE).strip(" -,")
    if artista:
        return f"{titolo} - {artista}", artista, titolo
    return titolo, "", titolo


def safe_replace(src, dst, retries=5, delay=0.5):
    """Sostituisce un file in modo sicuro gestendo i blocchi temporanei di Windows (WinError 32)."""
    import time
    for i in range(retries):
        try:
            os.replace(src, dst)
            return
        except OSError:
            if i == retries - 1:
                raise
            time.sleep(delay)


def normalizza_volume(mp3_path, logs):
    """
    Normalizza il volume dell'mp3 usando il filtro loudnorm di ffmpeg
    secondo lo standard EBU R128 (-14 LUFS), lo stesso usato da Spotify e YouTube.
    Funziona in due passate:
      1. Analizza il file per misurare i valori reali di loudness
      2. Applica la correzione precisa basata sull'analisi
    """
    try:
        tmp_path = mp3_path.replace(".mp3", "_norm.mp3")

        # — Passata 1: analisi —
        # ffmpeg stampa le statistiche loudnorm su stderr in formato JSON
        analisi = subprocess.run([
            "ffmpeg", "-y", "-loglevel", "info",
            "-i", mp3_path,
            "-af", "loudnorm=I=-14:TP=-1:LRA=11:print_format=json",
            "-f", "null", "-"
        ], capture_output=True, text=True, encoding="utf-8", errors="replace")

        # Estrae il JSON dalle ultime righe di stderr
        stderr = analisi.stderr or ""
        stdout = analisi.stdout or ""
        testo_analisi = stderr + stdout
        json_match = re.search(r'\{[^{}]+\}', testo_analisi, re.DOTALL)
        if not json_match:
            logs.append("  ⚠️  Normalizzazione: impossibile leggere i dati di analisi.")
            return

        stats = json.loads(json_match.group())
        input_i   = stats.get("input_i",   "-14")
        input_tp  = stats.get("input_tp",  "-1")
        input_lra = stats.get("input_lra", "11")
        input_thresh = stats.get("input_thresh", "-24")
        target_offset = stats.get("target_offset", "0")

        # — Passata 2: normalizzazione con i valori misurati —
        loudnorm_filter = (
            f"loudnorm=I=-14:TP=-1:LRA=11"
            f":measured_I={input_i}"
            f":measured_TP={input_tp}"
            f":measured_LRA={input_lra}"
            f":measured_thresh={input_thresh}"
            f":offset={target_offset}"
            f":linear=true"
        )
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", mp3_path,
            "-af", loudnorm_filter,
            "-ar", "44100",
            "-b:a", "192k",
            tmp_path
        ], check=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)

        safe_replace(tmp_path, mp3_path)
        logs.append("  🔊 Volume normalizzato (EBU R128, -14 LUFS)")

    except Exception as e:
        logs.append(f"  ⚠️  Errore normalizzazione volume: {e}")
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except:
                pass


def incorpora_copertina(mp3_path, cover_url, logs):
    """Scarica la copertina e la incorpora nell'mp3 tramite ffmpeg."""
    cover_path = mp3_path.replace(".mp3", "_cover.jpg")
    try:
        r = requests.get(cover_url, timeout=10)
        with open(cover_path, "wb") as f:
            f.write(r.content)

        tmp_path = mp3_path.replace(".mp3", "_tmp.mp3")
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", mp3_path,
            "-i", cover_path,
            "-map", "0:a", "-map", "1:v",
            "-c:a", "copy", "-c:v", "mjpeg",
            "-metadata:s:v", "title=Album cover",
            "-metadata:s:v", "comment=Cover (front)",
            "-id3v2_version", "3",
            tmp_path
        ], check=True, stdin=subprocess.DEVNULL)

        safe_replace(tmp_path, mp3_path)
        logs.append("  🖼️  Copertina incorporata!")

    except Exception as e:
        logs.append(f"  ⚠️  Impossibile incorporare la copertina: {e}")
    finally:
        if os.path.exists(cover_path):
            try:
                os.remove(cover_path)
            except:
                pass


def incorpora_testo(mp3_path, synced_lyrics, plain_lyrics, logs):
    """Incorpora il testo nell'mp3 tramite mutagen."""
    try:
        audio = MP3(mp3_path, ID3=ID3)
        try:
            audio.add_tags()
        except Exception:
            pass

        testo_da_incorporare = plain_lyrics or synced_lyrics or ""
        if testo_da_incorporare:
            audio.tags.setall("USLT", [USLT(encoding=3, lang='ita', desc='', text=testo_da_incorporare)])

        if synced_lyrics:
            sylt_data = []
            for line in synced_lyrics.splitlines():
                match = re.match(r'\[(\d{2}):(\d{2})\.?(\d{0,2})\]\s*(.*)', line)
                if match:
                    minutes = int(match.group(1))
                    seconds = int(match.group(2))
                    centis  = int(match.group(3)) if match.group(3) else 0
                    ms = (minutes * 60 + seconds) * 1000 + centis * 10
                    sylt_data.append((match.group(4), ms))
            if sylt_data:
                audio.tags.setall("SYLT", [SYLT(
                    encoding=Encoding.UTF8,
                    lang='ita', format=2, type=1, desc='',
                    text=sylt_data
                )])

        audio.save()
        logs.append("  📝 Testo sincronizzato incorporato nell'MP3!")
        return True
    except Exception as e:
        logs.append(f"  ⚠️  Impossibile incorporare il testo: {e}")
        return False


# Errori non fatali che portano a provare il prossimo client
ERRORI_RETRY = (
    "403",
    "Forbidden",
    "format is not available",
    "Requested format",
    "Please sign in",
    "Sign in to confirm",
    "not a bot",
)

# None usa i client predefiniti di yt-dlp (più aggiornati), seguiti dai fallback singoli
CLIENT_FALLBACK_LIST = [
    None,
    ["tv"],
    ["web_safari"],
    ["android_vr"],
    ["mweb"],
    ["android"],
    ["web"],
]


class _YdlLogger:
    """Cattura log di yt-dlp per evitare spam su stderr durante i tentativi di fallback."""

    def __init__(self):
        self.warnings = []
        self.errors = []

    def debug(self, msg):
        pass

    def warning(self, msg):
        self.warnings.append(msg)

    def error(self, msg):
        self.errors.append(msg)


# Opzioni base yt-dlp
ydl_opts_base = {
    "quiet": True,
    "no_warnings": False,
    # ba/b permette il fallback al flusso combinato (audio+video) se l'audio-only è nascosto da YouTube
    "format": "ba/b",
    "postprocessors": [
        {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
        {"key": "FFmpegMetadata", "add_metadata": True},
    ],
    "postprocessor_args": ["-ar", "44100"],
    "prefer_ffmpeg": True,
    "retries": 3,
    "fragment_retries": 3,
    "sleep_interval": 1,
    "max_sleep_interval": 5,
}
if JS_RUNTIMES:
    ydl_opts_base["js_runtimes"] = JS_RUNTIMES
    ydl_opts_base["remote_components"] = {"ejs:github"}
if os.path.exists(COOKIES_FILE):
    ydl_opts_base["cookiefile"] = COOKIES_FILE


def _build_ydl_opts(base_opts, client, logger):
    opts = {**base_opts, "logger": logger}
    if client is not None:
        opts["extractor_args"] = {"youtube": {"player_client": client}}
    return opts


def _is_retryable_error(err):
    err_lower = err.lower()
    return any(r.lower() in err_lower for r in ERRORI_RETRY)


def _prova_download(url, ydl_opts_canzone, logs, preferred_client=None):
    """
    Prova il download con diversi client YouTube in sequenza.
    Ritorna True se il download riesce, False altrimenti.
    """
    clients = list(CLIENT_FALLBACK_LIST)
    if preferred_client in clients:
        clients.remove(preferred_client)
        clients.insert(0, preferred_client)

    ultimo_errore = ""
    ultimi_warning = []
    richiede_auth = False

    for client in clients:
        logger = _YdlLogger()
        opts = _build_ydl_opts(ydl_opts_canzone, client, logger)
        client_nome = client[0] if client else "default"
        try:
            with yt_dlp.YoutubeDL(opts) as ydl_dl:
                ydl_dl.download([url])
            return True
        except Exception as e:
            err = str(e)
            if _is_retryable_error(err):
                ultimo_errore = err
                ultimi_warning = logger.warnings
                if any(k in err.lower() for k in ("sign in", "not a bot", "cookies")):
                    richiede_auth = True
                logs.append(f"  ⚠️  Client {client_nome} fallito ({err[:70].strip()}), provo il prossimo...")
                time.sleep(2)  # piccola pausa prima del prossimo tentativo
                continue
            else:
                raise  # errore diverso: lo rilancia

    logs.append(f"  ❌ Tutti i client YouTube hanno fallito. Ultimo errore: {ultimo_errore}")
    for w in ultimi_warning:
        if any(k in w.lower() for k in ("ejs", "javascript", "runtime", "n challenge", "po token")):
            logs.append(f"  ⚠️  Avviso yt-dlp: {w}")
    if richiede_auth and not os.path.exists(COOKIES_FILE):
        logs.append(
            "  💡 YouTube richiede autenticazione (cookies.txt non trovato). "
            "Esporta i cookies di YouTube in 'cookies.txt' nella cartella dello script "
            "e aggiorna yt-dlp con: pip install -U \"yt-dlp[default]\""
        )
    else:
        logs.append("  💡 Prova ad aggiornare yt-dlp con: pip install -U \"yt-dlp[default]\"")
    return False


def scarica_canzone(info_canzone):
    i, canzone = info_canzone
    totale = len(canzoni)
    logs = [f"[{i}/{totale}] Elaborazione: {canzone}"]

    try:
        # Prova ogni client in ordine per la ricerca
        entry = None
        client_trovato = None
        for client in CLIENT_FALLBACK_LIST:
            logger = _YdlLogger()
            opts_search = _build_ydl_opts(ydl_opts_base, client, logger)
            try:
                with yt_dlp.YoutubeDL(opts_search) as ydl:
                    info = ydl.extract_info(f"ytsearch1:{canzone}", download=False)
                    entries = info.get("entries") or []
                    if entries:
                        entry = entries[0]
                        client_trovato = client
                        break
            except Exception as e:
                if _is_retryable_error(str(e)):
                    continue
                raise

        if entry is None:
            logs.append(f"  ❌ Nessun risultato trovato su YouTube per: {canzone}")
            safe_print("\n".join(logs) + "\n")
            return

        nome_file, artista, titolo = formatta_titolo(entry, canzone)
        nome_file_safe = re.sub(r'[<>:"/\\|?*]', '', nome_file).strip()
        mp3_path = os.path.join(OUTPUT_DIR, f"{nome_file_safe}.mp3")

        if os.path.exists(mp3_path):
            logs.append(f"  ⏭️  Già scaricata: {nome_file_safe}.mp3")
            safe_print("\n".join(logs) + "\n")
            return

        # Copertina
        logs.append("  🔍 Ricerca copertina su Deezer...")
        cover_url, info_deezer = cerca_copertina_deezer(canzone)
        if cover_url:
            logs.append(f"  📀 Deezer ha trovato: {info_deezer}")
        else:
            logs.append("  ⚠️  Copertina non trovata su Deezer.")

        # Download con fallback automatico tra i client
        logs.append("  📥 Download e conversione in corso...")
        ydl_opts_canzone = {**ydl_opts_base, "outtmpl": f"{OUTPUT_DIR}/{nome_file_safe}.%(ext)s"}
        ok = _prova_download(entry["webpage_url"], ydl_opts_canzone, logs, preferred_client=client_trovato)
        if not ok:
            safe_print("\n".join(logs) + "\n")
            return

        # Normalizzazione volume (prima di incorporare copertina e testo)
        normalizza_volume(mp3_path, logs)

        # Copertina
        if cover_url:
            incorpora_copertina(mp3_path, cover_url, logs)

        # Testo sincronizzato
        logs.append("  🔍 Ricerca testo sincronizzato (LRC)...")
        synced_lyrics, plain_lyrics = cerca_testo_lrclib(artista, titolo)
        if synced_lyrics:
            lrc_path = mp3_path.replace(".mp3", ".lrc")
            try:
                with open(lrc_path, "w", encoding="utf-8") as lrc_file:
                    lrc_file.write(synced_lyrics)
                logs.append(f"  📄 Testo LRC salvato in: {os.path.basename(lrc_path)}")
            except Exception as e:
                logs.append(f"  ⚠️  Errore salvataggio file LRC: {e}")
            incorpora_testo(mp3_path, synced_lyrics, plain_lyrics, logs)
        elif plain_lyrics:
            lrc_path = mp3_path.replace(".mp3", ".lrc")
            try:
                with open(lrc_path, "w", encoding="utf-8") as lrc_file:
                    lrc_file.write(plain_lyrics)
                logs.append(f"  📄 Testo (non sincronizzato) salvato in: {os.path.basename(lrc_path)}")
            except Exception as e:
                logs.append(f"  ⚠️  Errore salvataggio file testo: {e}")
            incorpora_testo(mp3_path, None, plain_lyrics, logs)
        else:
            logs.append("  ⚠️  Testo non trovato.")

        logs.append(f"  ✅ Salvata come: {nome_file_safe}.mp3")

    except Exception as e:
        logs.append(f"  ❌ Errore durante l'elaborazione: {e}")

    safe_print("\n".join(logs) + "\n")


def main():
    totale = len(canzoni)
    print(f"🎵 Trovate {totale} canzoni da scaricare.")
    print("⚡ Avvio download...\n")

    # Ridotto a 1 thread per evitare il rate limiting di YouTube (causa 403)
    with ThreadPoolExecutor(max_workers=1) as executor:
        tasks = [(i, canzone) for i, canzone in enumerate(canzoni, 1)]
        executor.map(scarica_canzone, tasks)

    print("✅ Tutto completato! Trovi i file mp3 nella cartella 'canzoni/'")


if __name__ == "__main__":
    main()