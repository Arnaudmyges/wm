#!/usr/bin/env python3
"""
WikiMasters : ouverture automatique des paquets normaux.

  - la nuit (21 h -> 8 h, heure de Paris, voir --nuit) : tout ce qui est disponible ;
  - le jour : seulement quand le stock est plein (20/20 en premium, 10/10 sinon). Rien n'est perdu de la
    recharge, et les paquets restent à ouvrir à la main entre-temps.

Le stock vient de la fonction qu'appelle la page Paquets à son chargement (sync_profile_packs). Entre deux
passages, le service dort jusqu'au prochain moment utile : la nuit, avant que le stock ne soit plein (toutes
les 30 à 45 min en premium, recharge d'un paquet toutes les 3 min) ; le jour, jusqu'à l'heure où il le sera.

Chaque carte ouverte est notée dans packs_log.jsonl (récap : wikimasters_recap.py). Avec --notify, une UR ou
une L tirée part tout de suite sur ntfy / Discord, et le récap de la nuit au premier passage après 8 h.

Vérification anti-bot demandée par le site (un test de temps en temps, qui arrive aussi à la main et passe en
attendant ; vu après 8 paquets le 2026-12-20) : pause d'1 min (--pause-verif), puis un seul nouvel essai ;
la pause double à chaque refus (15 min au plus). Avec --notify, une notification au premier refus, lien vers
le site : y ouvrir un paquet lève le blocage, et le service repart seul dans les 15 min (notification « reparti »).
Arrêt, avec notification, au moindre avertissement sur le compte (cheat_strikes, sanction, blocage), sur un
autre refus d'ouverture, une session refusée ou un blocage du site.

Par défaut en DRY-RUN : un seul passage, qui dit ce qu'il ferait.

  python wikimasters_paquets.py                                 # dry-run
  python wikimasters_paquets.py --apply --once                  # un passage réel
  python wikimasters_paquets.py --apply --auto-refresh --notify # service : boucle sans fin
"""
import argparse
import json
import random
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from wikimasters_common import (DATA_DIR, AntiBotPause, HumanNeeded, NoPacksLeft, PackRefused, ServerError, account_alert,
                                card_name, connect, is_verification, notify, notify_blocked,
                                notify_resumed, run_service)
from wikimasters_recap import LOG_FILE, RARITY_ORDER, load_log, recap_text

PARIS = ZoneInfo("Europe/Paris")
STATE_FILE = DATA_DIR / "paquets_state.json"
MAX_PACKS = {True: 20, False: 10}  # stock maximal : premium, normal
REGEN_MINUTES = {True: 3, False: 10}  # un paquet regagné toutes les N minutes : premium, normal
ALERT_RARITIES = ("L", "UR")  # tirage signalé tout de suite


def parse_window(text):
    """'21-8' -> (21, 8) : heures de début et de fin de la nuit."""
    start, end = (int(x) for x in text.split("-"))
    if not (0 <= start < 24 and 0 <= end < 24) or start == end:
        raise argparse.ArgumentTypeError("plage au format DEBUT-FIN, ex. 21-8")
    return start, end


def is_night(now, window):
    h, (start, end) = now.astimezone(PARIS).hour, window
    return (h >= start or h < end) if start > end else start <= h < end


def next_hour(now, hour):
    """Prochain passage à hour:00, heure de Paris, strictement après now."""
    local = now.astimezone(PARIS)
    target = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= local:
        target = (target + timedelta(days=1)).replace(hour=hour)
    return target.astimezone(timezone.utc)


def next_wake(now, profile, remaining, window):
    """Heure du prochain passage, avec un peu de hasard pour ne pas tomber à heure fixe."""
    pro = bool(profile.get("is_pro"))
    top, regen = MAX_PACKS[pro], timedelta(minutes=REGEN_MINUTES[pro])
    try:
        last_regen = datetime.fromisoformat(profile["packs_last_regen_at"])
    except (KeyError, TypeError, ValueError):
        last_regen = now
    full_at = last_regen + regen * (top - remaining)
    if full_at <= now + timedelta(minutes=1):  # repère de recharge ancien (stock resté plein) : une recharge
        full_at = now + regen * max(top - remaining, 1)
    if is_night(now, window):
        # avant que le stock ne soit plein : rien de perdu, et peu de passages
        wake = min(now + regen * top * random.uniform(0.5, 0.75), full_at - timedelta(minutes=2))
    else:
        wake = min(full_at + timedelta(seconds=random.uniform(20, 90)),
                   next_hour(now, window[0]) + timedelta(seconds=random.uniform(0, 120)))
    return max(wake, now + timedelta(minutes=1))


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(STATE_FILE)


def log_cards(cards, opened_at):
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        for c in cards:
            f.write(json.dumps({
                "pack": opened_at, "user_card_id": c.get("user_card_id"), "card_id": c.get("id"),
                "title": card_name(c), "rarity": c.get("rarity"), "shiny": bool(c.get("is_shiny")),
            }, ensure_ascii=False) + "\n")


