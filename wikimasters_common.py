"""
Code partagé par les scripts WikiMasters : configuration, session Supabase
(avec renouvellement du token), cache des prix et client HTTP du site.
"""
import base64
import contextlib
import csv
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

if os.name == "nt":
    import msvcrt
else:
    import fcntl

BASE_DIR = Path(__file__).resolve().parent
# fichiers créés par les scripts (session, cache, rapports) : à côté du code, ou ailleurs (ex. service systemd)
DATA_DIR = Path(os.environ.get("WM_DATA_DIR") or BASE_DIR)
EXPORT_DIR = DATA_DIR / "exports"
SITE = "https://www.wiki-masters.com"
PAGE_SIZE = 50
USER_AGENT = "wikimasters-tools/1.0"
CACHE_TTL = 24 * 3600  # secondes
# plafond d'appels au site et à Supabase, tous scripts confondus (partagé via DATA_DIR).
# 10 depuis le 2026-11-30 (5 avant) ; le site avait bloqué à 30 par minute (403 automation_limit).
# Réglable par WM_MAX_CALLS_PER_MIN (.env ou environnement), lu à chaque appel.
MAX_CALLS_PER_MIN = 10


def max_calls_per_min():
    try:
        value = float(os.environ.get("WM_MAX_CALLS_PER_MIN") or MAX_CALLS_PER_MIN)
    except ValueError:
        value = MAX_CALLS_PER_MIN
    return min(max(value, 1), 20)  # garde-fou : jamais plus de 20 par minute
RATE_FILE = ".wm_rate"  # date du dernier créneau réservé
# arrêt propre avant expiration du token : couvre les ~3 requêtes possibles entre deux vérifications,
# chacune avec attente de son créneau (jusqu'à 24 s si deux scripts tournent) et 20 s de timeout
TOKEN_MARGIN = 180  # secondes
# avec --auto-refresh : renouvellement du token quand il reste moins de 5 min
REFRESH_MARGIN = 300  # secondes
SESSION_FILE = ".wm_session.json"  # session renouvelée, prioritaire sur le cookie de .env si plus récente
COOKIE_CHUNK = 3180  # taille max d'un morceau de cookie sb-...-auth-token, comme @supabase/ssr
RETRY_WAITS = (30, 120, 300)  # attentes (s) avant de relire une page après une erreur serveur passagère
SALES_LIMIT = 5  # nombre de ventes récentes renvoyées par le site pour une carte

# Tags posés par les scripts : noms et couleurs à un seul endroit.
# Le préfixe regroupe les tags dans le menu du jeu (tri alphabétique) et les zéros de tête
# gardent les paliers dans l'ordre croissant. Renommer ici ET dans le jeu (« Gérer les étiquettes »).
TAG_DISCARD = "Tri · discard"
TAG_NO_SALES = "Tri · jamais vendu"
TIER_TAG_FORMAT = "Prix {seuil:0>4}+"  # {seuil} = valeur du palier : 75 -> "Prix 0075+"
DEFAULT_TIERS = "75,150,300,600,2400,4800"
ALL_RARITIES = "C,PC,R,SR,UR,L"  # raretés traitées par défaut (prix, Tri, surveillance, nettoyage)
# thèmes automatiques : SR, UR et L seulement (décision du 2026-11-29). Les C, PC et R ne reçoivent un thème
# que de ta main ; les scripts leur posent Tri ou Prix.
THEME_RARITIES = "SR,UR,L"
# "Tri · jamais vendu" : SR, UR et L seulement (décision du 2026-11-29). Une C, PC ou R sans vente part en discard :
# elle se vend rarement, et presque toujours sous 75 (étude du 29/11 sur environ 7400 cartes).
NO_SALES_RARITIES = "SR,UR,L"
DISCARD_THRESHOLD = 74  # discard : prix moyen <= 74, juste sous le premier palier de prix (75)
TAG_GUERRE = "GUERRE"  # partie Bataille du jeu : se superpose aux autres tags, jamais touché
# carte dont l'image est un GIF animé : se superpose aux autres tags, posé et retiré par wikimasters_animated.py
TAG_ANIMATED = "Animée"
COLOR_DISCARD = "#9ca3af"
COLOR_ANIMATED = "#22d3ee"
COLOR_NO_SALES = "#f472b6"
# couleurs des paliers à la création (--create-tags), du plus bas au plus haut : jaune -> rouge sombre
TIER_COLORS = ["#facc15", "#f59e0b", "#f97316", "#ef4444", "#dc2626", "#991b1b"]


def tier_tag_name(seuil, fmt=TIER_TAG_FORMAT):
    """Nom du tag d'un palier, ex. 75 -> 'Prix 0075+'."""
    return fmt.format(seuil=f"{seuil:g}")


# ---------------------------------------------------------------- système

def setup_console():
    """Évite un plantage à l'affichage d'un nom de carte que la console ne sait pas écrire (Windows)."""
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")


@contextlib.contextmanager
def file_lock(path: Path):
    """Verrou exclusif entre processus, bloquant, sous Linux, macOS et Windows."""
    with open(path, "a+") as f:
        if os.name == "nt":
            f.seek(0)
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)  # réessaie 10 s puis lève OSError
                    break
                except OSError:
                    continue
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


