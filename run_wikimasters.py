#!/usr/bin/env python3
"""
Passage complet : thèmes d'abord sur SR, UR et L (le thème gagne sur Tri et Prix), puis
discard, paliers de prix et tag "jamais vendu" sur les mêmes raretés, puis tag "Animée" sur
toute la collection, et enfin relevé des prix des cartes à thème (wikimasters_valeur.py),
avec renouvellement auto du token. La mise en veille de l'ordinateur est bloquée tant que ça tourne
(Linux, macOS, Windows).

  python run_wikimasters.py                         # vrai passage : toutes raretés, discard < 75
  python run_wikimasters.py --dry-run               # simulation, rien n'est modifié
  python run_wikimasters.py --rarities R --threshold 5
  python run_wikimasters.py --only tiers            # paliers seulement
  python run_wikimasters.py --only themes           # thèmes seulement
  python run_wikimasters.py --only animated         # tag "Animée" seulement
  python run_wikimasters.py --only valeur           # relevé des prix des cartes à thème seulement

Les paliers et "jamais vendu" utilisent les prix que le discard vient de mettre
en cache : aucune requête de prix en double.
"""
import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import time

from wikimasters_common import (ALL_RARITIES, BASE_DIR, NO_SALES_RARITIES, THEME_RARITIES, add_discard_args,
                                load_env, notify, setup_console)

# boucle qui s'arrête quand le lanceur disparaît, même tué brutalement
WATCH_PARENT = ("import os,sys,time\np=int(sys.argv[1])\ntry:\n while True:\n  os.kill(p,0)\n  time.sleep(5)\n"
                "except OSError:\n pass")


class NoSleep:
    """Bloque la mise en veille pendant le bloc with, au mieux selon le système."""

    def __init__(self):
        self.proc = None

    def __enter__(self):
        ok = False
        if os.name == "nt":
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            ok = bool(ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001))
        elif sys.platform == "darwin" and shutil.which("caffeinate"):
            # -i : pas de veille sur inactivité, -s : pas de veille sur secteur ; s'arrête avec ce processus
            self.proc = subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())])
            ok = True
        elif shutil.which("systemd-inhibit"):
            self.proc = subprocess.Popen([
                "systemd-inhibit", "--what=sleep:handle-lid-switch", "--who=wikimasters",
                "--why=Passage WikiMasters en cours", "--mode=block",
                sys.executable, "-c", WATCH_PARENT, str(os.getpid()),
            ])
            time.sleep(1)
            ok = self.proc.poll() is None  # sorti tout de suite : verrou refusé
        print("Mise en veille bloquée pendant le passage." if ok else
              "Impossible de bloquer la mise en veille : garde l'ordinateur éveillé.")
        return self

    def __exit__(self, *exc):
        if os.name == "nt":
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def run(script, *args):
    cmd = [sys.executable, "-u", str(BASE_DIR / script), *args]
    print(f"\n=== {script} {' '.join(args)}\n", flush=True)
    return subprocess.call(cmd)


def main():
    setup_console()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rarities", default=ALL_RARITIES, help=f"raretés traitées (défaut toutes : {ALL_RARITIES})")
    add_discard_args(ap)
    ap.add_argument("--dry-run", action="store_true", help="simulation : aucun tag modifié")
    ap.add_argument("--only", choices=["themes", "discard", "tiers", "no-sales", "animated", "valeur"],
                    help="ne lance qu'une des étapes")
    ap.add_argument("--create-tags", action="store_true", help="crée les tags manquants dans le jeu")
    # 48 h : au plafond de requêtes par minute, le discard d'une grosse collection dure plus de 24 h,
    # et les paliers et « jamais vendu » relisent ses prix en cache
    ap.add_argument("--cache-ttl", type=float, default=48, help="validité des prix en cache, en heures (défaut 48)")
    ap.add_argument("--notify", action="store_true", help="prévient sur ntfy / Discord à la fin du passage")
    args = ap.parse_args()
    load_env(BASE_DIR / ".env")
    start = time.time()

    common = ["--rarities", args.rarities, "--auto-refresh", "--cache-ttl", f"{args.cache_ttl:g}"]
    if not args.dry_run:
        common.append("--apply")
    if args.create_tags:
        common.append("--create-tags")

    code = 0
    with NoSleep():
        # thèmes automatiques : SR, UR et L seulement, parmi les raretés demandées
        theme_rarities = ",".join(r for r in args.rarities.split(",") if r.strip() in THEME_RARITIES.split(","))
        if args.only in (None, "themes") and theme_rarities:
            # thèmes d'abord : une carte classée ne reçoit ensuite ni Tri ni Prix
            themes = ["--rarities", theme_rarities, "--auto-refresh", "--batch", "50"] \
                + (["--apply"] if not args.dry_run else []) + (["--create-tags"] if args.create_tags else [])
            code = run("wikimasters_themes.py", *themes)
            if code == 2:  # session expirée : inutile d'insister
                return code
            # 3 = erreurs serveur : on continue, le thème remplacera un Tri posé entre-temps au passage suivant
        if args.only not in ("tiers", "animated", "themes", "valeur"):
            code = run("wikimasters_discard.py", *common, "--threshold", f"{args.threshold:g}", "--max-cards", "0")
            # 0 = fini, 3 = arrêt sur erreurs serveur : les prix déjà en cache restent exploitables
            if code not in (0, 3):
                return code
        # après le discard, les prix sont en cache ; seuls, les prix manquants sont demandés au serveur
        extra = ["--cache-only"] if args.only is None else ["--max-cards", "0"]
        if args.only in (None, "tiers"):
            code = run("wikimasters_tiers.py", *common, *extra) or code
        if args.only in (None, "no-sales"):
            # sans --cache-only : il demande lui-même les prix que le discard n'a pas pu lire et reprend la suite
            # « jamais vendu » : SR, UR et L seulement (une C, PC ou R sans vente part en discard)
            no_sales = ",".join(r for r in args.rarities.split(",") if r.strip() in NO_SALES_RARITIES.split(","))
            if no_sales:
                code = run("wikimasters_no_sales.py", *common, "--rarities", no_sales, "--max-cards", "0") or code
        if args.only in (None, "animated") and code != 2:  # 2 = session expirée : inutile d'insister
            # toutes raretés : le filtre sur les GIF est fait par Supabase, quelques requêtes suffisent
            anim = ["--auto-refresh"] + (["--apply"] if not args.dry_run else []) \
                + (["--create-tags"] if args.create_tags else [])
            code = run("wikimasters_animated.py", *anim) or code
        if args.only in (None, "valeur") and code != 2:
            # relevé des prix des cartes à thème (aucun tag modifié), lu ensuite par wikimasters_valeur.py --show
            code = run("wikimasters_valeur.py", "--auto-refresh") or code
    if args.notify:
        hours = (time.time() - start) / 3600
        if code == 0:
            notify("WikiMasters : passage complet terminé", f"Durée : {hours:.1f} h.", priority=2,
                   tags=["white_check_mark"])
        else:
            why = {2: "session expirée : recopie un cookie neuf (voir README)",
                   3: "erreurs serveur répétées : relancé au prochain passage"}.get(code, f"code {code}, voir le journal")
            notify("WikiMasters : passage complet arrêté", f"Après {hours:.1f} h, {why}.", priority=4, tags=["warning"])
    return code


if __name__ == "__main__":
    sys.exit(main())
