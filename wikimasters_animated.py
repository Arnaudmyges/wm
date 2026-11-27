#!/usr/bin/env python3
"""
WikiMasters : pose le tag "Animée" sur les cartes dont l'image est un GIF animé (ces cartes se vendent
souvent plus cher), toutes raretés confondues, et le retire d'une carte qui ne l'est plus.

"Animée" se superpose aux autres tags, comme GUERRE : il ne compte pas dans la règle du tag unique,
ne bloque ni thème, ni palier, ni Tri, et aucun autre script n'y touche. Il est géré par ce script
seul : un "Animée" posé à la main sur une carte qui n'a pas de GIF animé est retiré.

Comment c'est repéré : Supabase donne en quelques requêtes les cartes de la collection dont l'image est
un .gif (environ 0,7 % des cartes). Un .gif n'est pas forcément animé (logos, cartes géographiques) :
chaque GIF est téléchargé une fois chez Wikimedia pour compter ses images, et le résultat est gardé
dans anim_cache.json. Les cartes vidéo (.webm, .ogv) ne s'affichent qu'en image fixe dans le jeu :
elles ne sont pas taguées.

La surveillance (wikimasters_watch.py) fait ce passage à chaque lancement.
Par défaut en DRY-RUN : rien n'est modifié.

  python wikimasters_animated.py                         # dry-run
  python wikimasters_animated.py --apply --create-tags   # premier passage : crée le tag "Animée"
  python wikimasters_animated.py --apply

Voir README.md pour la configuration (.env).
"""
import argparse
import sys

from wikimasters_common import (COLOR_ANIMATED, TAG_ANIMATED, AnimCache, ServerError, add_common_args, connect,
                                write_csv)


def sync_animated(wm, apply, create_tag=False, limit=0, rows=None):
    """Met le tag Animée en accord avec les images de la collection.

    Renvoie (posés, retirés, indéterminés, erreur, écrit) : posés et retirés sont des listes de (nom, rareté),
    indéterminés le nombre de GIF qu'on n'a pas pu lire (repris au passage suivant), erreur le message
    d'une écriture refusée ou None, écrit vaut False en simulation. Sans le tag dans le jeu (et sans
    create_tag), rien n'est écrit."""
    tag_id = wm.tag_id(TAG_ANIMATED, create=True, color=COLOR_ANIMATED) if create_tag \
        else wm.find_tag_id(TAG_ANIMATED)
    if not tag_id:
        print(f"Tag '{TAG_ANIMATED}' introuvable : simulation seulement (crée-le avec --create-tags).")
        apply = False
    owned = wm.owned_gif_cards()
    tagged = wm.cards_with_tag(tag_id) if tag_id else set()
    cache = AnimCache()
    print(f"{len(owned)} carte(s) à GIF dans la collection, {len(tagged)} déjà taguée(s) {TAG_ANIMATED}.")

    to_add, to_remove, unknown, seen = [], [], 0, set()
    for c in owned:
        info = c.get("cards") or {}
        uc_id, name, rarity = c["id"], c.get("snapshot_title") or c["card_id"], c.get("snapshot_rarity") or "?"
        seen.add(uc_id)
        anim = False if info.get("hide_image") else cache.animated(info.get("image_url"))
        if anim is None:
            unknown += 1
            decision = "indéterminée"
        elif anim and uc_id not in tagged:
            to_add.append((uc_id, name, rarity))
            decision = "tag"
        elif not anim and uc_id in tagged:
            to_remove.append((uc_id, name, rarity))
            decision = "retrait"
        else:
            decision = "déjà taguée" if anim else "fixe"
        if rows is not None:
            rows.append({"user_card_id": uc_id, "nom": name, "rarete": rarity, "image": info.get("image_url"),
                         "animee": "" if anim is None else int(bool(anim)), "decision": decision})
    # tagué mais plus de GIF (image changée) ou carte plus possédée : le tag n'a plus lieu d'être
    for uc_id in sorted(tagged - seen):
        to_remove.append((uc_id, uc_id, "?"))
        if rows is not None:
            rows.append({"user_card_id": uc_id, "nom": "", "rarete": "", "image": "", "animee": 0,
                         "decision": "retrait (plus de GIF)"})
    if cache.fetched:
        print(f"{cache.fetched} GIF téléchargé(s) chez Wikimedia, les autres étaient en cache.")

    if limit:
        to_add, to_remove = to_add[:limit], to_remove[:max(0, limit - len(to_add))]
    err = None
    if apply and to_add:
        try:
            ok, err = wm.add_tags_bulk([(u, tag_id) for u, _n, _r in to_add]) if len(to_add) > 1 else (False, "")
            if not ok:  # une seule carte, ou lot refusé : un par un
                err = None
                for u, _n, _r in to_add:
                    ok1, err1 = wm.add_tag(u, tag_id)
                    if not ok1:
                        err = err1
                        break
        except ServerError as e:
            err = str(e)
        if err:
            to_add = []
    if apply and to_remove and not err:
        try:
            pairs = [(u, tag_id) for u, _n, _r in to_remove]
            ok, msg = wm.remove_tags_bulk(pairs) if len(pairs) > 1 else wm.remove_tag(*pairs[0])
            err = None if ok else msg
        except ServerError as e:
            err = str(e)
        if err:
            to_remove = []

    for _u, name, rarity in to_add:
        print(f"[tag  ] {rarity:<3} {name}  ({TAG_ANIMATED})")
    for _u, name, rarity in to_remove:
        print(f"[retir] {rarity:<3} {name}  (n'est plus animée)")
    if unknown:
        print(f"{unknown} GIF non lu(s) : repris au prochain passage.")
    if err:
        print(f"Erreur d'écriture du tag {TAG_ANIMATED} : {err}")
    return [(n, r) for _u, n, r in to_add], [(n, r) for _u, n, r in to_remove], unknown, err, apply


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(ap)
    args = ap.parse_args()
    wm = connect(args.delay, args.auto_refresh)
    print(f"Mode : {'APPLY' if args.apply else 'DRY-RUN'}\n")
    rows = []
    added, removed, _unknown, err, written = sync_animated(wm, args.apply, args.create_tags, args.limit, rows)
    out = write_csv(rows, "animated")
    print(f"\n{'Écrit' if written else 'Simulation'} : {len(added)} tag(s) {TAG_ANIMATED} posé(s), "
          f"{len(removed)} retiré(s)" + ("" if written else " (dry-run, rien modifié)"))
    print(f"CSV : {out.relative_to(out.parent.parent)}")
    if err:
        sys.exit(3)


if __name__ == "__main__":
    main()