def rate_limit(min_interval=0.0):
    """Attend son tour avant un appel : au plus max_calls_per_min() par minute, tous scripts confondus.

    Chaque appel réserve le créneau suivant (dernier créneau + intervalle) dans un fichier partagé,
    puis attend ce créneau : deux scripts lancés en même temps se partagent le même plafond.
    """
    interval = max(60 / max_calls_per_min() + 0.1, min_interval)  # +0,1 s : jamais un appel de trop dans 60 s pile
    with file_lock(DATA_DIR / f"{RATE_FILE}.lock"):
        path = DATA_DIR / RATE_FILE
        try:
            last = float(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = 0.0
        now = time.time()
        slot = max(now, last + interval) if last <= now + 3600 else now  # date future absurde : ignorée
        path.write_text(f"{slot:.3f}", encoding="utf-8")
    wait = slot - time.time()
    if wait > 0:
        time.sleep(wait)


def rate_pause(seconds):
    """Repousse le prochain créneau commun d'au moins `seconds` : après un 429, tous les scripts attendent."""
    with file_lock(DATA_DIR / f"{RATE_FILE}.lock"):
        path = DATA_DIR / RATE_FILE
        try:
            last = float(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = 0.0
        now = time.time()
        if last > now + 3600:  # date future absurde : ignorée
            last = 0.0
        path.write_text(f"{max(last, now + seconds):.3f}", encoding="utf-8")


RETRY_429_TRIES = 6  # essais en tout ; attentes 10, 20, 40, 80, 160 s (ou plus si le site le demande)
RETRY_429_MAX = 300  # attente maximale entre deux essais, en secondes


def retry_after(r, attempt):
    """Secondes à attendre après un 429 : le Retry-After du site s'il est plus long que notre attente."""
    ours = 10 * 2 ** attempt
    try:
        theirs = float(r.headers.get("Retry-After", 0))
    except ValueError:  # date HTTP : on garde notre attente
        theirs = 0
    return min(max(ours, theirs), RETRY_429_MAX)


class PoliteSession(requests.Session):
    """Session qui, sur un 429, attend puis renvoie la même requête au lieu d'arrêter le script.

    Un 429 veut dire que le site n'a pas traité la requête : la renvoyer est sans risque, même pour un POST.
    Le créneau commun est repoussé pour que les autres scripts ralentissent aussi. Après le dernier essai,
    le 429 est rendu à l'appelant (_check arrête alors le script)."""

    def request(self, method, url, *args, **kwargs):
        for attempt in range(RETRY_429_TRIES):
            r = super().request(method, url, *args, **kwargs)
            if r.status_code != 429 or attempt == RETRY_429_TRIES - 1:
                return r
            wait = retry_after(r, attempt)
            print(f"429 sur {method} {str(url).split('?')[0]} : nouvel essai dans {wait:.0f} s "
                  f"({attempt + 1}/{RETRY_429_TRIES - 1})", flush=True)
            rate_pause(wait)
            rate_limit()
        return r


def write_csv(rows, prefix):
    """Écrit le rapport d'un passage dans exports/ et renvoie son chemin."""
    EXPORT_DIR.mkdir(exist_ok=True)
    out = EXPORT_DIR / f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with out.open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig : accents corrects dans Excel
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["vide"], delimiter=";")
        w.writeheader()
        w.writerows(rows)
    return out


# ---------------------------------------------------------------- config

def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def parse_supabase_cookie(cookie_str: str):
    """Reconstitue la session Supabase depuis le cookie sb-<ref>-auth-token(.0, .1...)."""
    cookies = {}
    for part in cookie_str.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            cookies[k] = v

    ref, chunks = None, {}
    for name, value in cookies.items():
        m = re.fullmatch(r"sb-([a-z0-9]+)-auth-token(?:\.(\d+))?", name)
        if m:
            ref = m.group(1)
            chunks[int(m.group(2) or 0)] = value
    if not chunks:
        sys.exit("Cookie Supabase sb-...-auth-token introuvable dans WM_COOKIE.")

    raw = "".join(chunks[i] for i in sorted(chunks))
    if raw.startswith("base64-"):
        raw = raw[len("base64-"):]
        raw += "=" * (-len(raw) % 4)
        raw = base64.urlsafe_b64decode(raw).decode("utf-8")
    else:
        raw = urllib.parse.unquote(raw)

    session = json.loads(raw)
    if isinstance(session, list):  # ancien format supabase-js
        session = {"access_token": session[0]}
    return ref, session


def jwt_payload(token: str) -> dict:
    part = token.split(".")[1]
    part += "=" * (-len(part) % 4)
    return json.loads(base64.urlsafe_b64decode(part))


class Auth:
    """Session Supabase du cookie ; avec auto_refresh, renouvelle le token via le refresh_token."""

    def __init__(self, cookie_str, apikey, supabase_url, session_path: Path, auto_refresh=False):
        self.ref, self.session = parse_supabase_cookie(cookie_str)
        self.cookie = cookie_str
        # cookies hors session Supabase, renvoyés tels quels après renouvellement
        self.others = [p.strip() for p in cookie_str.split(";") if "=" in p
                       and not re.fullmatch(r"sb-[a-z0-9]+-auth-token(?:\.\d+)?", p.split("=", 1)[0].strip())]
        self.supabase_url = (supabase_url or f"https://{self.ref}.supabase.co").rstrip("/")
        self.apikey, self.path, self.auto_refresh = apikey, session_path, auto_refresh
        if auto_refresh:
            # session renouvelée par un passage précédent : gardée sauf si le cookie de .env est plus récent
            self._adopt_saved()

    def _adopt_saved(self):
        """Reprend la session du fichier si son token est plus récent que le nôtre."""
        if not self.path.exists():
            return False
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            saved_exp = jwt_payload(saved["access_token"]).get("exp", 0)
        except (OSError, ValueError, KeyError, IndexError) as e:
            print(f"Session {self.path.name} illisible ({e}), ignorée.")
            return False
        if saved_exp <= self.exp:
            return False
        self.session = saved
        self.cookie = self._build_cookie()
        return True

    @property
    def token(self):
        return self.session["access_token"]

    @property
    def exp(self):
        return jwt_payload(self.token).get("exp", 0)

    @property
    def remaining(self):
        return int(self.exp - time.time())

    @property
    def user_id(self):
        return jwt_payload(self.token)["sub"]

    def _build_cookie(self):
        raw = json.dumps(self.session, separators=(",", ":")).encode("utf-8")
        value = "base64-" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        name = f"sb-{self.ref}-auth-token"
        chunks = [value[i:i + COOKIE_CHUNK] for i in range(0, len(value), COOKIE_CHUNK)]
        parts = ([f"{name}={chunks[0]}"] if len(chunks) == 1
                 else [f"{name}.{i}={c}" for i, c in enumerate(chunks)])
        return "; ".join(self.others + parts)

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.touch(mode=0o600)  # contient le refresh_token : lisible par le seul propriétaire (sauf Windows)
        tmp.write_text(json.dumps(self.session), encoding="utf-8")
        tmp.replace(self.path)

    def refresh(self):
        # verrou entre scripts lancés en parallèle : un seul renouvelle, les autres reprennent sa session,
        # sinon le second réutiliserait un refresh_token déjà consommé et Supabase couperait la session
        with file_lock(self.path.with_suffix(".lock")):
            if self._adopt_saved() and self.remaining >= REFRESH_MARGIN:
                return True
            return self._refresh_locked()

    def _refresh_locked(self):
        rate_limit()
        try:
            r = requests.post(
                f"{self.supabase_url}/auth/v1/token", params={"grant_type": "refresh_token"},
                json={"refresh_token": self.session["refresh_token"]},
                headers={"apikey": self.apikey, "User-Agent": USER_AGENT}, timeout=20,
            )
        except requests.RequestException as e:
            print(f"Renouvellement du token impossible : {type(e).__name__}")
            return False
        if r.status_code != 200:
            # corps de réponse seulement : aucun jeton n'est affiché
            print(f"Renouvellement du token refusé : {r.status_code} {r.text[:200]!r}")
            return False
        session = r.json()
        session.setdefault("expires_at", int(time.time()) + int(session.get("expires_in", 3600)))
        self.session = session
        # sauvegarde immédiate : l'ancien refresh_token est désormais invalide
        self._save()
        self.cookie = self._build_cookie()
        return True

    def ensure_fresh(self):
        """True si le token reste utilisable, en le renouvelant avant expiration si auto_refresh."""
        if not self.auto_refresh:
            return self.remaining >= TOKEN_MARGIN
        return self.remaining >= REFRESH_MARGIN or self.refresh()


# ---------------------------------------------------------------- cache prix

class PriceCache:
    """Cache persistant {card_id: {"fetched_at": epoch, "summary": {...}}}, entrées valides ttl secondes."""

    def __init__(self, path: Path, ttl: float = CACHE_TTL):
        self.path, self.ttl = path, ttl
        self.data = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                print(f"Cache {path.name} illisible ({e}), ignoré.")
        now = time.time()
        self.data = {k: v for k, v in self.data.items()
                     if isinstance(v, dict) and now - v.get("fetched_at", 0) < ttl}

    def get(self, card_id):
        entry = self.data.get(str(card_id))
        return entry["summary"] if entry else None

    def put(self, card_id, summary):
        self.data[str(card_id)] = {"fetched_at": time.time(), "summary": summary}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)  # écriture atomique : le cache survit à un arrêt en cours de route


