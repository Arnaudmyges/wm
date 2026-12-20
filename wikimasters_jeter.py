#!/usr/bin/env python3
"""
WikiMasters : discarde sur le site les cartes taguées "Tri · discard", par défaut les C seulement.

Le site n'arrive plus à afficher "Tri · discard" filtré sur les C (« La recherche a pris trop de temps ») :
trop de communes. Ce script fait le même discard que le bouton du site, carte par carte, sans passer
par cet affichage. LE DISCARD EST SANS RETOUR.

Une carte n'est jamais discardée si elle est en favori, shiny, en cours d'échange, ou si elle porte un
autre tag que "Tri · discard" (GUERRE, Animée, thème, tag à toi...) : elle est seulement listée.

Par défaut en DRY-RUN : rien n'est discardé, un CSV liste les cartes et la durée prévue.

  python wikimasters_jeter.py                                # dry-run, C seulement
  python wikimasters_jeter.py --apply --limit 1              # vrai test sur une seule carte
  python wikimasters_jeter.py --apply --yes --auto-refresh   # tout discarder (environ 40 h pour 23 000 cartes)
  python wikimasters_jeter.py --rarities C,PC                # autres raretés

Une requête par carte, au plafond commun de requêtes par minute : relancer après un arrêt reprend la
suite, les cartes déjà discardées ne sont plus dans la collection.

Voir README.md pour la configuration (.env).
"""
import argparse
import sys
from collections import Counter

from wikimasters_common import (DATA_DIR, NotFound, PriceCache, ServerError, TAG_DISCARD, connect, max_calls_per_min,
                                write_csv)

