#!/usr/bin/env python3
"""
WikiMasters : valeur des cartes rangées dans un thème. Une carte à thème ne reçoit aucun tag de prix,
ce rapport donne donc son prix moyen, pour repérer celles qui valent cher. Il ne modifie aucun tag.

Deux modes :
  python wikimasters_valeur.py --auto-refresh          # relevé : lit la collection, demande les prix manquants
  python wikimasters_valeur.py --show                  # affiche le dernier relevé, sans aucune requête
  python wikimasters_valeur.py --show --min 300        # autre seuil (défaut 150)
  python wikimasters_valeur.py --show --theme Lieux    # un seul thème
  python wikimasters_valeur.py --show --rarities L     # une ou plusieurs raretés (ex. SR,UR)

--show donne d'abord la valeur totale (prix moyen × exemplaires) des cartes retenues par --rarities et --theme.

Le relevé garde ses prix 7 jours dans value_cache.json, à part du cache des autres scripts (48 h) : il
est relancé chaque nuit par run_wikimasters.py : il ajoute les nouvelles cartes à thème, et chaque prix
n'est redemandé qu'au bout de 6 jours et demi.
Il réutilise aussi les prix encore frais du cache des autres scripts. Premier relevé : environ 9 h pour
2750 cartes à thème, à 10 requêtes par minute au plus.

Voir README.md pour la configuration (.env).
"""
import argparse
import json
import sys
from datetime import datetime, timezone

from wikimasters_common import ALL_RARITIES, DATA_DIR, PriceCache, ServerError, card_name, connect, has_tag, write_csv
from wikimasters_themes import THEMES_FILE, load_rules

VALUE_RARITIES = ALL_RARITIES  # toutes, L comprises : ce sont souvent les cartes à thème les plus chères
REPORT_FILE = DATA_DIR / "valeur.json"
VALUE_CACHE = DATA_DIR / "value_cache.json"
MIN_PRICE = 150


def fmt(x):
    """Nombre entier avec espaces entre milliers : 196 082."""
    return f"{x:,.0f}".replace(",", " ")


def print_total(cards, wanted, theme=None):
    """Valeur totale (prix moyen × exemplaires) des cartes retenues par --rarities et --theme, --min ignoré."""
    kept = [c for c in cards if c["rarete"].upper() in wanted and (not theme or c["theme"] == theme)]
    priced = [c for c in kept if c["prix"] is not None]
    unpriced = sum(c["exemplaires"] for c in kept if c["prix"] is None)
    by_rarity = {}
    for c in priced:
        by_rarity[c["rarete"]] = by_rarity.get(c["rarete"], 0) + c["prix"] * c["exemplaires"]
    total = sum(by_rarity.values())
    print(f"Valeur totale{f' ({theme})' if theme else ''} : {fmt(total)} "
          f"({sum(c['exemplaires'] for c in priced)} exemplaire(s) au prix moyen du marché"
          + (f", {unpriced} sans prix non compté(s)" if unpriced else "") + ")")
    if len(by_rarity) > 1:
        print("  " + " | ".join(f"{r} {fmt(v)}" for r, v in sorted(by_rarity.items(), key=lambda t: -t[1])))


def show(args):
    """Affiche le dernier relevé, sans requête vers le site."""
    if not REPORT_FILE.exists():
        sys.exit("Aucun relevé pour l'instant : il est fait chaque nuit par le passage complet "
                 "(ou python wikimasters_valeur.py --auto-refresh).")
    report = json.loads(REPORT_FILE.read_text(encoding="utf-8"))
    cards = report["cards"]
    priced = [c for c in cards if c["prix"] is not None]
    wanted = {r.strip().upper() for r in args.rarities.split(",") if r.strip()}
    top = [c for c in priced if c["prix"] >= args.min and c["rarete"].upper() in wanted
           and (not args.theme or c["theme"] == args.theme)]
    print(f"Relevé du {report['at']} : {len(cards)} cartes à thème ({report['rarities']}), "
          f"{len(priced)} avec un prix.")
    if not report.get("complete", True):
        print("Relevé incomplet (arrêt en cours de route) : certaines cartes manquent.")
    surveyed = {r.strip().upper() for r in report["rarities"].split(",")}
    if wanted - surveyed:
        print(f"Pas encore relevé dans ce relevé : {', '.join(sorted(wanted - surveyed))} "
              "(le prochain passage complet les ajoutera).")
    if wanted < surveyed:
        print(f"Raretés affichées : {', '.join(r for r in report['rarities'].split(',') if r.strip().upper() in wanted)}")
    print_total(cards, wanted, args.theme)
    print(f"\nÀ {args.min:g} ou plus : {len(top)} carte(s), {sum(c['exemplaires'] for c in top)} exemplaire(s).")
    for theme in report["themes"]:
        group = sorted((c for c in top if c["theme"] == theme), key=lambda c: -c["prix"])
        if not group:
            continue
        print(f"\n{theme} ({len(group)})")
        for c in group:
            extra = ("  shiny" if c["shiny"] else "") + (f"  x{c['exemplaires']}" if c["exemplaires"] > 1 else "")
            print(f"  {c['rarete']:<3}{c['prix']:>6}  {c['ventes'] or 0:>3} vente(s)  {c['nom']}{extra}")


