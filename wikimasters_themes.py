#!/usr/bin/env python3
"""
WikiMasters : classe les cartes dans les tags de thème (Personnalités, Lieux, Médias et
fiction, Transports, Informatique, Savoirs, Jeux) d'après la description Wikipédia de la carte (champ category).
Les règles sont dans themes.json : on les modifie sans toucher au code.

Ce script ne s'occupe par défaut que des raretés SR, UR et L : les C, PC et R ne sont triées que par
toi. Il ne pose un thème que sur une carte sans tag à toi : ce que tu as posé à la main n'est jamais
modifié ni retiré. Un seul tag par carte (GUERRE, partie Bataille, et Animée exceptés) : une carte a au plus
un thème, une carte déjà dans un tag perso est ignorée, et le thème gagne sur les tags posés par les
scripts de prix : un palier ("Prix 0075+"...) ou un "Tri" (discard, jamais vendu) est remplacé par le
thème. Une carte qu'aucune règle ne reconnaît reste sans thème.

Par défaut en DRY-RUN : rien n'est modifié, un CSV est produit dans exports/. Le rapport compare
aussi les règles à tes cartes déjà triées à la main : pour chaque thème, combien de tes cartes les
règles retrouvent, et lesquelles elles ratent. C'est la mesure à regarder avant --apply.

  python wikimasters_themes.py                          # dry-run, raretés SR, UR et L
  python wikimasters_themes.py --rarities SR            # seulement certaines raretés
  python wikimasters_themes.py --apply --limit 2        # test réel sur 2 cartes
  python wikimasters_themes.py --apply --batch 100      # écriture groupée (à tester d'abord avec --limit 2)

Lecture : 50 cartes par page, à 5 requêtes par minute au plus (environ 3 min pour les 14 pages SR, UR, L).

Voir README.md pour la configuration (.env).
"""
import argparse
import collections
import json
import re
import sys
from pathlib import Path

from wikimasters_common import (BASE_DIR, DEFAULT_TIERS, HIGH_RARITIES, TAG_DISCARD, TAG_NO_SALES, ServerError,
                                add_common_args, card_name, connect, exclusivity, free_tag_ids, has_tag, tag_ids_of,
                                tier_tag_name, write_csv)

THEMES_FILE = BASE_DIR / "themes.json"
THEME_COLOR = "#818cf8"  # couleur des thèmes créés par --create-tags
CATEGORY_KEYS = ("category", "title", "exclude")


def load_rules(path=THEMES_FILE):
    """{thème: {category: [regex], title: [regex], exclude: [regex]}} depuis themes.json."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    rules = {}
    for theme, spec in raw.items():
        if theme.startswith("_"):  # commentaires du fichier
            continue
        rules[theme] = {k: [re.compile(p, re.IGNORECASE) for p in spec.get(k, [])] for k in CATEGORY_KEYS}
    return rules


def classify(category, title, rules):
    """Thèmes proposés pour une carte, d'après sa description et son titre."""
    cat, tit = (category or "").strip(), (title or "").strip()
    found = []
    for theme, r in rules.items():
        if any(x.search(cat) for x in r["exclude"]):
            continue
        if any(x.search(cat) for x in r["category"]) or any(x.search(tit) for x in r["title"]):
            found.append(theme)
    return found


