#!/usr/bin/env python3
"""
WikiMasters : traite les cartes obtenues depuis le dernier passage (packs,
récompenses...). Une SR, UR ou L reconnue par themes.json reçoit d'abord son thème, sans
demande de prix : le thème gagne (les C, PC et R ne reçoivent un thème que de ta main). Les autres
reçoivent, selon leur prix moyen du marché :
  - "Tri · discard" si prix <= seuil, 74 par défaut (jamais sur favoris, shiny, échanges en cours) ;
  - son palier de prix ("Prix 0075+" ... "Prix 4800+") ;
  - "Tri · jamais vendu" si c'est une SR, UR ou L sans aucune vente (une C, PC ou R sans vente : discard).
Un seul tag par carte (GUERRE et Animée exceptés) : Tri et paliers se remplacent entre eux, un thème les
remplace, et une carte déjà dans un autre tag (thème, tag perso) n'est pas touchée.
Ensuite, le tag "Animée" est mis à jour sur toute la collection (voir wikimasters_animated.py) :
quelques requêtes seulement, il se superpose aux autres tags.
Un résumé est envoyé sur ntfy et/ou Discord (voir README.md).

Fait pour tourner régulièrement (timer systemd, cron) : la date de la dernière
carte traitée est gardée dans watch_state.json. Une carte en erreur prix est
reprise au passage suivant.

Par défaut en DRY-RUN : rien n'est modifié.

  python wikimasters_watch.py                      # dry-run, cartes des dernières 24 h au 1er passage
  python wikimasters_watch.py --apply --auto-refresh --notify
  python wikimasters_watch.py --since 2026-10-24T00:00:00Z   # rejoue depuis cette date

Voir README.md pour la configuration (.env).
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

from wikimasters_animated import sync_animated
from wikimasters_common import (ALL_RARITIES, COLOR_DISCARD, COLOR_NO_SALES, DATA_DIR, DEFAULT_TIERS,
                                NO_SALES_RARITIES, TAG_ANIMATED, TAG_DISCARD, TAG_NO_SALES, THEME_RARITIES, TIER_COLORS,
                                NotFound, ServerError, add_common_args, add_discard_args, connect, exclusivity,
                                free_tag_ids, has_tag, notify, sale_status, tier_tag_name)
from wikimasters_themes import THEME_COLOR, classify, load_rules

STATE_FILE = DATA_DIR / "watch_state.json"


def load_since(args):
    if args.since:
        return args.since
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))["since"]
    except (OSError, ValueError, KeyError):
        start = datetime.now(timezone.utc) - timedelta(hours=args.first_lookback)
        print(f"Pas d'état précédent : cartes obtenues depuis {args.first_lookback:g} h.")
        return start.isoformat()


def save_since(since):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"since": since}), encoding="utf-8")
    tmp.replace(STATE_FILE)


def run(args):
    tiers = sorted({float(t) for t in args.tiers.split(",") if t.strip()}, reverse=True)
    rarities = [r.strip() for r in args.rarities.split(",") if r.strip()]

    wm = connect(args.delay, args.auto_refresh)
    discard_tag = (args.discard_tag, wm.tag_id(args.discard_tag, create=args.create_tags, color=COLOR_DISCARD))
    no_sales_tag = (args.no_sales_tag, wm.tag_id(args.no_sales_tag, create=args.create_tags, color=COLOR_NO_SALES))
    tier_tags = {}
    for rank, t in enumerate(sorted(tiers)):
        name = tier_tag_name(t)
        tier_tags[t] = (name, wm.tag_id(name, create=args.create_tags, color=TIER_COLORS[rank % len(TIER_COLORS)]))

    # tags que le script peut remplacer (Tri et paliers) ; GUERRE et Animée sont les seuls à pouvoir se superposer
    managed = {discard_tag[1], no_sales_tag[1], *(i for _n, i in tier_tags.values())}
    free = free_tag_ids(wm)
    # thèmes (themes.json) : posés avant tout prix, ils remplacent Tri et paliers
    rules, theme_tags = {}, {}
    if not args.no_themes:
        try:
            rules = load_rules()
        except (OSError, ValueError) as e:
            print(f"Règles de thème illisibles ({e}) : pas de thème ce passage.")
        theme_tags = {t: (t, wm.tag_id(t, create=args.create_tags, color=THEME_COLOR)) for t in rules}

    theme_rarities = set(THEME_RARITIES.split(","))
    no_sales_rarities = set(NO_SALES_RARITIES.split(","))
    since = load_since(args)
    cards = wm.new_cards(since, rarities)
    print(f"Mode : {'APPLY' if args.apply else 'DRY-RUN'} | {len(cards)} carte(s) obtenue(s) après {since}\n")
    tags = wm.card_tags(c["id"] for c in cards)
    pending = wm.pending_trades() if cards else set()

    done = []
    # une entrée par carte, dans l'ordre : [obtained_at, état], état True = traitée, False = à reprendre,
    # None = tag pas encore écrit. La date gardée est celle de la dernière carte avant la première pas traitée.
    progress = []
    batch = []  # tags en attente d'écriture : [(indice dans progress, user_card_id, action, (nom, rareté, prix))]
    errors = stopped = 0

    def flush():
        """Écrit les tags en attente : les ajouts en une seule requête (carte par carte si le lot est refusé),
        puis les retraits carte par carte. False après 3 erreurs : il faut arrêter le passage."""
        nonlocal errors
        adds = [(uc, action[0][1]) for _i, uc, action, _info in batch if action[0]]
        bulk_ok = False
        if len(adds) > 1:
            try:
                bulk_ok, err = wm.add_tags_bulk(adds)
            except ServerError as e:
                bulk_ok, err = False, str(e)
            if not bulk_ok:  # une écriture en double ne fait rien : reprendre carte par carte est sans risque
                print(f"Lot de {len(adds)} tags refusé ({err}) : écriture carte par carte")
        try:
            for i, uc, (tag, to_remove, label), (name, r_code, price) in batch:
                try:
                    ok, err = wm.add_tag(uc, tag[1]) if tag and not bulk_ok else (True, "")
                    for tid in to_remove if ok else []:
                        ok, err = wm.remove_tag(uc, tid)
                        if not ok:
                            break
                except ServerError as e:
                    ok, err = False, str(e)
                progress[i][1] = ok
                if ok:
                    done.append((name, r_code, price, label))
                    continue
                print(f"[error] {r_code:<3} {str(price):>5}  {name}  (erreur tag : {err})")
                errors += 1
                if errors >= 3:
                    return False  # les cartes suivantes du lot restent à reprendre
            return True
        finally:
            batch.clear()

    for c in cards:
        if not wm.ensure_token():
            print("Token expiré et non renouvelé : arrêt, la suite au prochain passage.")
            stopped = 2
            break
        uc_id, card_id, r_code = c["id"], c["card_id"], c["snapshot_rarity"]
        name = c.get("snapshot_title") or card_id
        item = {"tags": tags.get(uc_id, [])}
        # le thème d'après la description gagne sur Tri et Prix, sans demander le prix
        found = classify((c.get("cards") or {}).get("category"), (c.get("cards") or {}).get("wikipedia_title"),
                         rules) if rules and r_code in theme_rarities else []
        theme = found[0] if found else None  # un seul thème par carte : le premier de themes.json
        price = sold = None
        if not theme:
            try:
                price, sold = sale_status(wm.sales_summary(card_id), r_code)
            except NotFound as e:
                # carte absente du marché : un 404 se répéterait à chaque passage, on passe à la suivante
                # sans figer la date, sinon toutes les cartes suivantes seraient retraitées chaque heure
                print(f"[skip ] {r_code:<3}    ?     {name}  (absente du marché : {e})")
                progress.append([c["obtained_at"], True])
                continue
            except ServerError as e:
                # date figée avant cette carte : elle et les suivantes seront reprises
                print(f"[error] {r_code:<3}    ?     {name}  (erreur prix : {e})")
                progress.append([c["obtained_at"], False])
                errors += 1
                if errors >= 3:
                    stopped = 3
                    break
                continue

        # le tag voulu (un seul par carte : thème, Tri ou palier) et son libellé
        wanted, wanted_label = None, ""
        if theme:
            wanted, wanted_label = theme_tags[theme], theme
        elif sold is False and r_code in no_sales_rarities:
            wanted, wanted_label = no_sales_tag, "jamais vendu"
        elif price is None and sold is not False:
            pass  # indéterminée : 5 ventes récentes, toutes d'une autre rareté
        elif price is not None and args.max_price and price > args.max_price:
            pass  # moyenne aberrante : ni palier ni discard
        elif price is None or price <= args.threshold:
            # sous le seuil, ou C, PC, R sans aucune vente : discard
            protected = c.get("starred") or (c.get("is_shiny") and not args.include_shiny) \
                or uc_id in pending or card_id in pending
            if not protected:
                wanted, wanted_label = discard_tag, "discard"
        else:
            tier = next((t for t in tiers if price >= t), None)
            if tier is not None:
                wanted, wanted_label = tier_tags[tier], tier_tags[tier][0]

        # (tag à poser, ids de tags gérés à retirer, libellé) ; rien si la carte est déjà dans un autre tag
        action, blocked = None, []
        if wanted:
            add, to_remove, blocked = exclusivity(item, wanted[1], managed, free)
            if not blocked and (add or to_remove):
                action = (wanted if add else None, to_remove, wanted_label)
        elif price is not None and has_tag(item, no_sales_tag[1], no_sales_tag[0]):
            # carte vendue depuis, sans palier ni discard à poser : "jamais vendu" n'a plus lieu d'être
            action = (None, [no_sales_tag[1]], "vendue")

        label = action[2] if action else ("déjà classée : " + ", ".join(wm.tag_label(b) for b in blocked)
                                          if blocked else "rien")
        print(f"[{'tag' if action else 'keep':5}] {r_code:<3} {str(price):>5}  {name}  ({label})")
        if action and args.apply:
            progress.append([c["obtained_at"], None])
            batch.append((len(progress) - 1, uc_id, action, (name, r_code, price)))
            if len(batch) >= max(1, args.batch) and not flush():
                stopped = 3
                break
            continue
        progress.append([c["obtained_at"], True])
        if action:
            done.append((name, r_code, price, label))

    if batch and not flush():
        stopped = 3

    new_since = since
    for obtained_at, ok in progress:
        if not ok:
            break
        new_since = obtained_at
    if args.apply and not args.since:
        save_since(new_since)

    n_seen = len(done)
    print(f"\n{n_seen} carte(s) taguée(s)" + ("" if args.apply else " (dry-run, rien modifié)")
          + (f", {errors} erreur(s) : reprise au prochain passage" if errors else ""))

    anim_added, anim_removed = [], []
    if not args.no_animated and not stopped:
        print(f"\n--- tag {TAG_ANIMATED}")
        try:
            anim_added, anim_removed, _unknown, anim_err, _written = sync_animated(wm, args.apply, args.create_tags)
        except ServerError as e:
            anim_err = str(e)
            print(f"Erreur pendant le passage {TAG_ANIMATED} : {anim_err}")
        errors += bool(anim_err)

    if args.notify and (done or errors or anim_added or anim_removed):
        lines = []
        # paliers d'abord, du plus cher au moins cher, puis jamais vendu, puis discard
        order = {"jamais vendu": 1, "discard": 2, "vendue": 3}
        for name, r_code, price, label in sorted(done, key=lambda d: (order.get(d[3], 0), -(d[2] or 0))):
            icon = {"discard": "🗑️", "jamais vendu": "❔", "vendue": "✅"}.get(
                label, "🏷️" if label in theme_tags else "💰")
            lines.append(f"{icon} {name} ({r_code}) : {price if price is not None else '-'} → {label}")
        lines += [f"🎞️ {name} ({r_code}) → {TAG_ANIMATED}" for name, r_code in anim_added]
        lines += [f"🎞️ {name} ({r_code}) : n'est plus animée" for name, r_code in anim_removed]
        if errors:
            lines.append(f"⚠️ {errors} erreur(s), reprise au prochain passage")
        top = max((t for t in tiers for _n, _r, p, lab in done if lab == tier_tags[t][0]), default=0)
        title = (f"WikiMasters : {len(cards)} nouvelle(s) carte(s)" if cards else f"WikiMasters : tag {TAG_ANIMATED}") \
            + ("" if args.apply else " (simulation)")
        notify(title, "\n".join(lines), priority=4 if top >= args.notify_high else 3,
               tags=["moneybag"] if top else ["black_joker"])
    return stopped


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rarities", default=ALL_RARITIES, help=f"raretés traitées (défaut toutes : {ALL_RARITIES})")
    add_discard_args(ap)
    ap.add_argument("--tiers", default=DEFAULT_TIERS, help="paliers de prix (défaut 75,150,300,600,2400,4800)")
    ap.add_argument("--max-price", type=float, default=10000,
                    help="au-delà, prix jugé aberrant : aucun tag de prix (défaut 10000, 0 = pas de plafond)")
    ap.add_argument("--discard-tag", default=TAG_DISCARD, help=f"nom du tag discard (défaut '{TAG_DISCARD}')")
    ap.add_argument("--no-sales-tag", default=TAG_NO_SALES,
                    help=f"nom du tag des cartes sans vente (défaut '{TAG_NO_SALES}')")
    ap.add_argument("--include-shiny", action="store_true", help="ne protège pas les shiny du discard")
    ap.add_argument("--since", help="traite les cartes obtenues après cette date ISO 8601 (sans toucher à l'état)")
    ap.add_argument("--first-lookback", type=float, default=24,
                    help="sans état précédent, remonte ce nombre d'heures (défaut 24)")
    ap.add_argument("--batch", type=int, default=50,
                    help="tags posés par requête : écrits par lots de cette taille (défaut 50, 1 = carte par carte)")
    ap.add_argument("--no-themes", action="store_true", help="ne classe pas par thème les nouvelles cartes")
    ap.add_argument("--no-animated", action="store_true", help=f"ne met pas à jour le tag {TAG_ANIMATED}")
    ap.add_argument("--notify", action="store_true", help="envoie le résumé sur ntfy / Discord")
    ap.add_argument("--notify-high", type=float, default=2400,
                    help="priorité haute ntfy si une carte atteint ce palier (défaut 2400)")
    add_common_args(ap)
    args = ap.parse_args()
    try:
        code = run(args)
    except SystemExit as e:
        # arrêt fatal (session expirée, 401, 429...) : prévenir, sinon la surveillance s'arrête en silence
        if args.notify and e.code not in (0, None):
            notify("WikiMasters : surveillance arrêtée", str(e.code), priority=4, tags=["warning"])
        raise
    if args.notify and code == 2:
        notify("WikiMasters : session expirée",
               "Le renouvellement du token a échoué : recopie un cookie neuf (voir README).",
               priority=4, tags=["warning"])
    sys.exit(code)


if __name__ == "__main__":
    main()