def open_packs(wm, count, alerts, pause, notify_on):
    """Ouvre count paquets ; renvoie le nombre ouvert. Les cartes rares vont dans alerts.
    Si le site demande une vérification anti-bot (un test de temps en temps, qui passe en attendant), pause."""
    opened = 0
    for _ in range(count):
        if not wm.ensure_token():
            raise SystemExit("Token expiré et renouvellement impossible.")
        opened_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            cards = wm.open_pack()
        except NoPacksLeft:
            # le stock lu au début du passage a été consommé entre-temps (ouverture à la main sur le site)
            print(f"  plus de paquet en stock après {opened} : ouverts ailleurs entre-temps, fin du passage")
            break
        except PackRefused as e:
            # le stock annonçait des paquets : refus inattendu (vérification humaine ?) -> on n'insiste pas
            raise HumanNeeded(f"Ouverture refusée par le site après {opened} paquet(s) : {e}")
        except HumanNeeded as e:
            if not is_verification(e):
                raise
            minutes, _ = pause.refused()
            print(f"  vérification anti-bot demandée après {opened} paquet(s) : pause de {minutes:.0f} min")
            if notify_on:  # une seule notification par blocage, tous services confondus (notify_blocked)
                notify_blocked("Ouverture des paquets")
            break
        except ServerError as e:
            print(f"  erreur serveur ({e}) : passage interrompu, nouvel essai au prochain")
            break
        opened += 1
        if pause.accepted():
            print("  ouverture acceptée de nouveau : fin de la pause anti-bot")
            if notify_on:
                notify_resumed("Ouverture des paquets")
        log_cards(cards, opened_at)
        rarities = sorted((c.get("rarity") or "?" for c in cards),
                          key=lambda r: RARITY_ORDER.index(r) if r in RARITY_ORDER else 99)
        print(f"  paquet {opened}/{count} : {' '.join(rarities)}")
        alerts += [c for c in cards if c.get("rarity") in ALERT_RARITIES]
    return opened


def one_pass(wm, args, state):
    """Un passage ; renvoie l'heure du prochain."""
    now = datetime.now(timezone.utc)
    if not wm.ensure_token():
        raise SystemExit("Token expiré et renouvellement impossible.")
    profile = wm.profile()
    alert = account_alert(profile)
    if alert:
        raise HumanNeeded(f"Avertissement sur le compte : {alert}. Ouverture automatique arrêtée.")
    pause = AntiBotPause(state, save_state, args.pause_verif)
    until = pause.waiting(now)
    if until:  # un seul nouvel essai à la fin de la pause, jamais de rafale
        print(f"[{now.astimezone(PARIS):%H:%M}] pause anti-bot jusqu'à {until.astimezone(PARIS):%H:%M}")
        return until + timedelta(seconds=random.uniform(10, 60))
    pro = bool(profile.get("is_pro"))
    top, remaining = MAX_PACKS[pro], int(profile.get("packs_remaining") or 0)
    night = is_night(now, args.nuit)
    todo = remaining if (night or remaining >= top) else 0
    local = now.astimezone(PARIS).strftime("%H:%M")
    print(f"[{local}] stock {remaining}/{top} ({'premium' if pro else 'normal'}), "
          f"{'nuit' if night else 'jour'} : {todo} paquet(s) à ouvrir")

    opened, alerts = 0, []
    if todo and args.apply:
        opened = open_packs(wm, todo, alerts, pause, args.notify)
    if alerts and args.notify:
        lines = [f"{c.get('rarity')}  {card_name(c)}" + ("  (shiny)" if c.get("is_shiny") else "") for c in alerts]
        best = alerts[0].get("rarity")
        notify(f"WikiMasters : {len(alerts)} {'/'.join(ALERT_RARITIES)} tirée(s)", "\n".join(lines),
               priority=5 if best == "L" else 4, tags=["tada"])

    # récap de la nuit, une fois, au premier passage de jour
    today = now.astimezone(PARIS).date().isoformat()
    if not night and args.apply and args.notify and state.get("night_recap") != today:
        since = next_hour(now - timedelta(days=1), args.nuit[0])  # début de la dernière nuit
        entries = load_log(since)
        if entries:
            notify("WikiMasters : récap de la nuit", recap_text(entries, top=12), priority=3, tags=["package"])
        state["night_recap"] = today
        save_state(state)

    wake = next_wake(datetime.now(timezone.utc), profile, remaining - opened if args.apply else remaining, args.nuit)
    if pause.until():  # refusé pendant ce passage : retour à la fin de la pause
        wake = pause.until() + timedelta(seconds=random.uniform(10, 60))
    print(f"  {opened} ouvert(s) ; prochain passage à {wake.astimezone(PARIS):%H:%M} (Paris)")
    return wake


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="ouvre vraiment les paquets (sinon un passage à blanc)")
    ap.add_argument("--once", action="store_true", help="un seul passage puis sortie")
    ap.add_argument("--nuit", type=parse_window, default=(21, 8),
                    help="plage où tout est ouvert, heures de Paris DEBUT-FIN (défaut 21-8)")
    ap.add_argument("--notify", action="store_true", help="UR / L tirées et récap de la nuit sur ntfy / Discord")
    ap.add_argument("--pause-verif", type=float, default=1,
                    help="pause en minutes après une demande de vérification anti-bot, doublée à chaque refus "
                         "(défaut 1, 15 min au plus)")
    ap.add_argument("--delay", type=float, default=2.0, help="pause minimale entre requêtes, en secondes")
    ap.add_argument("--auto-refresh", action="store_true", help="renouvelle le token avant expiration")
    args = ap.parse_args()

    wm = connect(args.delay, args.auto_refresh)
    state = load_state()

    def loop():
        while True:
            wake = one_pass(wm, args, state)
            if args.once or not args.apply:
                return
            time.sleep(max(0.0, (wake - datetime.now(timezone.utc)).total_seconds()))

    run_service("ouverture des paquets", loop, alert=args.notify)


if __name__ == "__main__":
    main()
