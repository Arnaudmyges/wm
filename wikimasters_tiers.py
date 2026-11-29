#!/usr/bin/env python3
"""
WikiMasters : pose un tag de palier de prix sur les cartes dont le prix moyen
du marché atteint un seuil (par défaut 75, 150, 300, 600, 2400, 4800). Seul le palier
le plus haut atteint est gardé : une carte à 200 reçoit "150+", et un ancien tag
de palier ("75+") est retiré quand la carte change de palier, de même qu'un tag "Tri"
périmé (la carte a maintenant un prix).
Un seul tag par carte (GUERRE et Animée exceptés) : une carte déjà dans un autre tag (thème, tag perso)
est ignorée, ses tags ne sont jamais touchés.

Par défaut en DRY-RUN : rien n'est modifié, un CSV est produit dans exports/.

  python wikimasters_tiers.py                                      # dry-run, toutes raretés, paliers 75 à 4800
  python wikimasters_tiers.py --rarities R                         # rares seulement
  python wikimasters_tiers.py --rarities R --tiers 50,100,500      # autres paliers
  python wikimasters_tiers.py --rarities R --tag-format "val{seuil}"  # tags "val75", "val150"... (défaut "Prix {seuil:0>4}+")
  python wikimasters_tiers.py --cache-only                         # prix du cache seulement, aucune requête de prix
  python wikimasters_tiers.py --rarities R --apply --limit 1       # test réel sur 1 carte

Voir README.md pour la configuration (.env).
"""
import argparse
import sys

