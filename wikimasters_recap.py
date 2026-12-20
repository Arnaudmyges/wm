#!/usr/bin/env python3
"""
WikiMasters : récap des cartes tirées par l'ouverture automatique (wikimasters_paquets.py), d'après
packs_log.jsonl. Aucune requête vers le site : le prix affiché est la moyenne du cache des prix, s'il la
connaît (≈).

  python wikimasters_recap.py                 # dernières 24 h
  python wikimasters_recap.py --depuis 8h     # ou 2j, ou une date ISO (2026-12-20T21:00)
  python wikimasters_recap.py --top 40        # plus de lignes dans le détail

Sur le VPS : ssh -t vps wm-recap [--depuis 12h]
"""
import argparse
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from wikimasters_common import DATA_DIR, setup_console

LOG_FILE = DATA_DIR / "packs_log.jsonl"
RARITY_ORDER = ["L", "UR", "SR", "R", "PC", "C"]  # de la plus rare à la plus commune


def load_log(since):
    """Cartes notées depuis since (datetime UTC), dans l'ordre d'ouverture."""
    entries = []
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    if datetime.fromisoformat(e["pack"]) >= since:
                        entries.append(e)
                except (ValueError, KeyError):
                    continue
    except FileNotFoundError:
        pass
    return entries


def cached_prices():
    """{card_id: prix moyen de sa rareté} d'après price_cache.json, sans tenir compte de l'âge."""
    try:
        data = json.loads((DATA_DIR / "price_cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {cid: v.get("summary") or {} for cid, v in data.items() if isinstance(v, dict)}


def recap_text(entries, top=15):
    """Résumé : nombre de paquets et de cartes par rareté, puis les meilleures cartes (rareté, puis prix)."""
    packs = len({e.get("pack") for e in entries})
    counts = Counter(e.get("rarity") for e in entries)
    order = lambda r: RARITY_ORDER.index(r) if r in RARITY_ORDER else 99
    head = (f"{packs} paquet(s), {len(entries)} carte(s) : "
            + ", ".join(f"{counts[r]} {r}" for r in sorted(counts, key=lambda r: order(r or "?"))))
    prices = cached_prices()

    def price(e):
        return ((prices.get(str(e.get("card_id"))) or {}).get(e.get("rarity")) or {}).get("average")

    shiny = sum(1 for e in entries if e.get("shiny"))
    lines = [head + (f", dont {shiny} shiny" if shiny else "")]
    best = sorted(entries, key=lambda e: (order(e.get("rarity")), -(price(e) or 0), not e.get("shiny")))
    for e in best[:top]:
        p = price(e)
        lines.append(f"{e.get('rarity', '?'):<2}  {e.get('title')}" + (f"  ≈ {p}" if p else "")
                     + ("  (shiny)" if e.get("shiny") else ""))
    return "\n".join(lines)


def parse_since(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([hj])", text.strip().lower())
    if m:
        hours = float(m.group(1)) * (24 if m.group(2) == "j" else 1)
        return datetime.now(timezone.utc) - timedelta(hours=hours)
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.astimezone()  # date sans fuseau : heure locale


def main():
    setup_console()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--depuis", type=parse_since, default="24h", help="24h (défaut), 8h, 2j ou date ISO")
    ap.add_argument("--top", type=int, default=25, help="nombre de cartes détaillées (défaut 25)")
    args = ap.parse_args()
    entries = load_log(args.depuis)
    if not entries:
        print(f"Aucune carte ouverte par le service depuis le {args.depuis.astimezone():%d/%m %H:%M}.")
        return
    print(recap_text(entries, args.top))


if __name__ == "__main__":
    main()