def open_price_cache(ttl_hours):
    cache = PriceCache(DATA_DIR / "price_cache.json", ttl=ttl_hours * 3600)
    print(f"Cache prix : {len(cache.data)} articles encore valides (< {ttl_hours:g} h)")
    return cache


# ---------------------------------------------------------------- images animées

ANIM_CACHE_FILE = "anim_cache.json"
ANIM_MAX_BYTES = 20 * 1024 * 1024  # au-delà, le GIF n'est pas lu (jugé indéterminé)
# une animation change d'image au moins une fois en moins d'une seconde : sinon c'est un diaporama lent
# (ex. Cancer de la thyroïde, 2 s par image), qui paraît fixe sur la carte. Durées en centièmes de seconde ;
# les vraies animations vues vont de 0 à 45.
ANIM_MAX_DELAY = 100
ANIM_RULE = 2  # à changer avec la règle : le cache des anciennes réponses est alors ignoré
# Wikimedia demande un User-Agent qui dise qui appelle : https://meta.wikimedia.org/wiki/User-Agent_policy
WIKIMEDIA_UA = f"{USER_AGENT} (+https://github.com/Arnaudmyges/wm)"


def is_gif_url(url):
    """L'URL désigne-t-elle un fichier .gif (paramètres ?... ignorés) ?"""
    return bool(url) and urllib.parse.urlsplit(url).path.lower().endswith(".gif")


def _skip_sub_blocks(data, pos):
    """Position après une suite de sous-blocs GIF (terminée par un octet nul), ou None si tronquée."""
    while pos < len(data):
        size = data[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size
    return None


def gif_animation(data):
    """(images, rapide, lecture finie) pour un GIF : nombre d'images trouvées, et si l'une d'elles reste
    affichée moins de ANIM_MAX_DELAY centièmes de seconde. La lecture s'arrête dès que les deux sont
    acquis (2 images et une rapide). Lecture finie vaut False si les données s'arrêtent avant ;
    (None, False, True) si ce n'est pas un GIF."""
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        return (None, False, True) if len(data) >= 6 else (0, False, False)
    if len(data) < 13:
        return 0, False, False
    pos = 13
    if data[10] & 0x80:  # palette globale
        pos += 3 * (2 << (data[10] & 7))
    frames, fast, timed = 0, False, False  # timed : l'image à venir a reçu sa durée
    while pos < len(data):
        block = data[pos]
        if block == 0x2C:  # image
            if pos + 10 > len(data):
                return frames, fast, False
            frames += 1
            # sans bloc de durée, les navigateurs enchaînent les images au plus vite (ex. Brachiosaure)
            fast, timed = fast or not timed, False
            if frames >= 2 and fast:
                return frames, fast, True
            flags = data[pos + 9]
            pos += 10 + (3 * (2 << (flags & 7)) if flags & 0x80 else 0) + 1  # + palette locale + taille LZW
            pos = _skip_sub_blocks(data, pos)
        elif block == 0x21:  # extension
            if pos + 6 > len(data):
                return frames, fast, False
            if data[pos + 1] == 0xF9:  # contrôle graphique : durée d'affichage de l'image qui suit
                fast = fast or (data[pos + 4] | data[pos + 5] << 8) < ANIM_MAX_DELAY
                timed = True
            pos = _skip_sub_blocks(data, pos + 2)
        else:  # 0x3B fin du fichier, ou octet inattendu
            return frames, fast, True
        if pos is None:
            return frames, fast, False
    return frames, fast, False


def fetch_gif_animated(url, session=None):
    """True si le GIF est une vraie animation (plusieurs images, dont une affichée moins de
    ANIM_MAX_DELAY), False sinon (image fixe ou diaporama lent), None si on ne peut pas savoir
    (erreur réseau, refus de Wikimedia, fichier trop gros ou qui n'est pas un GIF).
    Le téléchargement s'arrête dès que la réponse est sûre."""
    http = session or requests
    try:
        with http.get(url, headers={"User-Agent": WIKIMEDIA_UA}, timeout=30, stream=True) as r:
            if r.status_code != 200:
                print(f"  image refusée ({r.status_code}) : {url}")
                return None
            data = bytearray()
            for chunk in r.iter_content(64 * 1024):
                data += chunk
                frames, fast, done = gif_animation(data)
                if frames is None:
                    return None
                if done:
                    return frames >= 2 and fast
                if len(data) > ANIM_MAX_BYTES:
                    print(f"  image trop lourde, ignorée : {url}")
                    return None
            frames, fast, _done = gif_animation(data)
            return None if not frames else frames >= 2 and fast
    except requests.RequestException as e:
        print(f"  image injoignable ({type(e).__name__}) : {url}")
        return None


class AnimCache:
    """Cache persistant {"rule": ANIM_RULE, "images": {image_url: animé (bool)}} : une image Wikimedia ne change
    pas d'URL sans changer de fichier, donc une réponse sûre est gardée sans limite de durée, tant que la règle
    ne change pas. Les cas indéterminés ne sont pas gardés."""

    def __init__(self, path: Path = None):
        self.path = path or DATA_DIR / ANIM_CACHE_FILE
        self.data, self.fetched = {}, 0
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("rule") == ANIM_RULE:
                    self.data = raw.get("images") or {}
                else:
                    print(f"Cache {self.path.name} d'une ancienne règle : les GIF sont relus.")
            except (OSError, ValueError) as e:
                print(f"Cache {self.path.name} illisible ({e}), ignoré.")
        self.session = requests.Session()

    def animated(self, url):
        """True / False / None (indéterminé) pour cette image ; ne télécharge que les .gif pas encore vus."""
        if not is_gif_url(url):
            return False
        if url in self.data:
            return self.data[url]
        if self.fetched:
            time.sleep(1)  # politesse envers Wikimedia (hors du plafond de requêtes par minute du site)
        self.fetched += 1
        result = fetch_gif_animated(url, self.session)
        if result is not None:
            self.data[url] = result
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"rule": ANIM_RULE, "images": self.data}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        return result


# ---------------------------------------------------------------- client

class ServerError(Exception):
    """Erreur 5xx, 404 ou réseau : la carte est notée en erreur, sans nouvel essai."""


EXIT_HUMAN = 4  # code de sortie d'un arrêt qui attend une action humaine : un service ne le relance pas


class HumanNeeded(SystemExit):
    """Arrêt sur session refusée ou blocage du site : affiche le motif et sort avec le code 4."""

    def __init__(self, message):
        print(message, file=sys.stderr)
        super().__init__(EXIT_HUMAN)
        self.message = message