from wikimasters_common import (ALL_RARITIES, DEFAULT_TIERS, ServerError, TAG_DISCARD, TAG_NO_SALES, TIER_COLORS,
                                TIER_TAG_FORMAT, add_common_args, card_name, connect, exclusivity, free_tag_ids,
                                open_price_cache, tag_ids_of, tier_tag_name, write_csv)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rarities", default=ALL_RARITIES, help=f"raretés ciblées (défaut toutes : {ALL_RARITIES})")
    ap.add_argument("--tiers", default=DEFAULT_TIERS,
                    help="paliers de prix (défaut 75,150,300,600,2400,4800)")
    ap.add_argument("--max-price", type=float, default=10000,
                    help="au-delà de ce prix moyen, la carte est ignorée comme aberrante (défaut 10000, 0 = pas de plafond)")
    ap.add_argument("--tag-format", default=TIER_TAG_FORMAT,
                    help=f"nom du tag pour un palier, {{seuil}} remplacé par sa valeur (défaut '{TIER_TAG_FORMAT}')")
    ap.add_argument("--max-cards", type=int, default=50,
                    help="nombre max de cartes dont le prix est demandé au serveur par exécution ; "
                         "les cartes servies par le cache ne comptent pas (défaut 50, 0 = illimité)")
    ap.add_argument("--cache-only", action="store_true",
                    help="ne demande aucun prix au serveur : saute les cartes absentes du cache")
    add_common_args(ap)
    args = ap.parse_args()

    tiers = sorted({float(t) for t in args.tiers.split(",") if t.strip()}, reverse=True)
    if not tiers:
        sys.exit("--tiers vide.")

    wm = connect(args.delay, args.auto_refresh)

    # {seuil: (nom, id)}, du plus haut au plus bas
    tier_tags = {}
    for rank, t in enumerate(sorted(tiers)):
        name = tier_tag_name(t, args.tag_format)
        tier_tags[t] = (name, wm.tag_id(name, create=args.create_tags, color=TIER_COLORS[rank % len(TIER_COLORS)]))
    for t in tiers:
        print(f"Palier >= {t:g} -> tag '{tier_tags[t][0]}' ({tier_tags[t][1]})")
    print(f"Mode : {'APPLY' if args.apply else 'DRY-RUN'} | raretés {args.rarities}\n")

    # tags remplaçables : les paliers et les Tri (périmés dès que la carte atteint un palier)
    managed = {i for _n, i in tier_tags.values()}
    tier_ids = set(managed)
    for name in (TAG_DISCARD, TAG_NO_SALES):
        found = wm.find_tag_id(name)
        if found:
            managed.add(found)
    free = free_tag_ids(wm)

    price_cache = open_price_cache(args.cache_ttl)
    rows, tagged, errors, fetched, from_cache, not_cached, removed, no_request = [], 0, 0, 0, 0, 0, 0, 0
    capped = expiring = server_down = False
    server_errors, tag_server_errors, price_errors = 0, 0, 0

    for rarity in [r.strip() for r in args.rarities.split(",") if r.strip()]:
        if capped or expiring or server_down:
            break
        for item, _pending in wm.collection(rarity):
            if not wm.ensure_token():
                expiring = True
                break
            card = item.get("card") or {}
            card_id = item.get("card_id") or card.get("id")
            uc_id = item["id"]
            r_code = card.get("rarity") or rarity

            # carte déjà dans un tag qui n'est ni un palier ni un Tri (thème, tag perso) : jamais de palier,
            # inutile de demander son prix
            _, _, blocked = exclusivity(item, None, managed, free)
            if blocked:
                price = ((price_cache.get(card_id) or {}).get(r_code) or {}).get("average")
                no_request += 1
                reason = "déjà dans " + ", ".join(wm.tag_label(b) for b in blocked)
                rows.append({
                    "user_card_id": uc_id, "card_id": card_id, "nom": card_name(card),
                    "rarete": r_code, "shiny": bool(item.get("is_shiny")),
                    "exemplaires": item.get("count", 1), "prix_moyen": price,
                    "palier": "", "decision": "skip", "raison": reason,
                })
                print(f"[skip ] {r_code:<3} {str(price):>7}  {card_name(card)}  ({reason})")
                continue

            summary, price_error = price_cache.get(card_id), None
            if summary is None and args.cache_only:
                not_cached += 1
                continue
            if summary is None:
                if args.max_cards and fetched >= args.max_cards:
                    capped = True
                    break
                try:
                    summary = wm.sales_summary(card_id)
                    price_cache.put(card_id, summary)
                    server_errors = 0
                except ServerError as e:
                    summary, price_error = {}, str(e)
                    server_errors += 1
                    price_errors += 1
                fetched += 1
            else:
                from_cache += 1
            price = (summary.get(r_code) or {}).get("average")

            tier = next((t for t in tiers if price is not None and price >= t), None)
            tag_name, tag_id = tier_tags[tier] if tier is not None else ("", None)
            need_add, stale = False, []

            decision, reason = "keep", ""
            if price_error:
                decision, reason = "error", f"erreur prix ({price_error})"
            elif price is None:
                reason = "aucune vente"
            elif args.max_price and price > args.max_price:
                # moyenne faussée par une vente aberrante : pas de palier
                decision, reason = "skip", f"prix aberrant ({price} > {args.max_price:g})"
            elif tier is None:
                reason = f"{price} < {tiers[-1]:g}"
                # prix tombé sous le premier palier : l'ancien palier est faux. Le discard l'a déjà remplacé,
                # sauf pour une carte qu'il ne tague pas (favori, shiny, échange en cours) : on le retire
                old = sorted(tier_ids & tag_ids_of(item))
                if old:
                    stale = [(wm.tag_label(i), i) for i in old]
                    decision = "untag"
                    reason += f", retire {', '.join(n for n, _ in stale)}"
            else:
                need_add, stale_ids, blocked = exclusivity(item, tag_id, managed, free)
                # anciens paliers et tags Tri de la carte, retirés pour ne garder que le bon
                stale = [(wm.tag_label(i), i) for i in stale_ids]
                if blocked:
                    decision, reason = "skip", "déjà dans " + ", ".join(wm.tag_label(b) for b in blocked)
                elif not need_add and not stale:
                    decision, reason = "skip", f"déjà tagué {tag_name}"
                else:
                    decision, reason = "tag", f"{price} >= {tier:g} -> {tag_name}"
                    if stale:
                        reason += f", retire {', '.join(n for n, _ in stale)}"

            if decision in ("tag", "untag") and args.apply:
                if args.limit and tagged >= args.limit:
                    decision, reason = "keep", "limite atteinte"
                else:
                    try:
                        # pose avant retrait : en cas d'échec, la carte garde au moins un palier
                        ok, err = wm.add_tag(uc_id, tag_id) if need_add else (True, "")
                        for _n, stale_id in stale if ok else []:
                            ok, err = wm.remove_tag(uc_id, stale_id)
                            if not ok:
                                break
                            removed += 1
                    except ServerError as e:
                        tag_server_errors += 1
                        decision, reason = "error", f"erreur tag ({e})"
                    else:
                        if ok:
                            tagged += 1
                            tag_server_errors = 0
                        else:
                            errors += 1
                            decision, reason = "error", err

            name = card_name(card)
            rows.append({
                "user_card_id": uc_id, "card_id": card_id, "nom": name,
                "rarete": r_code, "shiny": bool(item.get("is_shiny")),
                "exemplaires": item.get("count", 1), "prix_moyen": price,
                "palier": tag_name, "decision": decision, "raison": reason,
            })
            print(f"[{decision:5}] {r_code:<3} {str(price):>7}  {name}  ({reason})")

            if errors >= 3:
                sys.exit("3 erreurs de modification de tag : arrêt. Vérifie les droits sur user_card_tags.")
            if server_errors >= 3 or tag_server_errors >= 3:
                server_down = True
                break
        if wm.collection_error:
            print(f"Erreur serveur sur la page de collection : {wm.collection_error}")
            server_down = True

    out = write_csv(rows, "tiers")

    n_tag = sum(r["decision"] in ("tag", "untag") for r in rows)
    print(f"\n{len(rows)} cartes analysées, {fetched} articles interrogés, {from_cache} prix lus depuis le cache, "
          f"{no_request} carte(s) déjà dans un thème ou un tag perso, sans demander leur prix")
    if args.cache_only:
        print(f"{not_cached} cartes sautées car absentes du cache (--cache-only)")
    if capped:
        print(f"Plafond --max-cards {args.max_cards} atteint : relance plus tard pour analyser la suite.")
    print(f"{n_tag} à taguer" + (f", {tagged} cartes mises à jour, {removed} anciens paliers retirés"
                                 if args.apply else " (dry-run, rien modifié)"))
    print(f"CSV : {out.relative_to(out.parent.parent)}")
    if price_errors:
        print(f"{price_errors} carte(s) en erreur prix (5xx/404/délai), non taguées.")
    if server_down:
        print("Erreurs serveur ou réseau (5xx/404/délai dépassé) : arrêt propre. Réessaie plus tard.")
        sys.exit(3)
    if expiring:
        print("Token bientôt expiré (ou renouvellement refusé) : arrêt propre. "
              "Recopie un cookie neuf dans .env et relance (voir README.md).")
        sys.exit(2)


if __name__ == "__main__":
    main()
