#!/usr/bin/env python3
"""
WikiMasters : mise en vente automatique des cartes à palier de prix ("Prix 0075+" ... "Prix 4800+").

Tant qu'il reste une place (10 ventes à la fois en premium, 5 sinon, lu sur le site), le service met en vente
un exemplaire, aux enchères, pour 30 min (--duree), au prix de départ = médiane des ventes récentes de la
carte dans sa rareté, relue juste avant (le site en donne 5 au plus ; sans vente dans la rareté : le seuil
du palier).

Ordre : tout est essayé une fois avant le moindre deuxième essai (deuxième passe, même prix de départ,
au plus tôt --relance-jours après l'invendu, 2 par défaut) ; dans chaque passe, médiane décroissante (en cache 48 h). Après deux enchères sans acheteur, la carte n'est plus
proposée. Un exemplaire vendu libère le suivant (« vends tout »).
Les "Tri · jamais vendu" (SR, UR, L) passent en dernier recours, quand plus aucune carte à palier n'attend,
et seulement avec un prix de départ par rareté (--prix-jamais-vendu SR=150,UR=300,L=600).

Jamais mises en vente : favoris, shiny, GUERRE, échanges en cours (les Animée, si).
Vérification anti-bot demandée par le site (vue le 2026-12-20) : pause d'1 min doublée à chaque refus (15 min au
plus), les enchères en cours restent suivies, et la vente repart seule dès que le site relâche. Avec --notify,
une notification au premier refus, lien vers le site : y ouvrir un paquet lève le blocage.
Arrêt, avec notification, au moindre avertissement sur le compte, sur une session refusée ou un blocage
du site. Suivi des ventes dans vente_state.json, résultats dans vente_log.jsonl.

Par défaut en DRY-RUN : un seul passage, qui dit ce qu'il mettrait en vente et à quel prix.

  python wikimasters_vente.py                                 # dry-run
  python wikimasters_vente.py --apply --once                  # remplit les places libres, puis sortie
  python wikimasters_vente.py --apply --auto-refresh --notify # service : boucle sans fin
"""
import argparse
import json
import random
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from wikimasters_common import (DATA_DIR, DEFAULT_TIERS, AntiBotPause, PriceCache, TAG_GUERRE, TAG_NO_SALES,
                                HumanNeeded, SaleRefused, ServerError, account_alert, connect, is_verification,
                                notify_blocked, notify_resumed, run_service, tier_tag_name)

STATE_FILE = DATA_DIR / "vente_state.json"
LOG_FILE = DATA_DIR / "vente_log.jsonl"
MAX_TRIES = 2  # enchères sans acheteur avant d'abandonner la carte
PRICE_TTL = 48 * 3600  # validité d'un prix en cache pour l'ordre de vente (le prix de départ est toujours relu)
PARIS = ZoneInfo("Europe/Paris")
LOST_AFTER = timedelta(hours=2)  # enchère suivie absente du site si longtemps après sa fin : comptée invendue


def parse_prices(text):
    """'SR=150,UR=300' -> {'SR': 150, 'UR': 300}."""
    prices = {}
    for part in filter(None, (p.strip() for p in (text or "").split(","))):
        rarity, _, value = part.partition("=")
        prices[rarity.strip().upper()] = int(value)
    return prices


def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    # suivi par carte du catalogue et rareté (card_key), pas par exemplaire : une carte invendue revient
    # dans la collection avec un nouvel user_card_id (vu le 2026-12-20 : Ngeri-Ngeri Sedap 4 fois en un jour)
    state.setdefault("by_card", None)  # {card_key: {"unsold": n, "sold": n, "last_unsold": iso}} ; None : à reconstruire
    state.setdefault("auctions", {})  # enchères en cours lancées par le service
    return state


def card_key(card_id, rarity):
    return f"{card_id}|{rarity or ''}"


def tally(entry, status, end_at):
    if status == "settled_sold":
        entry["sold"] = entry.get("sold", 0) + 1
    else:
        entry["unsold"] = entry.get("unsold", 0) + 1
        if end_at and end_at > entry.get("last_unsold", ""):
            entry["last_unsold"] = end_at


