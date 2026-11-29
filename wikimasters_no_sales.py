#!/usr/bin/env python3
"""
WikiMasters : pose le tag "Tri · jamais vendu" sur les cartes sans aucun tag qui n'ont encore aucune
vente sur le marché pour leur rareté, et le retire dès qu'une vente apparaît.

Une carte qui a un autre tag (thème, tag perso, palier de prix, discard) ne reçoit jamais ce tag, et
le perd si elle l'avait. GUERRE et Animée ne comptent pas. Les autres tags ne sont jamais touchés.

Le tag est informatif : il est posé aussi sur les favoris, les shiny et les
cartes en cours d'échange.

Le passage reprend là où il s'est arrêté : le résultat de chaque carte est gardé dans
no_sales_state.json. Une carte vendue le reste, son prix n'est plus redemandé ; une carte sans vente
est revérifiée après --recheck-days jours, les plus anciennes d'abord.

Par défaut en DRY-RUN : rien n'est modifié, un CSV est produit dans exports/.

  python wikimasters_no_sales.py                           # dry-run, toutes raretés
  python wikimasters_no_sales.py --max-cards 0             # toutes les cartes à vérifier
  python wikimasters_no_sales.py --cache-only              # aucune requête de prix
  python wikimasters_no_sales.py --tag "sans vente"        # autre nom de tag
  python wikimasters_no_sales.py --apply --limit 1         # test réel sur 1 carte

Voir README.md pour la configuration (.env).
"""
import argparse
import json
import sys
import time

from wikimasters_common import (COLOR_NO_SALES, NO_SALES_RARITIES, DATA_DIR, NotFound, ServerError, TAG_NO_SALES,
                                add_common_args, connect, exclusivity, free_tag_ids, has_tag, open_price_cache,
                                sale_status, write_csv)

STATE_FILE = DATA_DIR / "no_sales_state.json"