def prefix(category, n=2):
    """Premiers mots d'une description, pour repérer ce que les règles ne couvrent pas encore."""
    words = re.findall(r"[\w'’-]+", (category or "").lower())
    return " ".join(words[:n]) or "(sans description)"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rarities", default=HIGH_RARITIES, help=f"raretés traitées (défaut {HIGH_RARITIES})")
    ap.add_argument("--rules", default=str(THEMES_FILE), help="fichier de règles (défaut themes.json)")
    ap.add_argument("--batch", type=int, default=1,
                    help="nombre de tags envoyés par requête (défaut 1 ; 100 = écriture groupée, "
                         "à tester d'abord avec --limit 2)")
    ap.add_argument("--show-misses", type=int, default=6,
                    help="nombre de cartes ratées affichées par thème dans le rapport (défaut 6)")
    add_common_args(ap)
    args = ap.parse_args()

    rules = load_rules(args.rules)
    themes = list(rules)
    wm = connect(args.delay, args.auto_refresh)
    tag_ids = {t: wm.tag_id(t, create=args.create_tags, color=THEME_COLOR) for t in themes}
    print(f"Thèmes : {', '.join(f'{t} ({tag_ids[t][:8]}…)' for t in themes)}")
    # paliers de prix et Tri : remplacés par le thème (le thème gagne) ; GUERRE et Animée : seuls tags qui
    # peuvent se superposer
    names = [tier_tag_name(float(t)) for t in DEFAULT_TIERS.split(",")] + [TAG_DISCARD, TAG_NO_SALES]
    managed = {i for i in (wm.find_tag_id(n) for n in names) if i}
    free = free_tag_ids(wm)
    print(f"Mode : {'APPLY' if args.apply else 'DRY-RUN'} | raretés {args.rarities}\n")

    rows, pending = [], []  # pending : [(user_card_id, tag_id, ligne du rapport, ids de paliers à retirer)]
    calib = {t: {"n": 0, "found": 0, "missed": []} for t in themes}
    proposed = collections.Counter()
    unmatched = collections.Counter()
    seen = themed = tagged = errors = blocked_n = ambiguous = replaced = 0
    both = []  # cartes déjà classées par toi qui ont aussi un palier ou un Tri : à régler avec wikimasters_clean.py
    expiring = server_down = False

    def flush():
        """Écrit les tags en attente ; True si tout est passé, False en cas d'erreur d'écriture."""
        nonlocal tagged, errors
        if not pending:
            return True
        ok, err = True, ""
        try:
            if len(pending) > 1:
                ok, err = wm.add_tags_bulk([(u, t) for u, t, _, _ in pending])
            if len(pending) == 1 or not ok:  # lot refusé : repli un par un
                ok, err = True, ""
                for u, t, _, _ in pending:
                    ok1, err1 = wm.add_tag(u, t)
                    if not ok1:
                        ok, err = False, err1
                        break
            # le thème est posé : les paliers de prix de ces cartes sont retirés (une seule requête)
            old = [(u, i) for u, _, _, ids in pending for i in ids]
            if ok and old:
                ok, err = wm.remove_tags_bulk(old) if len(old) > 1 else wm.remove_tag(*old[0])
        except ServerError as e:
            ok, err = False, str(e)
        for _u, _t, row, _ids in pending:
            if ok:
                row["decision"] = "tag"
            else:
                row["decision"], row["raison"] = "error", err
        tagged += len(pending) if ok else 0
        errors += 0 if ok else 1
        pending.clear()
        return ok

    for rarity in [r.strip() for r in args.rarities.split(",") if r.strip()]:
        if expiring or server_down:
            break
        for item, _pending in wm.collection(rarity):
            if not wm.ensure_token():
                expiring = True
                break
            card = item.get("card") or {}
            category, title = card.get("category"), card.get("wikipedia_title")
            current = [t for t in themes if has_tag(item, tag_ids[t], t)]
            predicted = classify(category, title, rules)
            seen += 1

            if current:  # déjà classée (à la main ou par un passage précédent) : on mesure, on ne touche pas
                themed += 1
                for t in current:
                    calib[t]["n"] += 1
                    if t in predicted:
                        calib[t]["found"] += 1
                    else:
                        calib[t]["missed"].append((card_name(card), category or ""))
                decision, reason, todo = "keep", "déjà classée : " + ", ".join(current), []
                if len(tag_ids_of(item) - free) > len(current):
                    both.append(card_name(card))
            else:
                todo, remove_ids = predicted[:1], []  # un seul thème par carte : le premier de themes.json
                ambiguous += len(predicted) > 1
                if todo:
                    _, remove_ids, blockers = exclusivity(item, tag_ids[todo[0]], managed, free)
                    if blockers:  # déjà dans un tag perso : on n'y touche pas
                        blocked_n += 1
                        decision, reason, todo = "skip", "déjà dans " + ", ".join(wm.tag_label(b) for b in blockers), []
                    else:
                        old = ", ".join(wm.tag_label(i) for i in remove_ids)
                        decision, reason = "tag", todo[0] + (f" (remplace {old})" if remove_ids else "")
                        replaced += bool(remove_ids)
                        proposed.update(todo)
                else:
                    decision, reason = "none", "aucune règle"
                    unmatched[prefix(category)] += 1

            row = {"user_card_id": item["id"], "nom": card_name(card), "rarete": card.get("rarity") or rarity,
                   "description": category or "", "themes_actuels": ", ".join(current),
                   "themes_proposes": ", ".join(predicted), "decision": decision, "raison": reason}
            rows.append(row)

            if args.apply and todo:
                if args.limit and tagged + len(pending) >= args.limit:
                    row["decision"], row["raison"] = "keep", "limite atteinte"
                    continue
                pending.extend((item["id"], tag_ids[t], row, remove_ids) for t in todo)
                if len(pending) >= max(1, args.batch):
                    if not flush() and errors >= 3:
                        sys.exit("3 erreurs d'écriture de tags : arrêt. Vérifie les droits sur user_card_tags.")
        if wm.collection_error:
            print(f"Erreur serveur sur la page de collection : {wm.collection_error}")
            server_down = True

    if args.apply:
        flush()
    out = write_csv(rows, "themes")

    print(f"\n{seen} cartes analysées : {themed} déjà classées, {sum(proposed.values())} thème(s) proposé(s), "
          f"{blocked_n} ignorée(s) car déjà dans un autre tag, "
          f"{sum(r['decision'] == 'none' for r in rows)} sans règle.")
    if replaced:
        print(f"{replaced} thème(s) remplaceraient un palier de prix ou un Tri.")
    if ambiguous:
        print(f"{ambiguous} carte(s) reconnue(s) par plusieurs thèmes : seul le premier de themes.json est gardé.")
    if both:
        print(f"{len(both)} carte(s) déjà classées par toi ont aussi un palier ou un Tri : "
              f"python wikimasters_clean.py les liste.")
    if proposed:
        print("Tags proposés : " + ", ".join(f"{t} {n}" for t, n in proposed.most_common()))

    print("\nPrécision des règles sur tes cartes déjà classées (combien sont retrouvées) :")
    for t in themes:
        c = calib[t]
        pct = f"{100 * c['found'] / c['n']:.0f} %" if c["n"] else "-"
        print(f"  {t:<22} {c['found']:>4} / {c['n']:<4} {pct}")
        for name, cat in c["missed"][:args.show_misses]:
            print(f"      raté : {name}  ({cat or 'sans description'})")

    if unmatched:
        print("\nDébuts de description sans règle (les plus fréquents) :")
        for p, n in unmatched.most_common(25):
            print(f"  {n:>4}  {p}")

    print(f"\n{'Écrit' if args.apply else 'Simulation'} : {tagged} tag(s) posé(s)" + ("" if args.apply else " (dry-run, rien modifié)"))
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