def survey(args):
    """Relevé : prix moyen de chaque carte à thème, écrit dans valeur.json."""
    rules = load_rules(THEMES_FILE)
    wm = connect(args.delay, args.auto_refresh)
    theme_ids = {t: wm.find_tag_id(t) for t in rules}
    theme_ids = {t: i for t, i in theme_ids.items() if i}
    fresh = PriceCache(DATA_DIR / "price_cache.json", ttl=args.fresh_ttl * 3600)  # lu, jamais écrit ici
    cache = PriceCache(VALUE_CACHE, ttl=args.cache_ttl * 3600)
    print(f"Thèmes suivis : {', '.join(theme_ids)} | raretés {args.rarities}")
    print(f"Prix en cache : {len(cache.data)} (relevé, < {args.cache_ttl:g} h), "
          f"{len(fresh.data)} (autres scripts, < {args.fresh_ttl:g} h)\n")

    cards, fetched, reused = [], 0, 0
    expiring = server_down = capped = False
    server_errors = 0
    for rarity in [r.strip() for r in args.rarities.split(",") if r.strip()]:
        if expiring or server_down or capped:
            break
        for item, _pending in wm.collection(rarity):
            if not wm.ensure_token():
                expiring = True
                break
            theme = next((t for t, i in theme_ids.items() if has_tag(item, i, t)), None)
            if not theme:
                continue
            card = item.get("card") or {}
            card_id = item.get("card_id") or card.get("id")
            r_code = card.get("rarity") or rarity
            summary = cache.get(card_id)
            if summary is None:
                summary = fresh.get(card_id)
                if summary is not None:
                    cache.put(card_id, summary)
                    reused += 1
            if summary is None:
                if args.max_cards and fetched >= args.max_cards:
                    capped = True
                    break
                try:
                    summary = wm.sales_summary(card_id)
                    cache.put(card_id, summary)
                    server_errors = 0
                except ServerError as e:
                    print(f"Erreur prix pour {card_name(card)} : {e}")
                    summary, server_errors = {}, server_errors + 1
                fetched += 1
                if fetched % 100 == 0:
                    print(f"{fetched} prix demandés, {len(cards)} cartes à thème vues")
            stats = summary.get(r_code) or {}
            cards.append({"user_card_id": item["id"], "card_id": card_id, "nom": card_name(card),
                          "rarete": r_code, "theme": theme, "prix": stats.get("average"),
                          "ventes": stats.get("sales"), "shiny": bool(item.get("is_shiny")),
                          "exemplaires": item.get("count", 1)})
            if server_errors >= 3:
                server_down = True
                break
        if wm.collection_error:
            print(f"Erreur serveur sur la page de collection : {wm.collection_error}")
            server_down = True

    complete = not (expiring or server_down or capped)
    report = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "rarities": args.rarities,
              "themes": list(rules), "complete": complete, "cards": cards}
    tmp = REPORT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    tmp.replace(REPORT_FILE)
    out = write_csv(cards, "valeur")
    print(f"\n{len(cards)} cartes à thème, {fetched} prix demandés, {reused} repris du cache des autres scripts")
    print(f"Relevé : {REPORT_FILE.name} | CSV : {out.relative_to(out.parent.parent)}\n")
    show(args)
    if capped:
        print(f"\nPlafond --max-cards {args.max_cards} atteint : relance pour continuer (prix déjà vus en cache).")
    if server_down:
        print("Erreurs serveur ou réseau : arrêt propre. Réessaie plus tard.")
        sys.exit(3)
    if expiring:
        print("Token bientôt expiré (ou renouvellement refusé) : arrêt propre. "
              "Recopie un cookie neuf dans .env et relance (voir README.md).")
        sys.exit(2)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--show", action="store_true", help="affiche le dernier relevé, sans requête")
    ap.add_argument("--min", type=float, default=MIN_PRICE, help=f"prix moyen minimal affiché (défaut {MIN_PRICE})")
    ap.add_argument("--theme", help="n'affiche qu'un thème (ex. Lieux)")
    ap.add_argument("--rarities", default=VALUE_RARITIES, help=f"raretés relevées, ou affichées avec --show (défaut toutes : {VALUE_RARITIES})")
    ap.add_argument("--max-cards", type=int, default=0, help="nombre max de prix demandés (défaut 0 = illimité)")
    ap.add_argument("--cache-ttl", type=float, default=7 * 24 - 12,
                    help="validité des prix du relevé, en heures (défaut 156 : redemandés au bout de 6,5 jours)")
    ap.add_argument("--fresh-ttl", type=float, default=48,
                    help="âge max des prix repris du cache des autres scripts, en heures (défaut 48)")
    ap.add_argument("--delay", type=float, default=2.0, help="pause minimale entre requêtes en secondes")
    ap.add_argument("--auto-refresh", action="store_true", help="renouvelle le token avant expiration")
    args = ap.parse_args()
    if args.show:
        show(args)
    else:
        survey(args)


if __name__ == "__main__":
    main()
