#!/usr/bin/env python3
"""
WikiMasters : applique la règle « un seul tag par carte » (GUERRE excepté) aux cartes déjà taguées.

Une carte qui a un thème (ou un tag à toi) ET un palier de prix ou un tag "Tri" perd le palier
et le Tri : ton tag reste. Les cas qui demandent un choix de ta part sont seulement listés :
  - plusieurs thèmes ou tags à toi sur la même carte ;
  - un tag "Tri" et un palier sur une carte sans thème (le prochain passage des paliers règle ça).
GUERRE (partie Bataille) n'est jamais touché.

Par défaut en DRY-RUN : rien n'est modifié, un CSV est produit dans exports/.

  python wikimasters_clean.py                      # dry-run, toutes les raretés
  python wikimasters_clean.py --apply --limit 2    # test réel sur 2 cartes
  python wikimasters_clean.py --apply              # nettoyage complet (retraits groupés, 50 cartes par requête)

Voir README.md pour la configuration (.env).
"""
import argparse
import sys

from wikimasters_common import (DEFAULT_TIERS, TAG_DISCARD, TAG_GUERRE, TAG_NO_SALES, ServerError, add_common_args,
                                card_name, connect, tag_ids_of, tier_tag_name, write_csv)

BATCH = 50  # cartes par requête de retrait groupé


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rarities", default="C,PC,R,SR,UR,L", help="raretés lues (défaut toutes : C,PC,R,SR,UR,L)")
    add_common_args(ap)
    args = ap.parse_args()

    wm = connect(args.delay, args.auto_refresh)
    tri = {i for i in (wm.find_tag_id(TAG_DISCARD), wm.find_tag_id(TAG_NO_SALES)) if i}
    prix = {i for i in (wm.find_tag_id(tier_tag_name(float(t))) for t in DEFAULT_TIERS.split(",")) if i}
    guerre = wm.find_tag_id(TAG_GUERRE)
    free = {guerre} if guerre else set()
    managed = tri | prix
    print(f"Mode : {'APPLY' if args.apply else 'DRY-RUN'} | raretés {args.rarities}\n")

    rows, pending = [], []  # pending : [(ligne, [(user_card_id, tag_id)])]
    seen = cleaned = manual = errors = to_clean = 0
    expiring = server_down = False

    def flush():
        """Retire les tags en attente ; repli un par un si le lot est refusé."""
        nonlocal cleaned, errors
        if not pending:
            return
        pairs = [p for _, ps in pending for p in ps]
        try:
            ok, err = wm.remove_tags_bulk(pairs) if len(pairs) > 1 else wm.remove_tag(*pairs[0])
            if not ok and len(pairs) > 1:
                ok, err = True, ""
                for u, t in pairs:
                    ok, err = wm.remove_tag(u, t)
                    if not ok:
                        break
        except ServerError as e:
            ok, err = False, str(e)
        for row, _ in pending:
            row["decision"], row["raison"] = ("clean", row["raison"]) if ok else ("error", err)
        cleaned += len(pending) if ok else 0
        errors += 0 if ok else 1
        pending.clear()

    for rarity in [r.strip() for r in args.rarities.split(",") if r.strip()]:
        if expiring or server_down:
            break
        for item, _pending in wm.collection(rarity):
            if not wm.ensure_token():
                expiring = True
                break
            card = item.get("card") or {}
            ids = tag_ids_of(item) - free
            seen += 1
            own = sorted(ids - managed)  # thèmes et tags à toi
            tris, prixs = sorted(ids & tri), sorted(ids & prix)
            decision, reason, to_remove = "ok", "", []
            if len(own) >= 2:
                decision, reason = "manual", "plusieurs tags : " + ", ".join(wm.tag_label(i) for i in own)
            elif own and (tris or prixs):
                to_remove = [(item["id"], i) for i in tris + prixs]
                decision = "clean"
                reason = f"garde {wm.tag_label(own[0])}, retire " + ", ".join(wm.tag_label(i) for i in tris + prixs)
            elif len(tris) + len(prixs) >= 2:
                decision, reason = "manual", "plusieurs tags : " + ", ".join(wm.tag_label(i) for i in tris + prixs)

            if decision == "ok":
                continue
            row = {"user_card_id": item["id"], "nom": card_name(card), "rarete": card.get("rarity") or rarity,
                   "tags": ", ".join(wm.tag_label(i) for i in sorted(ids)), "decision": decision, "raison": reason}
            rows.append(row)
            manual += decision == "manual"
            to_clean += decision == "clean"
            if decision == "clean" and args.apply:
                if args.limit and cleaned + len(pending) >= args.limit:
                    row["decision"], row["raison"] = "keep", "limite atteinte"
                    continue
                pending.append((row, to_remove))
                if len(pending) >= BATCH:
                    flush()
                    if errors >= 3:
                        sys.exit("3 erreurs de retrait de tags : arrêt. Vérifie les droits sur user_card_tags.")
        if wm.collection_error:
            print(f"Erreur serveur sur la page de collection : {wm.collection_error}")
            server_down = True

    if args.apply:
        flush()
    out = write_csv(rows, "clean")

    for r in rows:
        print(f"[{r['decision']:6}] {r['rarete']:<3} {r['nom']}  ({r['raison']})")
    print(f"\n{seen} cartes analysées : {to_clean} à nettoyer, {manual} à régler à la main.")
    print("Nettoyage : " + (f"{cleaned} carte(s) nettoyée(s)" if args.apply else "dry-run, rien modifié"))
    print(f"CSV : {out.relative_to(out.parent.parent)}")
    if server_down:
        print("Erreurs serveur ou réseau : arrêt propre. Réessaie plus tard.")
        sys.exit(3)
    if expiring:
        print("Token bientôt expiré (ou renouvellement refusé) : arrêt propre. "
              "Recopie un cookie neuf dans .env et relance (voir README.md).")
        sys.exit(2)


if __name__ == "__main__":
    main()
