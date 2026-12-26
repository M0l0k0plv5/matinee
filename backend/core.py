"""Where Matinee keeps its files, config.json and state.json, the version, the language and its texts, and writing files
safely."""
import base64
import errno
import gzip
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import zlib
from contextlib import contextmanager
from pathlib import Path

from . import release  # standalone: nothing of Matinee's in it


ROOT = Path(__file__).resolve().parent.parent  # the checkout

# Answers asked for packed: a list of some MB (a library, a programme guide) is a tenth of it on the way, which a slow
# line (a server reached from elsewhere through the tailnet) shows as seconds
GZIP = {"Accept-Encoding": "gzip"}


def unzipped(headers, data):
    """An answer's body as it was before the server packed it (headers: the answer's). An OSError if it cannot be
    unpacked."""
    if (headers.get("Content-Encoding") or "").strip().lower() != "gzip":
        return data
    try:
        return gzip.decompress(data)
    except (OSError, EOFError, zlib.error) as e:
        raise OSError(f"a packed answer could not be unpacked: {e}") from e
WEB = ROOT / "web"
CONF_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kino"
CONF_FILE = CONF_DIR / "config.json"
STATE_FILE = CONF_DIR / "state.json"
PENDING_FILE = CONF_DIR / "pending.json"
SYNC_FILE = CONF_DIR / "sync.json"
TRACKS_FILE = CONF_DIR / "tracks.json"
TV_FILE = CONF_DIR / "tv.json"
HIDDEN_FILE = CONF_DIR / "hidden.json"
EARLY_FILE = CONF_DIR / "early.json"
BT_AUDIO_FILE = CONF_DIR / "bt-audio"  # this device's own (not synced): the speaker or headphones chosen last
def _runtime_dir():
    """Where mpv IPC sockets live: XDG_RUNTIME_DIR, else a private 0700 per-user directory."""
    if os.environ.get("XDG_RUNTIME_DIR"):
        return Path(os.environ["XDG_RUNTIME_DIR"])
    d = Path(tempfile.gettempdir()) / f"kino-runtime-{os.getuid()}"
    try:
        d.mkdir(mode=0o700, exist_ok=True)
        st = d.lstat()
        if not os.path.isdir(d) or os.path.islink(d) or st.st_uid != os.getuid():
            return Path(tempfile.mkdtemp(prefix="kino-runtime-"))
        os.chmod(d, 0o700)
        return d
    except OSError:
        return Path(tempfile.mkdtemp(prefix="kino-runtime-"))


RUNTIME = _runtime_dir()
# seconds since boot; macOS has no CLOCK_BOOTTIME, its monotonic clock also starts at boot
BOOT_CLOCK = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
PORT = int(os.environ.get("KINO_PORT", "8765"))
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
# Matinee's page gets this secret as a cookie with the page itself; every other request needs it. Other programs on the
# computer (and other websites) do not have it, so they cannot use the backend and the accounts it holds.
UI_SECRET = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
# what the media servers send on through the backend (covers, pictures, their answers) is shown, never run:
# not taken for another type than it says, and if it were opened as a page, without scripts
PROXIED = [("X-Content-Type-Options", "nosniff"), ("Content-Security-Policy", "sandbox; default-src 'none'")]
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}
TICKS = 10_000_000
# Retry intervals, shortened in the tests
RETRY_MAX = float(os.environ.get("KINO_RETRY_MAX", "30"))
FLUSH_SECONDS = float(os.environ.get("KINO_FLUSH_SECONDS", "20"))
# Stored reports the server keeps rejecting (not just unreachable) are given up after this long
PENDING_GIVE_UP = 24 * 3600
# "Still watching?" is asked after "ask" episodes in a row without a key press (see DEFAULTS); without an
# answer playback stops after ASK_TIMEOUT seconds. A movie paused for PAUSE_LIMIT seconds stops too, so its
# picture does not stand still on the TV for hours, unless the screensaver is off. Both shortened in the tests.
ASK_TIMEOUT = float(os.environ.get("KINO_ASK_TIMEOUT", "60"))
PAUSE_LIMIT = float(os.environ.get("KINO_PAUSE_LIMIT", str(15 * 60)))
# A stream that breaks off (network or server gone) looks to mpv like the end of the file once its own few seconds
# of trying again are over. More than CUT_OFF_MARGIN seconds before the end Matinee waits for the server instead, up to
# RECONNECT_FOR seconds, and goes on where the picture stopped.
CUT_OFF_MARGIN = 5
END_FILE_WAIT = 3  # seconds the music waits at most, at a new playlist position, for mpv to say why the last one ended
# (it says so at once mostly; on a busy computer it came after more than a second, and an episode heard to its end
# stayed unheard)
RECONNECT_EVERY = 3
# A stream can also fall silent without breaking off (the line gone quiet, the server holding it open): the picture
# stands, nothing more arrives, and mpv waits a minute or for ever. After STALL_AFTER seconds of that (twice as long
# where Jellyfin converts, which takes a moment after a jump) it is loaded again from there. Never while paused.
STALL_AFTER = float(os.environ.get("KINO_STALL_AFTER", "12"))
# One may also never begin. A line that is only slow is left to it; where nothing says whether anything comes (Jellyfin
# converting), it is loaded again after START_LIMIT seconds without a picture, a channel live after LIVE_START_LIMIT.
START_LIMIT = float(os.environ.get("KINO_START_LIMIT", "120"))
LIVE_START_LIMIT = float(os.environ.get("KINO_LIVE_START_LIMIT", "30"))
RECONNECT_FOR = float(os.environ.get("KINO_RECONNECT_FOR", str(10 * 60)))