def load_state():
    """{"card_id:rareté": {"sold": bool, "at": epoch}} : dernier résultat connu de chaque carte."""
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"État {STATE_FILE.name} illisible ({e}), ignoré.")
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
    tmp.replace(STATE_FILE)  # écriture atomique : l'état survit à un arrêt en cours de route


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rarities", default=NO_SALES_RARITIES,
                    help=f"raretés ciblées (défaut {NO_SALES_RARITIES} : une C, PC ou R sans vente part en discard)")
    ap.add_argument("--tag", default=TAG_NO_SALES, help=f"nom du tag (défaut '{TAG_NO_SALES}')")
    ap.add_argument("--max-cards", type=int, default=50,
                    help="nombre max de prix demandés au serveur par exécution (défaut 50, 0 = illimité)")
    ap.add_argument("--recheck-days", type=float, default=7,
                    help="revérifie une carte sans vente après ce nombre de jours (défaut 7)")
    ap.add_argument("--cache-only", action="store_true",
                    help="ne demande aucun prix au serveur : saute les cartes à vérifier absentes du cache")
    add_common_args(ap)
    args = ap.parse_args()

    wm = connect(args.delay, args.auto_refresh)
    tag_id = wm.tag_id(args.tag, create=args.create_tags, color=COLOR_NO_SALES)
    print(f"Tag '{args.tag}' -> {tag_id}")
    free = free_tag_ids(wm)
    rarities = [r.strip() for r in args.rarities.split(",") if r.strip()]
    print(f"Mode : {'APPLY' if args.apply else 'DRY-RUN'} | raretés {args.rarities}\n")

    price_cache = open_price_cache(args.cache_ttl)
    state = load_state()
    cards = wm.owned_cards(rarities)
    print(f"{len(cards)} cartes dans la collection, lecture de leurs tags...")
    tags = wm.card_tags(c["id"] for c in cards)
    # jamais vérifiées d'abord, puis les plus anciennes : un passage interrompu reprend la suite
    cards.sort(key=lambda c: state.get(f"{c['card_id']}:{c['snapshot_rarity']}", {}).get("at", 0))

    rows, changed, errors, fetched, from_cache, known, not_cached, not_reached, added, removed = [], *[0] * 9
    expiring = server_down = False
    server_errors, tag_server_errors, price_errors = 0, 0, 0
    now = time.time()

    for c in cards:
        if not wm.ensure_token():
            expiring = True
            break
        uc_id, card_id, r_code = c["id"], c["card_id"], c["snapshot_rarity"]
        name = c.get("snapshot_title") or card_id
        item = {"tags": tags.get(uc_id, [])}
        tagged = has_tag(item, tag_id, args.tag)
        _, _, blocked = exclusivity(item, tag_id, {tag_id}, free)
        key = f"{card_id}:{r_code}"
        price, sold, price_error, absent, unknown = None, None, None, False, False

        if not blocked:  # une carte déjà dans un autre tag n'a pas besoin de son prix
            entry = state.get(key)
            if entry and (entry.get("sold") or now - entry.get("at", 0) < args.recheck_days * 86400):
                sold = bool(entry.get("sold"))
                known += 1
            else:
                summary = price_cache.get(card_id)
                if summary is not None:
                    from_cache += 1
                elif args.cache_only:
                    not_cached += 1
                    continue
                elif args.max_cards and fetched >= args.max_cards:
                    not_reached += 1
                    continue
                else:
                    fetched += 1
                    try:
                        summary = wm.sales_summary(card_id)
                        price_cache.put(card_id, summary)
                        server_errors = 0
                    except NotFound:
                        absent = True  # 404 : ni vendue ni « jamais vendue » prouvée, réessayée au prochain passage
                    except ServerError as e:
                        price_error = str(e)
                        server_errors += 1
                        price_errors += 1
                if summary is not None:
                    price, sold = sale_status(summary, r_code)
                    if sold is None:
                        unknown = True  # 5 ventes d'autres raretés : une vente plus ancienne reste possible
                    else:
                        state[key] = {"sold": sold, "at": time.time()}
                        if args.apply:
                            save_state(state)

        decision, reason = "keep", ""
        if blocked:
            label = "déjà dans " + ", ".join(wm.tag_label(b) for b in blocked)
            decision, reason = ("untag", label) if tagged else ("skip", label)
        elif price_error:
            # une erreur serveur n'est pas « aucune vente » : le tag n'est ni posé ni retiré
            decision, reason = "error", f"erreur prix ({price_error})"
        elif absent:
            decision, reason = "skip", "absente du marché (404)"
        elif unknown:
            # ni posé ni retiré : le site ne montre que les 5 dernières ventes, toutes d'une autre rareté
            decision, reason = "skip", "indéterminée (5 ventes d'autres raretés)"
        elif sold:
            why = f"prix moyen {price}" if price is not None else "déjà vendue"
            decision, reason = ("untag", f"vendue depuis ({why})") if tagged else ("keep", why)
        elif tagged:
            decision, reason = "skip", "déjà tagué"
        else:
            decision, reason = "tag", "aucune vente"

        if decision in ("tag", "untag") and args.apply:
            if args.limit and changed >= args.limit:
                decision, reason = "keep", "limite atteinte"
            else:
                try:
                    ok, err = (wm.add_tag(uc_id, tag_id) if decision == "tag"
                               else wm.remove_tag(uc_id, tag_id))
                except ServerError as e:
                    tag_server_errors += 1
                    decision, reason = "error", f"erreur tag ({e})"
                else:
                    if ok:
                        changed += 1
                        tag_server_errors = 0
                        if decision == "tag":
                            added += 1
                        else:
                            removed += 1
                    else:
                        errors += 1
                        decision, reason = "error", err

        rows.append({
            "user_card_id": uc_id, "card_id": card_id, "nom": name,
            "rarete": r_code, "shiny": bool(c.get("is_shiny")), "favori": bool(c.get("starred")),
            "exemplaires": c.get("count", 1), "prix_moyen": price,
            "decision": decision, "raison": reason,
        })
        print(f"[{decision:5}] {r_code:<3} {str(price):>7}  {name}  ({reason})")

        if errors >= 3:
            sys.exit("3 erreurs de modification de tag : arrêt. Vérifie les droits sur user_card_tags.")
        if server_errors >= 3 or tag_server_errors >= 3:
            server_down = True
            break

    out = write_csv(rows, "no_sales")

    n_tag = sum(r["decision"] == "tag" for r in rows)
    n_untag = sum(r["decision"] == "untag" for r in rows)
    n_blocked = sum(r["raison"].startswith("déjà dans") for r in rows)
    print(f"\n{len(rows)} cartes traitées sur {len(cards)} : {fetched} prix demandés, {from_cache} lus depuis le cache, "
          f"{known} déjà connues, {n_blocked} dans un autre tag (aucun prix demandé)")
    n_unknown = sum(r["raison"].startswith("indéterminée") for r in rows)
    if n_unknown:
        print(f"{n_unknown} carte(s) indéterminée(s), ni taguées ni détaguées : 5 ventes récentes, toutes d'une autre rareté")
    if not_cached:
        print(f"{not_cached} cartes sautées car absentes du cache (--cache-only)")
    if not_reached:
        print(f"Plafond --max-cards {args.max_cards} atteint : {not_reached} cartes à vérifier au prochain passage.")
    print(f"{n_tag} à taguer '{args.tag}', {n_untag} à détaguer"
          + (f" ; {added} tags posés, {removed} retirés" if args.apply else " (dry-run, rien modifié)"))
    print(f"CSV : {out.relative_to(out.parent.parent)}")
    if price_errors:
        print(f"{price_errors} carte(s) en erreur prix (5xx/délai), non modifiées.")
    if server_down:
        print("Erreurs serveur ou réseau (5xx/délai dépassé) : arrêt propre, le prochain passage reprend la suite.")
        sys.exit(3)
    if expiring:
        print("Token bientôt expiré (ou renouvellement refusé) : arrêt propre. "
              "Recopie un cookie neuf dans .env et relance (voir README.md).")
        sys.exit(2)


if __name__ == "__main__":
    main()