def rebuild_by_card(state, cards):
    """Reconstruit le suivi par carte depuis vente_log.jsonl (avant le 2026-12-21, suivi par exemplaire) ;
    une ligne du journal sans card_id est rattachée par titre et rareté aux cartes de la collection."""
    by_title = {(c["title"], c["rarity"]): card_key(c["card_id"], c["rarity"]) for c in cards}
    for info in state["auctions"].values():
        if "key" not in info and (info.get("title"), info.get("rarity")) in by_title:
            info["key"] = by_title[(info["title"], info["rarity"])]
    by_card = {}
    if LOG_FILE.exists():
        with open(LOG_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                key = e.get("key") or by_title.get((e.get("title"), e.get("rarity")))
                if key:
                    tally(by_card.setdefault(key, {}), e.get("status"), e.get("end_at") or e.get("checked_at"))
    state["by_card"] = by_card
    state.pop("cards", None)
    return len(by_card)


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def reconcile(state, market, now):
    """Reporte l'issue des enchères suivies qui sont terminées. Renvoie les lignes à afficher."""
    active = {a["id"] for a in market["selling"]}
    ended = {a["id"]: a for a in market["history"]}
    lines = []
    for auction_id, info in list(state["auctions"].items()):
        if auction_id in active:
            continue
        a = ended.get(auction_id)
        if a is None and now < datetime.fromisoformat(info["end_at"]) + LOST_AFTER:
            continue  # pas encore dans l'historique : on attend
        status = a.get("status") if a else "perdue de vue"
        if info.get("key"):
            tally(state["by_card"].setdefault(info["key"], {}), status, info["end_at"])
        final = a.get("final_price") if a else None
        lines.append(f"  {status:<15} {info['rarity']:<2} {info['title']}  départ {info['price']}"
                     + (f", vendue {final}" if final else ""))
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({**info, "auction_id": auction_id, "status": status, "final_price": final,
                                "checked_at": now.isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")
        del state["auctions"][auction_id]
    return lines


def load_candidates(wm, args):
    """Cartes à vendre : [{id, card_id, rarity, title, count, seuil, no_sales}], sans les exclues."""
    tiers = sorted({float(t) for t in DEFAULT_TIERS.split(",")}, reverse=True)
    tier_of = {}  # tag_id -> seuil
    for seuil in tiers:
        tid = wm.find_tag_id(tier_tag_name(seuil))
        if tid and seuil >= args.palier_min:
            tier_of[tid] = seuil
    no_sales_id = wm.find_tag_id(TAG_NO_SALES) if args.prix_jamais_vendu else None
    guerre_id = wm.find_tag_id(TAG_GUERRE)
    seuil_of, no_sales, guerre = {}, set(), set()
    for ucid, tid in wm.tag_rows([t for t in (*tier_of, no_sales_id, guerre_id) if t]):
        if tid in tier_of:
            seuil_of[ucid] = max(seuil_of.get(ucid, 0), tier_of[tid])
        elif tid == no_sales_id:
            no_sales.add(ucid)
        elif tid == guerre_id:
            guerre.add(ucid)
    pending = wm.pending_trades()
    out, skipped = [], {"favori": 0, "shiny": 0, "GUERRE": 0, "échange": 0}
    for c in wm.user_cards_by_ids(set(seuil_of) | no_sales):
        reason = ("favori" if c.get("starred") else "shiny" if c.get("is_shiny") else
                  "GUERRE" if c["id"] in guerre else "échange" if c["id"] in pending else None)
        if reason:
            skipped[reason] += 1
            continue
        out.append({"id": c["id"], "card_id": c["card_id"], "rarity": c.get("snapshot_rarity"),
                    "title": c.get("snapshot_title") or c["card_id"], "count": int(c.get("count") or 1),
                    "seuil": seuil_of.get(c["id"], 0), "no_sales": c["id"] not in seuil_of})
    excluded = ", ".join(f"{n} {k}" for k, n in skipped.items() if n) or "aucune"
    print(f"Cartes à vendre : {sum(not c['no_sales'] for c in out)} à palier, "
          f"{sum(c['no_sales'] for c in out)} jamais vendues ; exclues : {excluded}")
    # médiane de chaque carte, pour vendre les plus chères d'abord : relue si le cache (48 h) ne l'a pas
    cache = PriceCache(DATA_DIR / "price_cache.json", ttl=PRICE_TTL)
    def unknown(c):  # jamais lue, ou lue avant que le cache ne garde la médiane
        summary = cache.get(c["card_id"])
        return summary is None or "median" not in (summary.get(c["rarity"]) or {"median": None})
    missing = [c for c in out if not c["no_sales"] and unknown(c)]
    if missing:
        print(f"Lecture des prix de {len(missing)} carte(s), une fois (environ {len(missing) / 10:.0f} min)...")
    for c in missing:
        if not wm.ensure_token():
            raise SystemExit("Token expiré et renouvellement impossible.")
        try:
            cache.put(c["card_id"], wm.sales_summary(c["card_id"]))
        except ServerError as e:
            print(f"  prix illisible pour {c['title']} ({e})")
    for c in out:
        entry = (cache.get(c["card_id"]) or {}).get(c["rarity"]) or {}
        c["median"] = entry.get("median") or entry.get("average") or c["seuil"]
    return out


def tried(state, c):
    """Essais déjà faits pour cette carte (tous exemplaires) : {"unsold", "sold", "last_unsold"}."""
    return state["by_card"].get(card_key(c["card_id"], c["rarity"]), {})


def resting(state, c, now, days):
    """Fin du repos d'une carte invendue avant sa passe suivante, ou None si elle peut repartir."""
    last = tried(state, c).get("last_unsold")
    if not last:
        return None
    until = datetime.fromisoformat(last) + timedelta(days=days)
    return until if now < until else None


def queue(candidates, state, busy, prices, now, days):
    """Cartes à tenter, dans l'ordre : passe (essais ratés), puis médiane décroissante ; les jamais vendues
    en dernier recours seulement. Une carte invendue attend `days` jours avant sa passe suivante."""
    def unsold(c):
        return tried(state, c).get("unsold", 0)

    ready = [c for c in candidates if c["id"] not in busy and card_key(c["card_id"], c["rarity"]) not in busy
             and c["count"] > 0 and unsold(c) < MAX_TRIES
             and not resting(state, c, now, days)]
    tiered = [c for c in ready if not c["no_sales"]]
    if not tiered:  # dernier recours : plus aucune carte à palier n'attend
        tiered = [c for c in ready if c["no_sales"] and c["rarity"] in prices]
    return sorted(tiered, key=lambda c: (unsold(c), -c["median"]))


def start_price(wm, c, prices):
    """Prix de départ : médiane des ventes récentes dans la rareté de la carte, sinon le seuil du palier."""
    if c["no_sales"]:
        return prices[c["rarity"]], "prix fixé (jamais vendue)"
    entry = wm.sales_summary(c["card_id"]).get(c["rarity"]) or {}
    if entry.get("median"):
        return entry["median"], f"médiane de {entry.get('sales')} vente(s)"
    return int(c["seuil"]), "seuil du palier (aucune vente récente dans la rareté)"


def one_pass(wm, args, state, cache):
    """Un passage : bilan des enchères finies, places libres remplies. Renvoie l'heure du prochain."""
    now = datetime.now(timezone.utc)
    if not wm.ensure_token():
        raise SystemExit("Token expiré et renouvellement impossible.")
    alert = account_alert(wm.profile())
    if alert:
        raise HumanNeeded(f"Avertissement sur le compte : {alert}. Vente automatique arrêtée.")
    pause = AntiBotPause(state, save_state, args.pause_verif)
    try:
        market = wm.my_auctions()
    except HumanNeeded as e:
        if not is_verification(e):
            raise
        minutes, _ = pause.refused()
        print(f"[{now.astimezone(PARIS):%H:%M}] vérification anti-bot demandée sur le marché : pause de {minutes:.0f} min")
        if args.notify:  # une seule notification par blocage, tous services confondus (notify_blocked)
            notify_blocked("Mise en vente")
        return pause.until() + timedelta(seconds=random.uniform(10, 60))
    if cache.get("at") is None or now - cache["at"] > timedelta(hours=args.relecture):
        cache["cards"], cache["at"] = load_candidates(wm, args), now
    if state["by_card"] is None:
        print(f"  suivi par carte reconstruit depuis {LOG_FILE.name} : {rebuild_by_card(state, cache['cards'])} carte(s)")
    for line in reconcile(state, market, now):
        print(line)
    save_state(state)
    # exemplaires en vente, et cartes déjà en vente (un exemplaire à la fois par carte)
    busy = ({a.get("card_id") for a in market["selling"]} | {i["ucid"] for i in state["auctions"].values()}
            | {i["key"] for i in state["auctions"].values() if i.get("key")})
    free = market["max"] - len(market["selling"]) - args.garder_places
    paused = pause.waiting(now)
    if paused:  # les enchères en cours sont suivies, mais rien n'est mis en vente avant la fin de la pause
        print(f"  pause anti-bot jusqu'à {paused.astimezone(PARIS):%H:%M} : aucune mise en vente d'ici là")
        free = 0
    todo = queue(cache["cards"], state, busy, args.prix_jamais_vendu, now, args.relance_jours)
    rest = [r for c in cache["cards"] if c["id"] not in busy and card_key(c["card_id"], c["rarity"]) not in busy
            and c["count"] > 0
            and tried(state, c).get("unsold", 0) < MAX_TRIES
            and (r := resting(state, c, now, args.relance_jours))]
    print(f"[{now.astimezone(PARIS):%H:%M}] ventes en cours {len(market['selling'])}/{market['max']}, "
          f"{max(free, 0)} place(s) libre(s), {len(todo)} carte(s) en attente"
          + (f", {len(rest)} au repos avant leur seconde passe (prochaine le {min(rest).astimezone(PARIS):%d/%m à %H:%M})"
             if rest else ""))

    refused = 0
    for c in todo[:max(free, 0)]:
        if not wm.ensure_token():
            raise SystemExit("Token expiré et renouvellement impossible.")
        try:
            price, why = start_price(wm, c, args.prix_jamais_vendu)
        except ServerError as e:
            print(f"  prix illisible pour {c['title']} ({e}) : reportée")
            continue
        label = f"{c['rarity']:<2} {c['title']}  départ {price} ({why})"
        if not args.apply:
            print(f"  [à blanc] {label}")
            continue
        try:
            auction_id = wm.create_auction(c["id"], price, args.duree)
        except HumanNeeded as e:
            if not is_verification(e):
                raise
            minutes, _ = pause.refused()
            print(f"  vérification anti-bot demandée : pause de {minutes:.0f} min, rien n'est mis en vente d'ici là")
            if args.notify:
                notify_blocked("Mise en vente")
            break
        except SaleRefused as e:
            print(f"  refusée : {label} -> {e}")
            tally(state["by_card"].setdefault(card_key(c["card_id"], c["rarity"]), {}), "refused",
                  datetime.now(timezone.utc).isoformat(timespec="seconds"))
            refused += 1
            if refused >= 3:
                print("  3 refus : passage interrompu")
                break
            continue
        except ServerError as e:
            print(f"  erreur serveur sur {c['title']} ({e}) : passage interrompu")
            break
        refused = 0
        if pause.accepted():
            print("  mise en vente acceptée de nouveau : fin de la pause anti-bot")
            if args.notify:
                notify_resumed("Mise en vente")
        c["count"] -= 1
        state["auctions"][auction_id] = {
            "ucid": c["id"], "key": card_key(c["card_id"], c["rarity"]), "title": c["title"],
            "rarity": c["rarity"], "price": price,
            "listed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "end_at": (datetime.now(timezone.utc) + timedelta(minutes=args.duree)).isoformat(timespec="seconds"),
        }
        save_state(state)
        print(f"  en vente : {label}")
    if args.apply and not todo and free > 0 and not pause.until():
        print("  rien à vendre pour l'instant (tout a été essayé deux fois, au repos, ou aucune carte à palier)")

    # prochain passage : juste après la fin de la plus proche enchère, au plus tard dans 30 min
    ends = [datetime.fromisoformat(a["end_at"]) for a in market["selling"] if a.get("end_at")]
    ends += [datetime.fromisoformat(i["end_at"]) for i in state["auctions"].values()]
    wake = now + timedelta(minutes=30)
    if ends:
        wake = min(wake, min(ends) + timedelta(seconds=random.uniform(60, 150)))
    if pause.until():
        wake = min(wake, pause.until() + timedelta(seconds=random.uniform(10, 60)))
    wake = max(wake, now + timedelta(minutes=1))
    print(f"  prochain passage à {wake.astimezone(PARIS):%H:%M} (Paris)")
    return wake


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="met vraiment en vente (sinon un passage à blanc)")
    ap.add_argument("--once", action="store_true", help="un seul passage puis sortie")
    ap.add_argument("--duree", type=int, default=30, help="durée d'une enchère en minutes (défaut 30)")
    ap.add_argument("--palier-min", type=float, default=0,
                    help="ne vend que les paliers à partir de ce seuil (défaut : tous, 75 compris)")
    ap.add_argument("--prix-jamais-vendu", type=parse_prices, default={},
                    help="prix de départ des Tri · jamais vendu, par rareté (ex. SR=150,UR=300,L=600) ; "
                         "sans lui, elles ne sont jamais mises en vente")
    ap.add_argument("--garder-places", type=int, default=0, help="places de vente laissées libres pour toi")
    ap.add_argument("--relecture", type=float, default=3, help="relit la collection toutes les N heures (défaut 3)")
    ap.add_argument("--relance-jours", type=float, default=2,
                    help="jours d'attente d'une carte invendue avant sa seconde passe (défaut 2)")
    ap.add_argument("--notify", action="store_true",
                    help="prévient sur ntfy / Discord si le service s'arrête ou si le site demande sa vérification")
    ap.add_argument("--pause-verif", type=float, default=1,
                    help="pause en minutes après une demande de vérification anti-bot, doublée à chaque refus "
                         "(défaut 1, 15 min au plus)")
    ap.add_argument("--delay", type=float, default=2.0, help="pause minimale entre requêtes, en secondes")
    ap.add_argument("--auto-refresh", action="store_true", help="renouvelle le token avant expiration")
    args = ap.parse_args()

    wm = connect(args.delay, args.auto_refresh)
    state, cache = load_state(), {}

    def loop():
        while True:
            wake = one_pass(wm, args, state, cache)
            if args.once or not args.apply:
                return
            time.sleep(max(0.0, (wake - datetime.now(timezone.utc)).total_seconds()))

    run_service("vente automatique", loop, alert=args.notify)


if __name__ == "__main__":
    main()