def read_kept(path):
    """config.json or state.json as a dict ({} if there is none). One a power cut left empty or half written is put
    aside as <name>.broken and the copy from before its last change (<name>.bak, see write_private) comes back in its
    place: a file that cannot be read must not stop Matinee from starting, again and again, with a black TV."""
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except OSError as e:
        if e.errno in (errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.EAGAIN, errno.EINTR):
            raise  # the file is fine, the moment is not: put aside, a change of it would be lost
        # no right to read it, a disk error: what is in it may be fine, so it stays where it is (not put aside as
        # broken, its copy from before not put in its place); that copy only read, for now
        print(f"{path.name} cannot be read ({e.strerror}): its copy from before taken for now", file=sys.stderr)
        try:
            data = json.loads(path.with_name(path.name + ".bak").read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
    except ValueError:
        pass
    print(f"{path.name} cannot be read: put aside as {path.name}.broken", file=sys.stderr)
    bak = path.with_name(path.name + ".bak")
    try:
        os.replace(path, path.with_name(path.name + ".broken"))
    except OSError:
        pass
    try:
        data = json.loads(bak.read_text())
        if isinstance(data, dict):
            # whole or not at all: display-mode reads it at the same moment as the backend (kino --session)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(bak.read_bytes())
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            print(f"{path.name}: the copy from before its last change taken instead", file=sys.stderr)
            return data
    except (OSError, ValueError):
        pass
    return {}


def read_conf():
    return read_kept(CONF_FILE)


# Without config.json (a fresh install) Matinee starts all the same and asks for the server and the sign-in on the TV
conf = read_conf()
SERVER = (conf.get("server") or "").rstrip("/")
state = read_kept(STATE_FILE)
state.setdefault("device_id", uuid.uuid4().hex)


def detect_version():
    """Shown under Dashboard → Devices in Jellyfin: the git commit Matinee runs from, if it is a checkout; a package's own
    version (release.py)."""
    if release.is_release(ROOT):
        return str(release.installed(ROOT).get("version") or "0.1")
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "describe", "--tags", "--always", "--dirty"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "0.1"
    return out.stdout.strip() or "0.1"


VERSION = detect_version()


def detect_commit():
    """The commit Matinee runs from (the devices' overview compares them), None outside a checkout or a package."""
    if release.is_release(ROOT):
        commit = str(release.installed(ROOT).get("commit", ""))
        return commit if re.fullmatch(r"[0-9a-f]{40}", commit) else None
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if re.fullmatch(r"[0-9a-f]{40}", out.stdout.strip()) else None


COMMIT = detect_commit()


# the UI's languages, the player's words among them: those the pages have (web/i18n.js)
LANGS = ("en", "de", "fr", "es", "nl")


def detect_lang():
    """UI language: "language" in config.json, else KINO_LANG, else the system locale; English if none of LANGS."""
    if conf.get("language") in LANGS:
        return conf["language"]
    for var in ("KINO_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        if os.environ.get(var):
            code = os.environ[var].lower()[:2]
            return code if code in LANGS else "en"
    return "en"


LANG = detect_lang()
STRINGS = {
    "en": {
        "Intro": "Skip Intro", "Recap": "Skip Recap", "Preview": "Skip Preview", "next": "Next Episode",
        "countdown": "Up next: {label}  ({left})",
        "reduced": "Slow connection: lower quality ({rate} Mbit/s)",
        "converted": "{what}: converted by Jellyfin for this device",
        "still": "Still watching?   OK ▸ Next Episode   Back ▸ Stop",
        "volume": "Volume: {v} %", "ends": "Ends at {time}", "playerMenu": "Tab or right click: audio & subtitles",
        "p_handoff": "Continue on", "p_handing": "Going on on {name}…", "p_quiet": "Reduce Loud Sounds",
        "p_info": "Info", "p_chapters": "Chapters", "p_audio": "Audio", "p_subtitles": "Subtitles", "p_off": "Off",
        "p_chapter": "Chapter {n}", "p_forced": "Forced", "p_speed": "Speed", "p_normal": "Normal", "p_decimal": ".",
        "p_timing": "Subtitle Timing…", "p_earlier": "{n} s earlier", "p_later": "{n} s later", "p_asfile": "As in the File",
        "p_find": "Find Subtitles…", "p_looking": "Looking for subtitles…", "p_none": "No subtitles found",
        "p_failed": "The search for subtitles did not work",
        "sub_getting": "Downloading subtitles…", "sub_added": "Subtitles added",
        "sub_failed": "These subtitles could not be downloaded",
        "lost": "Connection to the server lost, waiting for it…   Back ▸ Stop",
        "handoff_back": "{name} did not answer: going on here",
        "tv_left": "{min} min left", "tv_next": "Then at {time}: {title}", "own_decade": "Movies of the {decade}s",
        "sleep_off": "Sleep timer off", "sleep_min": "Sleep timer: {m} min", "sleep_end": "Sleep timer: at the end",
        "sleep_chapter": "Sleep timer: at the end of the chapter",
        "skipped_Intro": "Intro skipped", "skipped_Recap": "Recap skipped", "skipped_Preview": "Preview skipped",
        "autooff": "Turning off in one minute   Any button ▸ Stay On",
        "alert_hello": "Messages from this TV are on",
        "alert_signin": "{name} needs you to sign in again", "alert_signin_over": "{name} signed in again",
        "alert_gone": "{name} does not answer", "alert_gone_over": "{name} answers again",
        "alert_update": "The last update failed", "alert_update_over": "Updates work again",
        "alert_disk": "The disk is nearly full", "alert_disk_over": "The disk has room again",
    },
    "de": {
        "Intro": "Intro überspringen", "Recap": "Rückblick überspringen", "Preview": "Vorschau überspringen",
        "next": "Nächste Folge", "countdown": "Gleich geht's weiter: {label}  ({left})",
        "reduced": "Langsame Verbindung: geringere Qualität ({rate} Mbit/s)",
        "converted": "{what}: von Jellyfin für dieses Gerät umgewandelt",
        "still": "Schaust du noch?   OK ▸ Nächste Folge   Zurück ▸ Beenden",
        "volume": "Lautstärke: {v} %", "ends": "Endet um {time}", "playerMenu": "Tab oder Rechtsklick: Ton & Untertitel",
        "p_handoff": "Weiter auf", "p_handing": "Geht auf {name} weiter…", "p_quiet": "Laute Töne reduzieren",
        "p_info": "Info", "p_chapters": "Kapitel", "p_audio": "Audio", "p_subtitles": "Untertitel", "p_off": "Aus",
        "p_chapter": "Kapitel {n}", "p_forced": "Erzwungen", "p_speed": "Tempo", "p_normal": "Normal", "p_decimal": ",",
        "p_timing": "Untertitel verschieben…", "p_earlier": "{n} s früher", "p_later": "{n} s später", "p_asfile": "Wie in der Datei",
        "p_find": "Untertitel suchen…", "p_looking": "Suche Untertitel…", "p_none": "Keine Untertitel gefunden",
        "p_failed": "Die Suche nach Untertiteln hat nicht geklappt",
        "sub_getting": "Lade Untertitel herunter…", "sub_added": "Untertitel hinzugefügt",
        "sub_failed": "Diese Untertitel konnten nicht heruntergeladen werden",
        "lost": "Verbindung zum Server verloren, warte auf ihn…   Zurück ▸ Beenden",
        "handoff_back": "{name} antwortet nicht: geht hier weiter",
        "tv_left": "noch {min} Min.", "tv_next": "Danach um {time}: {title}", "own_decade": "Filme der {decade}er",
        "sleep_off": "Einschlaf-Timer aus", "sleep_min": "Einschlaf-Timer: {m} Min.", "sleep_end": "Einschlaf-Timer: am Ende",
        "sleep_chapter": "Einschlaf-Timer: am Ende des Kapitels",
        "skipped_Intro": "Intro übersprungen", "skipped_Recap": "Rückblick übersprungen",
        "skipped_Preview": "Vorschau übersprungen",
        "autooff": "Ausschalten in einer Minute   Beliebige Taste ▸ Anlassen",
        "alert_hello": "Nachrichten von diesem Fernseher sind an",
        "alert_signin": "{name}: neue Anmeldung nötig", "alert_signin_over": "{name} ist wieder angemeldet",
        "alert_gone": "{name} antwortet nicht", "alert_gone_over": "{name} antwortet wieder",
        "alert_update": "Das letzte Update ist fehlgeschlagen", "alert_update_over": "Updates klappen wieder",
        "alert_disk": "Der Speicher ist fast voll", "alert_disk_over": "Der Speicher hat wieder Platz",
    },
    "fr": {
        "Intro": "Passer le générique", "Recap": "Passer le récapitulatif", "Preview": "Passer l'aperçu",
        "next": "Épisode suivant", "countdown": "À suivre : {label}  ({left})",
        "reduced": "Connexion lente : qualité réduite ({rate} Mbit/s)",
        "converted": "{what} : converti par Jellyfin pour cet appareil",
        "still": "Vous regardez toujours ?   OK ▸ Épisode suivant   Retour ▸ Arrêter",
        "volume": "Volume : {v} %", "ends": "Se termine à {time}", "playerMenu": "Tab ou clic droit : audio et sous-titres",
        "p_handoff": "Continuer sur", "p_handing": "Suite sur {name}…", "p_quiet": "Réduire les sons forts",
        "p_info": "Infos", "p_chapters": "Chapitres", "p_audio": "Audio", "p_subtitles": "Sous-titres", "p_off": "Désactivés",
        "p_chapter": "Chapitre {n}", "p_forced": "Forcés", "p_speed": "Vitesse", "p_normal": "Normale", "p_decimal": ",",
        "p_timing": "Décaler les sous-titres…", "p_earlier": "{n} s plus tôt", "p_later": "{n} s plus tard", "p_asfile": "Comme dans le fichier",
        "p_find": "Chercher des sous-titres…", "p_looking": "Recherche de sous-titres…", "p_none": "Aucun sous-titre trouvé",
        "p_failed": "La recherche de sous-titres n'a pas abouti",
        "sub_getting": "Téléchargement des sous-titres…", "sub_added": "Sous-titres ajoutés",
        "sub_failed": "Impossible de télécharger ces sous-titres",
        "lost": "Connexion au serveur perdue, en attente…   Retour ▸ Arrêter",
        "handoff_back": "{name} n'a pas répondu : la lecture continue ici",
        "tv_left": "encore {min} min", "tv_next": "Puis à {time} : {title}", "own_decade": "Films des années {decade}",
        "sleep_off": "Minuterie désactivée", "sleep_min": "Minuterie : {m} min", "sleep_end": "Minuterie : à la fin",
        "sleep_chapter": "Minuterie : à la fin du chapitre",
        "skipped_Intro": "Générique passé", "skipped_Recap": "Récapitulatif passé", "skipped_Preview": "Aperçu passé",
        "autooff": "Extinction dans une minute   N'importe quelle touche ▸ Rester allumé",
        "alert_hello": "Les messages de cette télé sont activés",
        "alert_signin": "{name} : il faut se reconnecter", "alert_signin_over": "{name} est de nouveau connecté",
        "alert_gone": "{name} ne répond pas", "alert_gone_over": "{name} répond de nouveau",
        "alert_update": "La dernière mise à jour a échoué", "alert_update_over": "Les mises à jour fonctionnent de nouveau",
        "alert_disk": "Le disque est presque plein", "alert_disk_over": "Le disque a de nouveau de la place",
    },
    "es": {
        "Intro": "Saltar intro", "Recap": "Saltar resumen", "Preview": "Saltar avance",
        "next": "Siguiente episodio", "countdown": "A continuación: {label}  ({left})",
        "reduced": "Conexión lenta: menor calidad ({rate} Mbit/s)",
        "converted": "{what}: convertido por Jellyfin para este dispositivo",
        "still": "¿Sigues viendo?   OK ▸ Siguiente episodio   Atrás ▸ Detener",
        "volume": "Volumen: {v} %", "ends": "Termina a las {time}", "playerMenu": "Tab o clic derecho: audio y subtítulos",
        "p_handoff": "Seguir en", "p_handing": "Sigue en {name}…", "p_quiet": "Reducir sonidos fuertes",
        "p_info": "Info", "p_chapters": "Capítulos", "p_audio": "Audio", "p_subtitles": "Subtítulos", "p_off": "Desactivados",
        "p_chapter": "Capítulo {n}", "p_forced": "Forzados", "p_speed": "Velocidad", "p_normal": "Normal", "p_decimal": ",",
        "p_timing": "Ajustar los subtítulos…", "p_earlier": "{n} s antes", "p_later": "{n} s después", "p_asfile": "Como en el archivo",
        "p_find": "Buscar subtítulos…", "p_looking": "Buscando subtítulos…", "p_none": "No se encontraron subtítulos",
        "p_failed": "La búsqueda de subtítulos no ha funcionado",
        "sub_getting": "Descargando subtítulos…", "sub_added": "Subtítulos añadidos",
        "sub_failed": "No se pudieron descargar estos subtítulos",
        "lost": "Conexión con el servidor perdida, esperando…   Atrás ▸ Detener",
        "handoff_back": "{name} no respondió: sigue aquí",
        "tv_left": "quedan {min} min", "tv_next": "Después, a las {time}: {title}", "own_decade": "Películas de los {decade}",
        "sleep_off": "Temporizador desactivado", "sleep_min": "Temporizador: {m} min", "sleep_end": "Temporizador: al final",
        "sleep_chapter": "Temporizador: al final del capítulo",
        "skipped_Intro": "Intro saltada", "skipped_Recap": "Resumen saltado", "skipped_Preview": "Avance saltado",
        "autooff": "Apagando en un minuto   Cualquier botón ▸ Seguir encendido",
        "alert_hello": "Los mensajes de este televisor están activados",
        "alert_signin": "{name}: hay que volver a iniciar sesión", "alert_signin_over": "{name}: sesión iniciada de nuevo",
        "alert_gone": "{name} no responde", "alert_gone_over": "{name} vuelve a responder",
        "alert_update": "La última actualización ha fallado", "alert_update_over": "Las actualizaciones vuelven a funcionar",
        "alert_disk": "El disco está casi lleno", "alert_disk_over": "El disco vuelve a tener espacio",
    },
    "nl": {
        "Intro": "Intro overslaan", "Recap": "Terugblik overslaan", "Preview": "Vooruitblik overslaan",
        "next": "Volgende aflevering", "countdown": "Hierna: {label}  ({left})",
        "reduced": "Trage verbinding: lagere kwaliteit ({rate} Mbit/s)",
        "converted": "{what}: door Jellyfin omgezet voor dit apparaat",
        "still": "Kijk je nog?   OK ▸ Volgende aflevering   Terug ▸ Stoppen",
        "volume": "Volume: {v} %", "ends": "Eindigt om {time}", "playerMenu": "Tab of rechtsklik: audio en ondertitels",
        "p_handoff": "Verder op", "p_handing": "Gaat verder op {name}…", "p_quiet": "Harde geluiden verminderen",
        "p_info": "Info", "p_chapters": "Hoofdstukken", "p_audio": "Audio", "p_subtitles": "Ondertitels", "p_off": "Uit",
        "p_chapter": "Hoofdstuk {n}", "p_forced": "Geforceerd", "p_speed": "Snelheid", "p_normal": "Normaal", "p_decimal": ",",
        "p_timing": "Ondertitels verschuiven…", "p_earlier": "{n} s eerder", "p_later": "{n} s later", "p_asfile": "Zoals in het bestand",
        "p_find": "Ondertitels zoeken…", "p_looking": "Ondertitels zoeken…", "p_none": "Geen ondertitels gevonden",
        "p_failed": "Het zoeken naar ondertitels is mislukt",
        "sub_getting": "Ondertitels downloaden…", "sub_added": "Ondertitels toegevoegd",
        "sub_failed": "Deze ondertitels konden niet worden gedownload",
        "lost": "Verbinding met de server verbroken, even wachten…   Terug ▸ Stoppen",
        "handoff_back": "{name} reageerde niet: gaat hier verder",
        "tv_left": "nog {min} min", "tv_next": "Daarna om {time}: {title}", "own_decade": "Films uit de jaren {decade}",
        "sleep_off": "Slaaptimer uit", "sleep_min": "Slaaptimer: {m} min", "sleep_end": "Slaaptimer: aan het einde",
        "sleep_chapter": "Slaaptimer: aan het einde van het hoofdstuk",
        "skipped_Intro": "Intro overgeslagen", "skipped_Recap": "Terugblik overgeslagen", "skipped_Preview": "Vooruitblik overgeslagen",
        "autooff": "Uitschakelen over een minuut   Willekeurige knop ▸ Aan laten",
        "alert_hello": "Berichten van deze tv staan aan",
        "alert_signin": "{name}: opnieuw inloggen nodig", "alert_signin_over": "{name} is weer ingelogd",
        "alert_gone": "{name} antwoordt niet", "alert_gone_over": "{name} antwoordt weer",
        "alert_update": "De laatste update is mislukt", "alert_update_over": "Updates werken weer",
        "alert_disk": "De schijf is bijna vol", "alert_disk_over": "De schijf heeft weer ruimte",
    },
}
# Preferred audio and subtitle languages for mpv: also those to choose for them, whatever the UI's
TRACK_LANGS = {"de": ("de,deu,ger,en,eng", "de,deu,ger"), "en": ("en,eng", "en,eng"),
               "fr": ("fr,fra,fre,en,eng", "fr,fra,fre"), "es": ("es,spa,en,eng", "es,spa"), "nl": ("nl,nld,dut,en,eng", "nl,nld,dut")}


def t(key, **kw):
    return STRINGS[LANG][key].format(**kw)


_device_name = {}  # per language: the TV computer's name is in it


def device_name():
    """What this Matinee is called where another one offers to go on on it ("Continue on"), in Jellyfin's dashboard and
    when an account is handed over: "device_name" in config.json, else the TV computer's "TV" (in its language), a
    Mac's own name (System Settings → General → About), the host's elsewhere. In ASCII without quotes: it goes into
    the Authorization header, which Jellyfin's web server takes in ASCII only ("Anna’s" as "Anna's", "Küche" as
    "Kueche")."""
    if LANG not in _device_name:
        name = conf.get("device_name") if isinstance(conf.get("device_name"), str) else ""
        if not name.strip() and display.IN_CAGE:
            name = {"de": "Fernseher", "en": "TV", "fr": "Téléviseur", "es": "Televisor", "nl": "Tv"}.get(LANG, "TV")
        if not name.strip() and sys.platform == "darwin":
            try:
                name = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True,
                                      timeout=5).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                name = ""
        _device_name[LANG] = ascii_name(name) or socket.gethostname()
    return _device_name[LANG]


def ascii_name(name):
    """A device's name as Jellyfin's Authorization header takes it: ASCII, no quotes, 64 characters at most."""
    for a, b in (("’", "'"), ("‘", "'"), ("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("Ä", "Ae"), ("Ö", "Oe"),
                 ("Ü", "Ue"), ("ß", "ss")):
        name = name.replace(a, b)
    return unicodedata.normalize("NFKD", name.strip()).encode("ascii", "ignore").decode().replace('"', "").strip()[:64]


# what read_kept falls back on: the configuration, and what was taken off rows
KEEP_BAK = (CONF_FILE, STATE_FILE, TV_FILE, HIDDEN_FILE)
# An answer that breaks off halfway, or is no HTTP at all (http.client's IncompleteRead, BadStatusLine): no OSError,
# so it is named beside it wherever something is fetched
CUT_SHORT = http.client.HTTPException
DISK_ERRORS = {errno.ENOSPC, errno.EDQUOT, errno.EROFS}  # nothing can be written


def write_private(path, text):
    """Write a file only the user can read, without ever leaving it half written: on the disk before it takes the
    old one's place (a power cut right after renaming could otherwise leave it empty). The files of KEEP_BAK keep the
    version before as <name>.bak."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent == CONF_DIR:
        try:
            os.chmod(CONF_DIR, 0o700)
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")  # each write its own
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    keep_bak(path)
    os.replace(tmp, path)
    sync_dir(path.parent)


def keep_bak(path):
    """The version there is of a file of KEEP_BAK, as <name>.bak, before another takes its place."""
    if path in KEEP_BAK and path.exists():
        try:
            # only one that can be read is worth keeping, and never one with a password (older setups)
            if "password" in json.loads(path.read_text()):
                raise ValueError("not kept")
            bak_tmp = path.with_name(f"{path.name}.bak.{os.getpid()}.{threading.get_ident()}.tmp")
            bak_tmp.unlink(missing_ok=True)
            os.link(path, bak_tmp)
            os.replace(bak_tmp, path.with_name(path.name + ".bak"))
        except (OSError, ValueError):
            pass


def sync_dir(folder):
    try:  # the rename itself on the disk too
        dfd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def write_together(texts):
    """Files that belong together ({path: its text, or None for no file}), such as a server and the sign-in for it:
    all written aside first, so a disk full on the way (an OSError) leaves every one as it was."""
    staged = {}
    try:
        for path, text in texts.items():
            if text is not None:
                staged[path] = path.with_name(path.name + ".taking")
                write_private(staged[path], text)
    except OSError:
        for aside in staged.values():
            aside.unlink(missing_ok=True)
        raise
    for path in texts:
        if path in staged:
            keep_bak(path)
            os.replace(staged[path], path)
        else:
            path.unlink(missing_ok=True)
    for folder in {path.parent for path in texts}:
        sync_dir(folder)


def forget_kept():
    """The copies from before (write_private) gone too: after signing out or taking over another account, nothing of
    the account before may come back from them."""
    for path in KEEP_BAK:
        path.with_name(path.name + ".bak").unlink(missing_ok=True)


def save_state():
    write_private(STATE_FILE, json.dumps(state))


# Matinee's own JSON files (tv.json, hidden.json): changed only through changing(), by one at a time
# per file, so that two changes at once (a key, the sync from another thread) do not lose either
_file_locks, _file_locks_lock = {}, threading.Lock()


def file_lock(path):
    with _file_locks_lock:
        return _file_locks.setdefault(path, threading.RLock())


def read_json(path):
    """One of Matinee's JSON files as a dict ({} if there is none, or it cannot be read now); one of KEEP_BAK that a power
    cut left broken comes back from its copy from before (read_kept)."""
    try:
        if path in KEEP_BAK:
            return read_kept(path)
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


@contextmanager
def changing(path, load=None):
    """with changing(HIDDEN_FILE) as data: ... — the file read (with load, if given), changed in place by the
    block and written back whole if it changed; an exception in the block leaves it as it was."""
    with file_lock(path):
        # read_kept: a file that cannot be read at the moment (too many open) stops the change, rather than it being
        # written back empty
        data = load() if load else read_kept(path) if path in KEEP_BAK else read_json(path)
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            syncing.save_synced(path, json.dumps(data))


# The parts after this one, loaded now that all of it is there: the next first, which loads the one after
# it the same way, so each finds the ones before it complete as it loads
from . import jellyfin_api, display, syncing  # noqa: E402,F401