DEFAULT_RARITIES = "C"
PRICE_TTL_HOURS = 48  # prix lus dans le cache des autres scripts, pour le rapport seulement


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rarities", default=DEFAULT_RARITIES, help=f"raretés discardées (défaut {DEFAULT_RARITIES})")
    ap.add_argument("--tag", default=TAG_DISCARD, help=f"tag des cartes à discarder (défaut '{TAG_DISCARD}')")
    ap.add_argument("--apply", action="store_true", help="discarde réellement (sinon dry-run)")
    ap.add_argument("--limit", type=int, default=0, help="nombre max de cartes discardées (0 = toutes)")
    ap.add_argument("--yes", action="store_true", help="exigé avec --apply sans --limit : confirme le discard de tout")
    ap.add_argument("--delay", type=float, default=2.0,
                    help=f"pause minimale entre requêtes en secondes (défaut 2) ; de toute façon, "
                         f"{max_calls_per_min():g} requêtes par minute au plus, tous scripts confondus")
    ap.add_argument("--auto-refresh", action="store_true",
                    help="renouvelle le token avant expiration (cookie d'une session réservée au script)")
    args = ap.parse_args()
    if args.apply and not args.limit and not args.yes:
        sys.exit("--apply sans --limit discarde toutes les cartes, sans retour possible : "
                 "ajoute --yes pour confirmer, ou teste d'abord avec --limit 1.")
    rarities = [r.strip().upper() for r in args.rarities.split(",") if r.strip()]

    wm = connect(args.delay, args.auto_refresh)
    tag_id = wm.find_tag_id(args.tag)
    if not tag_id:
        sys.exit(f"Tag '{args.tag}' introuvable : rien à discarder.")
    print(f"Mode : {'APPLY' if args.apply else 'DRY-RUN'} | raretés {','.join(rarities)} | tag {args.tag}\n")

    # 3 lectures groupées au lieu d'une requête par carte : cartes du tag, collection, autres tags
    tagged = wm.cards_with_tag(tag_id)
    owned = [c for c in wm.owned_cards(rarities) if c["id"] in tagged]
    others = {}
    for uc_id, tid in wm.tag_rows([t["id"] for t in wm._tags if t["id"] != tag_id]):
        others.setdefault(uc_id, []).append(tid)
    pending = wm.pending_trades()
    prices = PriceCache(DATA_DIR / "price_cache.json", ttl=PRICE_TTL_HOURS * 3600)

    rows, todo = [], []
    for c in owned:
        rarity = c.get("snapshot_rarity") or "?"
        summary = prices.get(c["card_id"]) or {}
        row = {
            "user_card_id": c["id"], "card_id": c["card_id"], "nom": c.get("snapshot_title") or c["card_id"],
            "rarete": rarity, "exemplaires": c.get("count", 1),
            "prix_moyen": (summary.get(rarity) or {}).get("average"),
            "decision": "discard", "raison": "", "reponse": "",
        }
        if c.get("starred"):
            row["decision"], row["raison"] = "skip", "favori"
        elif c.get("is_shiny"):
            row["decision"], row["raison"] = "skip", "shiny"
        elif c["id"] in pending or c["card_id"] in pending:
            row["decision"], row["raison"] = "skip", "échange en cours"
        elif c["id"] in others:
            row["decision"] = "skip"
            row["raison"] = "autre tag : " + ", ".join(sorted(wm.tag_label(t) for t in others[c["id"]]))
        else:
            todo.append(row)
        rows.append(row)

    copies = sum(r["exemplaires"] for r in todo)
    hours = len(todo) / max_calls_per_min() / 60
    print(f"{len(owned)} carte(s) {','.join(rarities)} taguées {args.tag} : {len(todo)} à discarder "
          f"({copies} exemplaire(s)), environ {hours:.1f} h à {max_calls_per_min():g} requêtes par minute.")
    for reason, n in Counter(r["raison"] for r in rows if r["decision"] == "skip").most_common():
        print(f"  gardées : {n} ({reason})")

    done = absent = errors = in_row = 0
    stop = ""
    try:
        for row in todo if args.apply else []:
            if args.limit and done >= args.limit:
                break
            if not wm.ensure_token():
                stop = "token"
                break
            try:
                ok, answer = wm.discard_card(row["user_card_id"])
            except NotFound:
                ok, answer = None, "plus dans la collection"
            except ServerError as e:
                ok, answer = False, str(e)
            row["reponse"] = answer
            if ok:
                done += 1
                in_row = 0
                print(f"[discard] {row['rarete']:<3} {str(row['prix_moyen']):>5}  {row['nom']}  -> {answer[:120]}")
            elif ok is None:
                row["decision"], row["raison"] = "absente", answer
                absent += 1
            else:
                row["decision"], row["raison"] = "error", answer
                errors += 1
                in_row += 1
                print(f"[error  ] {row['rarete']:<3} {row['nom']}  ({answer})")
                if in_row >= 3:
                    stop = "erreurs"
                    break
    except KeyboardInterrupt:
        stop = "interruption"
    finally:
        if args.apply:
            # une carte pas encore traitée n'est pas discardée : le CSV dit exactement ce qui l'a été
            for r in todo[done + absent + errors:]:
                r["decision"], r["raison"] = "keep", "pas traitée"
        out = write_csv(rows, "jeter")

    if args.apply:
        print(f"\n{done} carte(s) discardée(s), {absent} déjà absente(s), {errors} erreur(s).")
    else:
        print("\nDry-run : rien discardé. Test réel : --apply --limit 1 ; tout : --apply --yes --auto-refresh.")
    print(f"CSV : {out.relative_to(out.parent.parent)}")
    if stop == "erreurs":
        print("3 erreurs de suite : arrêt. Regarde la colonne « reponse » du CSV avant de relancer.")
        sys.exit(3)
    if stop == "token":
        print("Token bientôt expiré (ou renouvellement refusé) : arrêt propre. Relance avec --auto-refresh.")
        sys.exit(2)
    if stop == "interruption":
        print("Interrompu : relance pour reprendre, les cartes discardées ne sont plus dans la collection.")
        sys.exit(130)


if __name__ == "__main__":
    main()