class PackRefused(Exception):
    """Le site refuse d'ouvrir un paquet (plus de paquet, vérification humaine...)."""


class NoPacksLeft(PackRefused):
    """Plus aucun paquet en stock : ouverts ailleurs entre-temps (sur le site), rien d'anormal."""


class SaleRefused(Exception):
    """Le site refuse une mise en vente (limite atteinte, carte indisponible...)."""


class NotFound(ServerError):
    """404 : la ressource n'existe pas (ex. carte absente du marché), inutile de réessayer."""


class WikiMasters:
    def __init__(self, auth: Auth, delay):
        self.auth, self.delay = auth, delay
        self.collection_error = None
        self.supabase_url = auth.supabase_url
        self._tags = None
        self.site = PoliteSession()
        self.site.headers.update({
            "Cookie": auth.cookie,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        self.supa = PoliteSession()
        self.supa.headers.update({
            "apikey": auth.apikey,
            "Authorization": f"Bearer {auth.token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })

    def ensure_token(self):
        """True si le token reste utilisable ; le renouvelle si besoin et met à jour les en-têtes."""
        before = self.auth.token
        ok = self.auth.ensure_fresh()
        if self.auth.token != before:
            self.site.headers["Cookie"] = self.auth.cookie
            self.supa.headers["Authorization"] = f"Bearer {self.auth.token}"
            print(f"Token renouvelé, valide encore {self.auth.remaining // 60} min")
        return ok

    def _check(self, r: requests.Response) -> requests.Response:
        if r.status_code == 403 and "automation_limit" in r.text:
            # blocage anti-automatisation du site, pas un problème de cookie : surtout ne pas insister
            raise HumanNeeded(f"403 automation_limit sur {r.request.method} {r.url}\n"
                              f"Le site a bloqué les requêtes automatisées : {r.text[:200]!r}\n"
                              f"Arrêt. Ne relance pas tout de suite.")
        if r.status_code == 403 and "human_verification_required" in r.text:
            # vu le 2026-12-20 sur /api/packs/open après 8 paquets : le site veut un humain, on s'arrête
            raise HumanNeeded(f"403 sur {r.request.method} {r.url} : le site demande une vérification anti-bot\n"
                              f"Réponse : {r.text[:200]!r}")
        if r.status_code == 403 and '"packs_remaining":0' in r.text.replace(" ", ""):
            return r  # plus de paquet en stock (ouverts entre-temps sur le site) : à l'appelant de juger
        if r.status_code in (401, 403):
            # URL et corps de réponse seulement : aucun en-tête (cookie, apikey, token) n'est affiché
            raise HumanNeeded(f"{r.status_code} sur {r.request.method} {r.url}\n"
                              f"Réponse : {r.text[:200]!r}\n"
                              f"Vérifie le cookie, SUPABASE_APIKEY et SUPABASE_URL dans .env.")
        if r.status_code == 429:
            retry = r.headers.get("Retry-After", "non précisé")
            sys.exit(f"429 sur {r.url} : trop de requêtes, encore après {RETRY_429_TRIES} essais "
                     f"(Retry-After : {retry}). Arrêt.")
        return r

    def _get_site(self, path, params=None):
        rate_limit(self.delay)
        try:
            resp = self.site.get(f"{SITE}{path}", params=params, timeout=20)
        except (requests.Timeout, requests.ConnectionError) as e:
            raise ServerError(f"{type(e).__name__} sur {SITE}{path}") from e
        r = self._check(resp)
        if r.status_code == 404:
            raise NotFound(f"404 sur {r.url}")
        if r.status_code >= 500:
            raise ServerError(f"{r.status_code} sur {r.url}")
        r.raise_for_status()
        return r.json()

    def collection(self, rarity):
        """Itère sur toutes les pages de my-collection pour une rareté."""
        page = 0
        while True:
            for wait in (*RETRY_WAITS, None):
                try:
                    data = self._get_site("/api/my-collection", {
                        "sort": "rarity", "rarity": rarity, "page": page, "stats": 0,
                    })
                    break
                except ServerError as e:
                    if wait is None or isinstance(e, NotFound):
                        # fin d'itération propre : main() voit collection_error et s'arrête en écrivant le CSV
                        self.collection_error = str(e)
                        return
                    print(f"Page {page} de la collection indisponible ({e}) : nouvel essai dans {wait} s")
                    time.sleep(wait)
                    if not self.ensure_token():
                        self.collection_error = "token expiré pendant l'attente"
                        return
            items = data.get("collection") or []
            pending = set(data.get("pendingTradeCardIds") or [])
            for item in items:
                yield item, pending
            if len(items) < PAGE_SIZE:
                return
            page += 1

    def new_cards(self, since, rarities):
        """Cartes obtenues après since (ISO 8601), des raretés données, de la plus ancienne à la plus récente."""
        cards, offset = [], 0
        while True:
            page = self._supa_call("GET", "user_cards", "lisant les nouvelles cartes", params={
                # description de la carte jointe : la surveillance classe par thème sans requête de plus
                "select": "id,card_id,count,starred,is_shiny,obtained_at,snapshot_rarity,snapshot_title,"
                          "cards(category,wikipedia_title)",
                "user_id": f"eq.{self.auth.user_id}", "obtained_at": f"gt.{since}",
                "snapshot_rarity": f"in.({','.join(rarities)})",
                "order": "obtained_at.asc,id.asc", "limit": 1000, "offset": offset,
            })
            cards += page
            if len(page) < 1000:
                return cards
            offset += 1000

    def owned_cards(self, rarities):
        """Toutes les cartes possédées de ces raretés, lues par id croissant : l'ordre ne bouge pas si la
        collection change pendant la lecture, donc ni doublon ni carte manquée."""
        cards, last = [], None
        while True:
            params = {
                "select": "id,card_id,count,starred,is_shiny,obtained_at,snapshot_rarity,snapshot_title",
                "user_id": f"eq.{self.auth.user_id}", "snapshot_rarity": f"in.({','.join(rarities)})",
                "count": "gt.0", "order": "id.asc", "limit": 1000,
            }
            if last:
                params["id"] = f"gt.{last}"
            page = self._supa_call("GET", "user_cards", "lisant la collection", params=params)
            cards += page
            if len(page) < 1000:
                return cards
            last = page[-1]["id"]

    def owned_gif_cards(self):
        """Cartes possédées (toutes raretés) dont l'image est un .gif, avec image_url et hide_image :
        le filtre est fait par Supabase, quelques requêtes suffisent pour toute la collection."""
        cards, last = [], None
        while True:
            params = {
                "select": "id,card_id,snapshot_rarity,snapshot_title,cards!inner(image_url,hide_image)",
                "user_id": f"eq.{self.auth.user_id}", "count": "gt.0", "cards.image_url": "ilike.*.gif*",
                "order": "id.asc", "limit": 1000,
            }
            if last:
                params["id"] = f"gt.{last}"
            page = self._supa_call("GET", "user_cards", "lisant les cartes à GIF", params=params)
            cards += page
            if len(page) < 1000:
                return cards
            last = page[-1]["id"]

    def cards_with_tag(self, tag_id):
        """Ids (user_card_id) des cartes qui portent ce tag."""
        ids, offset = set(), 0
        while True:
            page = self._supa_call("GET", "user_card_tags", "lisant les cartes d'un tag", params={
                "select": "user_card_id", "tag_id": f"eq.{tag_id}",
                "order": "user_card_id.asc", "limit": 1000, "offset": offset,
            })
            ids |= {row["user_card_id"] for row in page}
            if len(page) < 1000:
                return ids
            offset += 1000

    def card_tags(self, user_card_ids):
        """{user_card_id: [{"tag_id": ...}]} pour ces cartes."""
        tags = {}
        ids = list(user_card_ids)
        for i in range(0, len(ids), 100):  # URL de taille raisonnable
            if not self.ensure_token():
                sys.exit("Token expiré pendant la lecture des tags : arrêt, rien n'a été modifié.")
            rows = self._supa_call("GET", "user_card_tags", "lisant les tags des cartes", params={
                "select": "user_card_id,tag_id", "user_card_id": f"in.({','.join(ids[i:i + 100])})",
            })
            for row in rows:
                tags.setdefault(row["user_card_id"], []).append({"tag_id": row["tag_id"]})
        return tags

    def pending_trades(self):
        """Ids des cartes en cours d'échange (fournis par la première page de la collection)."""
        data = self._get_site("/api/my-collection", {"sort": "rarity", "page": 0, "stats": 0})
        return set(data.get("pendingTradeCardIds") or [])

    def sales_summary(self, card_id):
        return parse_sales(self._get_site(f"/api/marketplace/cards/{card_id}/sales", {"scope": "summary"}))

    def discard_card(self, user_card_id):
        """Discard d'une carte de la collection, comme le bouton du site : POST sans corps.
        Sans retour possible. Renvoie (True, réponse du site) ou (False, motif) ; lève NotFound si la carte
        n'est plus dans la collection, ServerError sur erreur serveur ou réseau (pas de nouvel essai)."""
        rate_limit(self.delay)
        url = f"{SITE}/api/user-cards/{user_card_id}/discard"
        try:
            resp = self.site.post(url, headers={"Origin": SITE, "Referer": f"{SITE}/collection"}, timeout=20)
        except (requests.Timeout, requests.ConnectionError) as e:
            raise ServerError(f"{type(e).__name__} sur POST {url}") from e
        r = self._check(resp)
        if r.status_code == 404:
            raise NotFound(f"404 sur POST {url}")
        if r.status_code >= 500:
            raise ServerError(f"{r.status_code} sur POST {url}")
        if r.status_code in (200, 201, 204):
            return True, r.text[:300]
        return False, f"{r.status_code} {r.text[:200]}"

    def _post_site(self, path, referer, **kw):
        """POST vers le site ; erreur serveur ou réseau : ServerError (pas de nouvel essai, l'action n'est
        peut-être pas idempotente). Renvoie la réponse, à juger par l'appelant."""
        rate_limit(self.delay)
        url = f"{SITE}{path}"
        try:
            resp = self.site.post(url, headers={"Origin": SITE, "Referer": f"{SITE}{referer}"}, timeout=30, **kw)
        except (requests.Timeout, requests.ConnectionError) as e:
            raise ServerError(f"{type(e).__name__} sur POST {url}") from e
        r = self._check(resp)
        if r.status_code >= 500:
            raise ServerError(f"{r.status_code} sur POST {url}")
        return r

    def profile(self):
        """Profil du compte, recalculé comme au chargement de la page Paquets (RPC sync_profile_packs) :
        packs_remaining, packs_last_regen_at, is_pro, et les champs de sanction (cheat_strikes,
        activity_blocked_until, last_sanction_type). La fonction crédite les paquets regagnés depuis le
        dernier passage, rien d'autre."""
        return self._supa_call("POST", "rpc/sync_profile_packs", "lisant le profil",
                               json={"user_id": self.auth.user_id})

    def open_pack(self):
        """Ouvre un paquet normal, comme le bouton du site : POST sans corps. Renvoie la liste des cartes
        (champs du catalogue plus user_card_id) ; un refus du site lève PackRefused avec sa réponse."""
        r = self._post_site("/api/packs/open", "/pulls")
        if r.status_code == 403 and '"packs_remaining":0' in r.text.replace(" ", ""):
            raise NoPacksLeft(r.text[:300])
        if r.status_code != 200:
            raise PackRefused(f"{r.status_code} {r.text[:300]}")
        cards = r.json().get("cards")
        if not isinstance(cards, list):
            raise ServerError(f"réponse d'ouverture au format inconnu : {r.text[:200]}")
        return cards

    def my_auctions(self):
        """Mes ventes : {"selling": en cours, "history": 50 dernières terminées, "max": ventes simultanées
        permises (10 en premium, 5 sinon)}. Statuts vus : active, settled_sold, settled_unsold, cancelled."""
        data = self._get_site("/api/marketplace", {"page": 1, "limit": 1, "mine": 1})
        if not isinstance(data.get("selling"), list) or not data.get("maxConcurrentAuctions"):
            raise ServerError(f"réponse du marché au format inconnu ({sorted(data)})")
        return {"selling": data["selling"], "history": data.get("history") or [],
                "max": int(data["maxConcurrentAuctions"])}

    def create_auction(self, user_card_id, base_amount, minutes):
        """Met un exemplaire en vente aux enchères. Renvoie l'id de l'enchère ; un refus lève SaleRefused.
        card_id est bien l'id de l'exemplaire (user_card_id), malgré son nom."""
        r = self._post_site("/api/marketplace", "/collection", json={
            "card_id": user_card_id, "base_amount": int(base_amount), "duration_minutes": int(minutes)})
        if r.status_code not in (200, 201):
            raise SaleRefused(f"{r.status_code} {r.text[:300]}")
        auction_id = r.json().get("auction_id")
        if not auction_id:
            raise ServerError(f"vente sans auction_id dans la réponse : {r.text[:200]}")
        return auction_id

    def user_cards_by_ids(self, ids):
        """Exemplaires possédés parmi ces ids (count > 0), par paquets de 100 ids."""
        ids, rows = sorted(ids), []
        for i in range(0, len(ids), 100):
            rows += self._supa_call("GET", "user_cards", "lisant des cartes", params={
                "select": "id,card_id,count,starred,is_shiny,snapshot_rarity,snapshot_title",
                "id": f"in.({','.join(ids[i:i + 100])})", "count": "gt.0",
            })
        return rows

    def tag_rows(self, tag_ids):
        """[(user_card_id, tag_id)] de toutes les cartes qui portent l'un de ces tags."""
        rows, offset = [], 0
        while tag_ids:
            page = self._supa_call("GET", "user_card_tags", "lisant les tags des cartes", params={
                "select": "user_card_id,tag_id", "tag_id": f"in.({','.join(tag_ids)})",
                "order": "user_card_id.asc,tag_id.asc", "limit": 1000, "offset": offset,
            })
            rows += [(r["user_card_id"], r["tag_id"]) for r in page]
            if len(page) < 1000:
                break
            offset += 1000
        return rows

    def _supa_call(self, method, table, what, **kw):
        """Requête REST Supabase. Une lecture est réessayée après une erreur serveur passagère ;
        si la panne dure, le script s'arrête proprement."""
        for wait in (*(RETRY_WAITS if method == "GET" else ()), None):
            rate_limit(self.delay)
            try:
                resp = self.supa.request(method, f"{self.supabase_url}/rest/v1/{table}", timeout=20, **kw)
            except (requests.Timeout, requests.ConnectionError) as e:
                problem = type(e).__name__
            else:
                r = self._check(resp)
                if r.status_code < 500:
                    r.raise_for_status()
                    return r.json()
                problem = str(r.status_code)
            if wait is None:
                # rien n'a encore été modifié : arrêt propre plutôt qu'une trace d'erreur
                sys.exit(f"{problem} en {what} sur Supabase : réseau ou serveur indisponible, réessaie plus tard.")
            print(f"{problem} en {what} : nouvel essai dans {wait} s")
            time.sleep(wait)
            if not self.ensure_token():
                sys.exit(f"Token expiré pendant l'attente en {what} : arrêt propre.")

    def tag_id(self, name, create=False, color=None):
        """Id du tag de ce nom ; le crée s'il manque et que create est vrai, sinon arrêt."""
        if self._tags is None:
            self._tags = self._supa_call("GET", "tags", "lisant les tags",
                                         params={"select": "*", "user_id": f"eq.{self.auth.user_id}"})
        for t in self._tags:
            if str(t.get("name") or "").lower() == name.lower():
                return t["id"]
        if not create:
            seen = ", ".join(sorted(str(t.get("name")) for t in self._tags)) or "aucun"
            sys.exit(f"Tag '{name}' introuvable. Crée-le dans le jeu ou relance avec --create-tags.\n"
                     f"Tags existants : {seen}")
        created = self._supa_call("POST", "tags", f"créant le tag {name}",
                                  json={"user_id": self.auth.user_id, "name": name, "color": color or "#9ca3af"},
                                  headers={"Prefer": "return=representation", "Content-Type": "application/json"})
        tag = created[0] if isinstance(created, list) else created
        self._tags.append(tag)
        print(f"Tag '{name}' créé.")
        return tag["id"]

    def find_tag_id(self, name):
        """Id du tag de ce nom, ou None s'il n'existe pas (ne crée rien, ne s'arrête pas)."""
        if self._tags is None:
            self._tags = self._supa_call("GET", "tags", "lisant les tags",
                                         params={"select": "*", "user_id": f"eq.{self.auth.user_id}"})
        return next((t["id"] for t in self._tags if str(t.get("name") or "").lower() == name.lower()), None)

    def tag_label(self, tag_id):
        """Nom d'un tag à partir de son id (l'id lui-même s'il est inconnu)."""
        return next((str(t.get("name")) for t in self._tags or [] if t.get("id") == tag_id), tag_id)

    def add_tag(self, user_card_id, tag_id):
        rate_limit(self.delay)
        try:
            resp = self.supa.post(
                f"{self.supabase_url}/rest/v1/user_card_tags",
                json={"user_card_id": user_card_id, "tag_id": tag_id},
                headers={"Prefer": "return=minimal", "Content-Type": "application/json"},
                timeout=20,
            )
        except (requests.Timeout, requests.ConnectionError) as e:
            raise ServerError(f"{type(e).__name__} sur POST user_card_tags") from e
        r = self._check(resp)
        if r.status_code >= 500:
            raise ServerError(f"{r.status_code} {r.text[:200]}")
        if r.status_code in (200, 201, 204, 409):  # 409 = déjà tagué
            return True, ""
        return False, f"{r.status_code} {r.text[:200]}"

    def add_tags_bulk(self, rows):
        """Pose plusieurs tags en une seule requête. rows : [(user_card_id, tag_id), ...].
        Un 409 (doublon) fait échouer tout le lot : l'appelant retombe alors sur add_tag, un par un."""
        rate_limit(self.delay)
        try:
            resp = self.supa.post(
                f"{self.supabase_url}/rest/v1/user_card_tags",
                json=[{"user_card_id": u, "tag_id": t} for u, t in rows],
                headers={"Prefer": "return=minimal,resolution=ignore-duplicates", "Content-Type": "application/json"},
                timeout=30,
            )
        except (requests.Timeout, requests.ConnectionError) as e:
            raise ServerError(f"{type(e).__name__} sur POST user_card_tags (lot)") from e
        r = self._check(resp)
        if r.status_code >= 500:
            raise ServerError(f"{r.status_code} {r.text[:200]}")
        if r.status_code in (200, 201, 204):
            return True, ""
        return False, f"{r.status_code} {r.text[:200]}"

    def remove_tag(self, user_card_id, tag_id):
        rate_limit(self.delay)
        try:
            resp = self.supa.delete(
                f"{self.supabase_url}/rest/v1/user_card_tags",
                params={"user_card_id": f"eq.{user_card_id}", "tag_id": f"eq.{tag_id}"},
                headers={"Prefer": "return=minimal"}, timeout=20,
            )
        except (requests.Timeout, requests.ConnectionError) as e:
            raise ServerError(f"{type(e).__name__} sur DELETE user_card_tags") from e
        r = self._check(resp)
        if r.status_code >= 500:
            raise ServerError(f"{r.status_code} {r.text[:200]}")
        if r.status_code in (200, 204):
            return True, ""
        return False, f"{r.status_code} {r.text[:200]}"

    def remove_tags_bulk(self, pairs):
        """Retire plusieurs tags en une seule requête. pairs : [(user_card_id, tag_id), ...].
        Le filtre croise cartes et tags : appeler seulement avec, pour chaque carte, TOUS les tags à retirer
        parmi ces tags (les couples qui n'existent pas ne font rien)."""
        cards, tags = sorted({u for u, _ in pairs}), sorted({t for _, t in pairs})
        rate_limit(self.delay)
        try:
            resp = self.supa.delete(
                f"{self.supabase_url}/rest/v1/user_card_tags",
                params={"user_card_id": f"in.({','.join(cards)})", "tag_id": f"in.({','.join(tags)})"},
                headers={"Prefer": "return=minimal"}, timeout=30,
            )
        except (requests.Timeout, requests.ConnectionError) as e:
            raise ServerError(f"{type(e).__name__} sur DELETE user_card_tags (lot)") from e
        r = self._check(resp)
        if r.status_code >= 500:
            raise ServerError(f"{r.status_code} {r.text[:200]}")
        if r.status_code in (200, 204):
            return True, ""
        return False, f"{r.status_code} {r.text[:200]}"


# ---------------------------------------------------------------- notifications

NTFY_MAX_BYTES = 4000  # ntfy refuse un message de plus de 4096 octets (« attachments not allowed »)
DISCORD_MAX_CHARS = 2000  # limite d'un message Discord


def fit_lines(text, limit, size=len):
    """Garde les premières lignes entières de text tant que size(résultat) <= limit, puis ajoute
    « … et N autre(s) ». size mesure en caractères (Discord) ou en octets (ntfy)."""
    if size(text) <= limit:
        return text
    lines = text.split("\n")
    for keep in range(len(lines) - 1, -1, -1):
        rest = len(lines) - keep
        cut = "\n".join(lines[:keep] + [f"… et {rest} autre{'s' if rest > 1 else ''}"])
        if size(cut) <= limit:
            return cut
    return text[:max(0, limit - 1)] + "…"  # une seule ligne trop longue (ne passe que par Discord, en caractères)


def notify(title, body, priority=3, tags=(), click=None):
    """Envoie un message à ntfy et/ou Discord selon .env ; une erreur d'envoi est affichée, jamais levée.
    Un résumé trop long est coupé au bout d'une ligne entière : mettre les lignes importantes en tête.
    click : lien ouvert en touchant la notification ntfy (ajouté en fin de message sur Discord)."""
    server, topic = os.environ.get("NTFY_SERVER"), os.environ.get("NTFY_TOPIC")
    if server and topic:
        headers = {"User-Agent": USER_AGENT}
        if os.environ.get("NTFY_TOKEN"):
            headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
        try:
            # publication JSON : titre et accents passent sans encodage d'en-tête
            r = requests.post(server.rstrip("/"), json={
                "topic": topic, "title": title,
                "message": fit_lines(body, NTFY_MAX_BYTES, lambda s: len(s.encode("utf-8"))),
                "priority": priority, "tags": list(tags), **({"click": click} if click else {}),
            }, headers=headers, timeout=20)
            if r.status_code >= 300:
                print(f"ntfy : {r.status_code} {r.text[:200]!r}")
        except requests.RequestException as e:
            print(f"ntfy injoignable : {type(e).__name__}")
    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if webhook:
        content = fit_lines(f"**{title}**\n{body}" + (f"\n{click}" if click else ""), DISCORD_MAX_CHARS)
        try:
            r = requests.post(webhook, json={"content": content, "allowed_mentions": {"parse": []}},
                              headers={"User-Agent": USER_AGENT}, timeout=20)
            if r.status_code >= 300:
                print(f"Discord : {r.status_code} {r.text[:200]!r}")
        except requests.RequestException as e:
            print(f"Discord injoignable : {type(e).__name__}")


# ---------------------------------------------------------------- logique

def parse_sales(data):
    """Résumé {rareté: {"average", "sales"}} d'après la réponse du site.

    Le site ne donne que les SALES_LIMIT dernières ventes d'une carte : avec une liste pleine, "_truncated"
    signale qu'une vente plus ancienne peut exister. Un format inconnu lève ServerError : il ne doit
    jamais passer pour « aucune vente »."""
    if isinstance(data, dict) and isinstance(data.get("summary"), dict):
        return data["summary"]  # ancien format du site
    recent = data.get("recent") if isinstance(data, dict) else None
    if not isinstance(recent, list):
        found = sorted(data) if isinstance(data, dict) else type(data).__name__
        raise ServerError(f"réponse des ventes au format inconnu ({found})")
    prices = {}
    for sale in recent:
        rarity = sale.get("rarity") if isinstance(sale, dict) else None
        price = sale.get("final_price") if isinstance(sale, dict) else None
        if not rarity or isinstance(price, bool) or not isinstance(price, (int, float)):
            raise ServerError("vente au format inconnu dans la réponse du site")
        prices.setdefault(rarity, []).append(price)
    summary = {r: {"average": round(sum(p) / len(p)), "median": median(p), "sales": len(p)}
               for r, p in prices.items()}
    if len(recent) >= SALES_LIMIT:
        summary["_truncated"] = True
    return summary


def median(values):
    """Médiane arrondie : une vente hors norme ne la déplace pas, contrairement à la moyenne."""
    v = sorted(values)
    mid = len(v) // 2
    return round(v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2)


def sale_status(summary, rarity):
    """(prix moyen, vendue) pour cette rareté ; vendue vaut None si on ne peut pas le savoir."""
    entry = summary.get(rarity)
    if entry:
        return entry.get("average"), True
    return None, None if summary.get("_truncated") else False


def has_tag(item, tag_id, tag_name):
    for t in item.get("tags") or []:
        if isinstance(t, str) and t in (tag_id, tag_name):
            return True
        if isinstance(t, dict):
            values = {str(v) for v in t.values() if isinstance(v, (str, int))}
            nested = t.get("tag") if isinstance(t.get("tag"), dict) else {}
            values |= {str(v) for v in nested.values() if isinstance(v, (str, int))}
            if tag_id in values or tag_name in values:
                return True
    return False


def tag_ids_of(item):
    """Ids des tags d'une carte, quelle que soit la forme renvoyée (collection du site ou user_card_tags)."""
    ids = set()
    for t in item.get("tags") or []:
        if isinstance(t, str):
            ids.add(t)
        elif isinstance(t, dict):
            nested = t.get("tag") if isinstance(t.get("tag"), dict) else {}
            tid = t.get("tag_id") or t.get("id") or nested.get("id")
            if tid:
                ids.add(str(tid))
    return ids


def free_tag_ids(wm):
    """Ids des tags qui se superposent aux autres sans compter dans la règle du tag unique :
    GUERRE et Animée (ceux qui existent)."""
    return {i for i in (wm.find_tag_id(TAG_GUERRE), wm.find_tag_id(TAG_ANIMATED)) if i}


def exclusivity(item, wanted_id, managed, free=()):
    """Règle « un seul tag par carte », GUERRE et Animée (free) mis à part.
    managed : ids des tags que le script peut remplacer (ex. les paliers de prix) ; tout autre tag de la
    carte la bloque. Renvoie (poser, retirer, bloquants) : poser = wanted_id manque, retirer = tags gérés
    à ôter pour ne laisser que wanted_id, bloquants = ids des tags étrangers (alors rien n'est modifié)."""
    ids = tag_ids_of(item)
    blockers = sorted(i for i in ids if i not in managed and i not in free and i != wanted_id)
    if blockers:
        return False, [], blockers
    return wanted_id not in ids, sorted(i for i in ids if i in managed and i != wanted_id), []


def account_alert(profile):
    """Motif d'arrêt si le compte porte un avertissement ou une sanction du site, sinon None.
    Au 2026-12-20 : cheat_strikes 0, aucune sanction. Un service automatique s'arrête au premier signe."""
    reasons = []
    if profile.get("cheat_strikes"):
        reasons.append(f"cheat_strikes = {profile['cheat_strikes']}")
    if profile.get("activity_blocked_until"):
        reasons.append(f"activité bloquée jusqu'au {profile['activity_blocked_until']}")
    if profile.get("last_sanction_at") or profile.get("last_sanction_type"):
        reasons.append(f"sanction {profile.get('last_sanction_type')} le {profile.get('last_sanction_at')}")
    return " ; ".join(reasons) or None


PAUSE_MAX_MINUTES = 15  # plafond de la pause anti-bot : reprise au plus 15 min après un passage sur le site
VERIF_FILE = ".wm_verif"  # blocage anti-bot en cours, partagé par les services : une notification par blocage
VERIF_REMIND = timedelta(hours=3)  # rappel si le blocage dure
VERIF_LINK = f"{SITE}/pulls"


def _verif_state(update):
    """Lit et modifie, sous verrou, l'état partagé du blocage ({"blocked_at": iso} ou {}). update(d) -> envoyer ?"""
    with file_lock(DATA_DIR / f"{VERIF_FILE}.lock"):
        path = DATA_DIR / VERIF_FILE
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        send = update(d)
        path.write_text(json.dumps(d), encoding="utf-8")
    return send


def notify_blocked(what):
    """Prévient (une fois par blocage, tous services confondus, rappel toutes les 3 h) que le site demande sa
    vérification anti-bot : ouvrir un paquet sur le site la lève, le service reprend seul ensuite."""
    now = datetime.now(timezone.utc)

    def update(d):
        last = d.get("notified_at")
        if last and now - datetime.fromisoformat(last) < VERIF_REMIND:
            return False
        d.setdefault("blocked_at", now.isoformat(timespec="seconds"))
        d["notified_at"] = now.isoformat(timespec="seconds")
        return True

    if _verif_state(update):
        notify("WikiMasters : vérification anti-bot demandée",
               f"{what} en pause. Ouvre un paquet sur le site pour lever le blocage : "
               f"le service reprend seul dans les {PAUSE_MAX_MINUTES} min.",
               priority=4, tags=["robot"], click=VERIF_LINK)


def notify_resumed(what):
    """Prévient que le site accepte de nouveau, si un blocage avait été notifié (une seule fois)."""
    def update(d):
        sent = "notified_at" in d
        d.clear()
        return sent

    if _verif_state(update):
        notify("WikiMasters : reparti", f"{what} : le site accepte de nouveau, le service a repris.",
               priority=2, tags=["white_check_mark"])


def is_verification(exc):
    """L'erreur est-elle la vérification anti-bot du site (403 human_verification_required) ?"""
    return isinstance(exc, HumanNeeded) and "human_verification_required" in exc.message


class AntiBotPause:
    """Pause d'un service quand le site demande sa vérification anti-bot : base minutes, doublées à chaque refus
    (PAUSE_MAX_MINUTES au plus), un seul nouvel essai à la fin. Le service ne fait jamais la vérification :
    il attend que le site relâche. Gardée dans le dict d'état du service, sauvé par save()."""

    def __init__(self, state, save, base):
        self.state, self.save, self.base = state, save, base

    def minutes(self):
        return min(self.base * 2 ** self.state.get("verification_retries", 0), PAUSE_MAX_MINUTES)

    def until(self):
        """Fin de la pause en cours, ou None."""
        asked = self.state.get("verification_asked_at")
        return datetime.fromisoformat(asked) + timedelta(minutes=self.minutes()) if asked else None

    def waiting(self, now):
        """Fin de la pause si elle n'est pas finie, sinon None."""
        until = self.until()
        return until if until and now < until else None

    def refused(self):
        """Note un refus ; renvoie (minutes de pause, vrai si c'est le premier refus de ce blocage pour ce service)."""
        retries = self.state.get("verification_retries", -1) + 1 if "verification_asked_at" in self.state else 0
        self.state["verification_asked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.state["verification_retries"] = retries
        self.save(self.state)
        minutes = self.minutes()
        return minutes, retries == 0

    def accepted(self):
        """Le site accepte de nouveau : fin de la pause. Vrai s'il y en avait une."""
        if "verification_asked_at" not in self.state:
            return False
        self.state.pop("verification_asked_at")
        self.state.pop("verification_retries", None)
        self.save(self.state)
        return True


def run_service(name, loop, alert=True):
    """Lance la boucle d'un service et, avec alert, prévient sur ntfy / Discord s'il s'arrête, avec le motif.
    Code 4 (action humaine attendue) : systemd ne relance pas (RestartPreventExitStatus=4)."""
    try:
        loop()
    except KeyboardInterrupt:
        print("Interrompu.")
        sys.exit(130)
    except HumanNeeded as e:
        if alert:
            notify(f"WikiMasters : {name} arrêté", f"{e.message}\nRelance à la main une fois le problème réglé.",
                   priority=4, tags=["warning"])
        raise
    except SystemExit as e:
        if alert and e.code not in (0, None):
            notify(f"WikiMasters : {name} arrêté", f"{e.code}\nNouvel essai automatique dans 15 min.",
                   priority=3, tags=["warning"])
        raise
    except Exception as e:
        if alert:
            notify(f"WikiMasters : {name} arrêté", f"{type(e).__name__} : {e}\nNouvel essai automatique dans 15 min.",
                   priority=3, tags=["warning"])
        raise


def connect(delay, auto_refresh):
    """Lit .env, ouvre la session (renouvelée si besoin et permis) et renvoie le client."""
    setup_console()
    load_env(BASE_DIR / ".env")
    cookie = os.environ.get("WM_COOKIE")
    apikey = os.environ.get("SUPABASE_APIKEY")
    if not cookie or not apikey:
        sys.exit("WM_COOKIE et SUPABASE_APIKEY doivent être définis dans .env (voir README.md).")
    auth = Auth(cookie, apikey, os.environ.get("SUPABASE_URL"), DATA_DIR / SESSION_FILE, auto_refresh)
    if not auth.ensure_fresh():
        if auto_refresh:
            sys.exit("Session expirée et renouvellement refusé : recopie un cookie neuf dans .env (voir README.md).")
        sys.exit("Le token du cookie expire dans moins de 2 min : recharge le site et recopie le cookie,\n"
                 "ou relance avec --auto-refresh.")
    print(f"Connecté : user {auth.user_id[:8]}..., token valide encore {auth.remaining // 60} min"
          + (" (renouvellement auto)" if auto_refresh else ""))
    return WikiMasters(auth, delay)


def card_name(card):
    return card.get("wikipedia_title") or card.get("title") or card.get("name") or card.get("label") or card.get("id", "?")


def add_discard_args(ap):
    """Seuil de discard, le même pour toutes les raretés."""
    ap.add_argument("--threshold", type=float, default=DISCARD_THRESHOLD,
                    help=f"discard si prix moyen <= seuil (défaut {DISCARD_THRESHOLD}, sous le premier palier)")


def add_common_args(ap):
    """Options communes aux scripts."""
    ap.add_argument("--apply", action="store_true", help="modifie réellement les tags (sinon dry-run)")
    ap.add_argument("--limit", type=int, default=0, help="nombre max de cartes modifiées (0 = illimité)")
    ap.add_argument("--create-tags", action="store_true", help="crée les tags manquants dans le jeu")
    ap.add_argument("--delay", type=float, default=2.0, help="pause minimale entre requêtes en secondes (défaut 2) ; de toute façon, "
                         f"{max_calls_per_min():g} requêtes par minute au plus, tous scripts confondus")
    ap.add_argument("--cache-ttl", type=float, default=CACHE_TTL / 3600,
                    help="durée de validité des prix en cache, en heures (défaut 24)")
    ap.add_argument("--auto-refresh", action="store_true",
                    help="renouvelle le token avant expiration (cookie d'une session réservée au script)")
