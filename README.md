# WikiMasters : tri automatique de la collection

Scripts qui posent des tags sur les cartes de ta collection [WikiMasters](https://www.wiki-masters.com) selon leur prix moyen sur le marché :

- **`Tri · discard`** sur les cartes qui ne valent presque rien, pour les recycler : par défaut, moins de 75 (le premier palier), quelle que soit la rareté ;
- **paliers de prix** `Prix 0075+`, `Prix 0150+`, `Prix 0300+`, `Prix 0600+`, `Prix 2400+`, `Prix 4800+` sur les cartes qui valent cher. Une carte ne garde que son palier le plus haut : quand elle change de palier, l'ancien tag est retiré ;
- **`Tri · jamais vendu`** sur les SR, UR et L qui n'ont encore aucune vente sur le marché. Le tag est retiré dès que la carte se vend. Une C, PC ou R sans vente part en `Tri · discard` : elle se vend rarement, et presque toujours sous 75.

Et, quel que soit le prix, **`Animée`** sur les cartes dont l'image est un GIF animé : elles se vendent souvent plus cher.

Ils ne font que poser et retirer ces tags. Ils ne vendent, ne recyclent et n'échangent jamais rien : c'est toi qui décides ensuite dans le jeu, en filtrant par tag.

> Projet perso, non officiel, sans lien avec WikiMasters. Il utilise ton compte avec ton propre cookie de connexion : à toi de voir si ça te convient. Les scripts font **au plus 10 requêtes par minute, tous scripts confondus**, pour ne pas charger le site.

## Ce qui est protégé

- **10 requêtes par minute au plus**, tous scripts confondus : chaque appel au site ou à Supabase attend son créneau, partagé via le fichier `.wm_rate` du dossier de données. Le plafond se règle avec `WM_MAX_CALLS_PER_MIN` dans `.env` (20 au plus) ; il était de 5 jusqu'au 30/11/2026, et le site avait bloqué les scripts à 30 par minute (`403 automation_limit`). Le passage complet et la surveillance lancés en même temps restent sous ce plafond. Ça ne vaut que sur une même machine : ne lance pas les scripts depuis deux ordinateurs à la fois.
- **Simulation par défaut** : sans `--apply`, rien n'est modifié, tu obtiens juste un rapport CSV dans `exports/`.
- Jamais de `Tri · discard` sur les **favoris**, les **shiny** ni les cartes **en cours d'échange**.
- Les SR, UR et L **sans aucune vente** ne sont jamais taguées `Tri · discard` : elles reçoivent `Tri · jamais vendu` à la place.
- Un **prix moyen aberrant** (au-dessus de 10000, faussé par une vente bizarre) ne donne pas de palier.
- Une **erreur serveur** n'est jamais prise pour « pas de vente » : la carte est sautée et réessayée au passage suivant. Après 3 erreurs d'affilée, le script s'arrête proprement.
- Les autres tags de tes cartes ne sont jamais touchés.

## Installation

Il faut [Python](https://www.python.org/downloads/) 3.8 ou plus récent. Ça marche sous Linux, macOS et Windows.

```bash
git clone https://github.com/Arnaudmyges/wm.git
cd wm
python -m venv .venv
```

Puis active l'environnement et installe la dépendance :

| Système | Commande |
|---|---|
| Linux / macOS | `source .venv/bin/activate` |
| Windows (PowerShell) | `.venv\Scripts\Activate.ps1` |
| Windows (cmd) | `.venv\Scripts\activate.bat` |

```bash
pip install -r requirements.txt
```

Sous Windows, remplace `python` par `py` si la commande `python` n'existe pas.

## Configuration

Les scripts se connectent avec ta session du site. Il faut copier deux valeurs dans un fichier `.env` :

```bash
cp .env.example .env      # Windows : copy .env.example .env
```

### 1. Ouvre une session réservée au script

Le script renouvelle lui-même sa connexion toutes les heures. Pour ça, il ne doit **pas** partager la session de ton navigateur habituel, sinon le site vous déconnecte tous les deux.

1. Ouvre une **fenêtre de navigation privée**.
2. Connecte-toi sur <https://www.wiki-masters.com> et va dans ta collection.

### 2. Récupère le cookie

1. Dans cette fenêtre privée, ouvre les outils de développement (`F12`), onglet **Réseau** / **Network**.
2. Recharge la page (`F5`).
3. Clique sur une requête vers `www.wiki-masters.com`, par exemple `my-collection`.
4. Dans **En-têtes de requête** / **Request Headers**, copie toute la valeur de `Cookie`. Elle doit contenir `sb-...-auth-token`.
5. Colle-la dans `.env` entre les guillemets de `WM_COOKIE=""`.

### 3. Récupère la clé `apikey`

1. Toujours dans l'onglet Réseau, tape `supabase` dans le filtre.
2. Clique sur une requête vers `...supabase.co/rest/v1/...`.
3. Copie la valeur de l'en-tête `apikey`. C'est la clé publique du site, la même pour tout le monde.
4. Colle-la dans `.env` entre les guillemets de `SUPABASE_APIKEY=""`.

### 4. Ferme la fenêtre privée sans te déconnecter

Ferme simplement la fenêtre. **Ne clique pas sur « Déconnexion »** : ça invaliderait la session que le script vient de récupérer.

Ensuite, le script garde lui-même sa session à jour dans `.wm_session.json`. Tu n'auras à refaire ces étapes que si le site le déconnecte, par exemple après une longue période sans passage. Le script te le dit alors clairement.

> `.env` et `.wm_session.json` donnent accès à ton compte : ne les partage jamais. Ils sont exclus de Git par `.gitignore`.

### 5. Crée les tags

Les tags `Tri · discard`, `Tri · jamais vendu`, `Animée` et les paliers `Prix 0075+`, `Prix 0150+`, `Prix 0300+`, `Prix 0600+`, `Prix 2400+`, `Prix 4800+` doivent exister dans ton compte. Le plus simple : la première fois, ajoute `--create-tags` à la commande, et ils seront créés avec des couleurs déjà choisies. Tu peux aussi les créer à la main dans le jeu.

## Utilisation

### Le plus simple : tout d'un coup

```bash
python run_wikimasters.py --dry-run --create-tags   # 1re fois : simulation, crée les tags
python run_wikimasters.py                           # vrai passage
```

`run_wikimasters.py` lance d'abord le [tri par thème](#tri-par-thème) des SR, UR et L, puis le `Tri · discard` et les paliers sur toutes les raretés (C, PC, R, SR, UR, L), `Tri · jamais vendu` sur les SR, UR et L, et enfin `Animée`. Une carte qui a déjà un tag ne reçoit rien de plus (voir [Un seul tag par carte](#un-seul-tag-par-carte)). Il renouvelle la connexion tout seul et empêche l'ordinateur de se mettre en veille pendant le passage.

Options utiles :

| Option | Effet |
|---|---|
| `--dry-run` | simulation, rien n'est modifié |
| `--rarities R` | raretés traitées (défaut toutes : `C,PC,R,SR,UR,L`) |
| `--threshold 14` | `Tri · discard` si le prix moyen est inférieur ou égal à 14 (défaut 74, donc moins de 75) |
| `--only themes` / `discard` / `tiers` / `no-sales` / `animated` | une seule des étapes |
| `--cache-ttl 72` | réutilise les prix de moins de 72 h au lieu de 48 h |
| `--create-tags` | crée les tags manquants |

### Durée

Le premier passage demande le prix de chaque carte au site, à 10 requêtes par minute au plus, soit moins de 600 cartes par heure : compte une demi-journée pour une grosse collection. Les prix sont gardés 48 h dans `price_cache.json` (24 h pour les scripts lancés seuls), donc un nouveau passage peu après va beaucoup plus vite.

Tu peux arrêter à tout moment avec `Ctrl+C` : tout ce qui a été fait reste fait, et le passage suivant reprend avec les prix déjà en cache.

### Ordinateur portable : capot fermé

Le lanceur bloque la mise en veille automatique, mais fermer le capot met quand même l'ordinateur en veille sur la plupart des systèmes, et le passage s'arrête alors. Garde le capot ouvert, ou change le réglage :

- **Linux** (systemd) : crée `/etc/systemd/logind.conf.d/lid.conf` avec
  ```ini
  [Login]
  HandleLidSwitchExternalPower=ignore
  ```
  puis `sudo systemctl kill -s HUP systemd-logind`. Ajoute `HandleLidSwitch=ignore` pour que ça marche aussi sur batterie.
- **Windows** : Panneau de configuration → Options d'alimentation → « Choisir l'action qui suit la fermeture du capot » → « Ne rien faire ».
- **macOS** : le Mac se met en veille capot fermé, sauf branché sur secteur avec un écran externe. Garde le capot ouvert.

### Scripts séparés

Pour un réglage plus fin, chaque script se lance seul. Ils sont en simulation tant que tu n'ajoutes pas `--apply`.

```bash
python wikimasters_discard.py --rarities C,PC --threshold 3 --max-cards 0
python wikimasters_discard.py --apply --limit 1                  # vrai test sur une seule carte
python wikimasters_tiers.py --rarities R --tiers 50,100,500      # autres paliers
python wikimasters_tiers.py --cache-only                         # sans redemander les prix
python wikimasters_no_sales.py --max-cards 0                     # tag « Tri · jamais vendu », reprend où il s'est arrêté
```

`--help` sur chaque script liste toutes les options. Tous traitent par défaut toutes les raretés (`--rarities` pour en choisir). Par défaut, chaque script ne demande que 50 prix au site par exécution (`--max-cards 0` pour tout faire), et s'arrête quand le jeton de connexion expire, au bout d'une heure au plus (`--auto-refresh` pour le renouveler).

`wikimasters_no_sales.py` garde le résultat de chaque carte dans `no_sales_state.json` : un passage interrompu reprend la suite, une carte vendue n'est plus redemandée et une carte sans vente est revérifiée après 7 jours (`--recheck-days`). Il ne demande aucun prix pour une carte qui a déjà un autre tag, et lui retire `Tri · jamais vendu` si elle l'avait.

Le site ne donne que les **5 dernières ventes** d'une carte. Le prix utilisé par `Tri · discard` et les paliers est la moyenne de ces ventes pour la rareté de la carte. Une carte est `Tri · jamais vendu` seulement si la liste compte moins de 5 ventes et aucune de sa rareté. Si les 5 ventes sont toutes d'une autre rareté, la carte est indéterminée : son tag n'est ni posé ni retiré.

### Tri par thème

`wikimasters_themes.py` range les cartes dans tes tags de thème (`Personnalités`, `Lieux`, `Médias et fiction`, `Transports`, `Informatique`, `Savoirs`, `Jeux`) d'après la description Wikipédia de la carte. Les règles sont dans `themes.json` : ce sont des motifs sur le début de la description (« acteur américain », « ville de… », « film de… »), que tu peux modifier sans toucher au code.

```bash
python wikimasters_themes.py                       # simulation : rapport CSV et précision des règles
python wikimasters_themes.py --apply --limit 2     # test réel sur 2 cartes
python wikimasters_themes.py --apply --batch 100   # écriture groupée, 100 tags par requête
```

- Il traite par défaut **les SR, UR et L** (`--rarities` pour en choisir) : une C, PC ou R ne reçoit un thème que de ta main, les scripts lui posent `Tri` ou `Prix`. Ce que tu as posé à la main n'est jamais touché.
- **Le thème gagne** sur les tags des scripts de prix : il remplace un palier `Prix …` ou un `Tri · …`. Il ne touche jamais une carte qui a déjà un thème ou un tag à toi. Une carte reconnue par plusieurs thèmes reçoit le premier de `themes.json`.
- Il passe en premier dans `run_wikimasters.py`, et la surveillance classe de la même façon les nouvelles cartes, sans demander leur prix (`--no-themes` pour s'en passer).
- Le rapport compare les règles à tes cartes déjà classées : combien sont retrouvées, lesquelles sont ratées. À lire avant `--apply`.
- Une carte qu'aucune règle ne reconnaît reste sans thème. Le rapport liste les débuts de description les plus fréquents sans règle : c'est la liste de ce qu'il reste à ajouter dans `themes.json`.
- `--batch 100` envoie plusieurs tags par requête, ce qui évite des heures d'écriture. Teste-le d'abord avec `--limit 2` ; si le site refuse le lot, le script retombe sur l'écriture une par une.
- La lecture de la collection prend environ 15 min pour 7000 cartes (50 cartes par page, 10 requêtes par minute).

Les noms des thèmes dans `themes.json` doivent être ceux de tes tags dans le jeu (ou lance une fois avec `--create-tags`).

### Cartes animées

`wikimasters_animated.py` pose `Animée` sur les cartes dont l'image est un GIF animé, toutes raretés confondues, et le retire d'une carte qui ne l'est plus.

```bash
python wikimasters_animated.py                         # simulation, CSV dans exports/
python wikimasters_animated.py --apply --create-tags   # 1re fois : crée le tag « Animée »
```

- **Peu de requêtes** : Supabase renvoie directement les cartes de ta collection dont l'image est un `.gif` (environ 0,7 % des cartes), sans relire la collection page par page.
- **Un `.gif` n'est pas forcément animé** (logos, cartes géographiques) : chaque GIF est téléchargé une fois chez Wikimedia pour compter ses images, et le résultat est gardé dans `anim_cache.json`. Le téléchargement s'arrête dès que la réponse est sûre.
- **Un diaporama lent ne compte pas** : il faut qu'au moins une image reste affichée moins d'une seconde. Un GIF qui change d'image toutes les 2 s (comme celui de *Cancer de la thyroïde*) paraît fixe sur la carte. Les vraies animations changent d'image en moins d'une demi-seconde.
- **Les cartes vidéo** (`.webm`, `.ogv`) ne s'affichent qu'en image fixe dans le jeu : elles ne sont pas taguées.
- `Animée` **se superpose** aux autres tags, comme `GUERRE` (voir plus bas). Le script le gère seul : un `Animée` posé à la main sur une carte sans GIF animé est retiré.
- La surveillance (`wikimasters_watch.py`) refait ce passage à chaque lancement (`--no-animated` pour s'en passer).

### Valeur des cartes à thème

Une carte à thème ne reçoit aucun tag de prix. `wikimasters_valeur.py` relève donc le prix moyen des cartes à thème (C, PC, R, SR et UR ; les L valent presque toutes plus de 150) et les affiche par thème, de la plus chère à la moins chère. Il ne modifie aucun tag.

```bash
python wikimasters_valeur.py --auto-refresh        # relevé : lit la collection, demande les prix manquants
python wikimasters_valeur.py --show                # dernier relevé, cartes à 150 ou plus, sans requête
python wikimasters_valeur.py --show --min 300 --theme Lieux
```

- Le relevé est la dernière étape du passage complet, chaque dimanche. Ses prix sont gardés une semaine dans `value_cache.json` : le premier relevé dure environ 9 h, les suivants autant, une fois par semaine.
- `--show` lit `valeur.json`, écrit par le dernier relevé : la réponse est immédiate.
- Sur le serveur, `deploy/wm-valeur` (copié dans `/usr/local/bin`) fait la même chose : `ssh -t vps wm-valeur --min 300`.

### Discarder les communes

Le site n'affiche plus `Tri · discard` filtré sur les C (« La recherche a pris trop de temps ») : il y a trop de communes. `wikimasters_jeter.py` fait le même discard que le bouton du site, carte par carte, sans passer par cet affichage. **Le discard est sans retour.**

```bash
python wikimasters_jeter.py                               # simulation : nombre de cartes, durée, CSV
python wikimasters_jeter.py --apply --limit 1             # vrai test sur une seule carte
python wikimasters_jeter.py --apply --yes --auto-refresh  # tout (--yes obligatoire sans --limit)
```

- Par défaut, les C taguées `Tri · discard` seulement (`--rarities C,PC` pour d'autres raretés).
- Jamais discardées, seulement listées : favoris, shiny, cartes en cours d'échange, et cartes qui portent un autre tag que `Tri · discard` (`GUERRE`, `Animée`, thème, tag à toi).
- Une requête par carte, au plafond commun de requêtes par minute : environ 40 h pour 23 000 cartes. Relancé après un arrêt, il reprend la suite, puisque les cartes discardées ne sont plus dans la collection.
- 3 erreurs de suite l'arrêtent. Le CSV `exports/jeter_*.csv` garde la réponse du site pour chaque carte.

Sur le serveur, avec la session et le plafond des autres scripts, sans dépendre de la connexion SSH :

```bash
sudo systemd-run --unit wm-jeter -p DynamicUser=yes -p User=wikimasters -p StateDirectory=wikimasters \
    -p EnvironmentFile=/etc/wikimasters.env \
    /opt/wikimasters/.venv/bin/python -u /opt/wikimasters/wikimasters_jeter.py --auto-refresh
journalctl -u wm-jeter -f                                 # suivre ; ajouter --apply --limit 1, puis --apply --yes
```

### Ouverture automatique des paquets

> **Vérification anti-bot.** Le site la demande de temps en temps, pour tout le compte : ouverture de paquets et mise en vente (vue pour la première fois le 20/12/2026, `403 human_verification_required`). Les deux services font alors une pause d'1 min (`--pause-verif`), puis un seul nouvel essai. La pause double à chaque refus : 1, 2, 4, 8 min, puis 15 min au plus. Le blocage se lève quand tu ouvres un paquet sur le site, sans test visible le plus souvent ; les services repartent alors seuls dans les 15 min. Avec `--notify`, une notification arrive au premier refus (une seule par blocage pour les deux services, rappel toutes les 3 h), avec le lien vers le site, puis une autre quand ça repart. Ils ne passent jamais la vérification eux-mêmes et ne cherchent pas à la contourner. Arrêt net si `cheat_strikes` passe au-dessus de 0.

`wikimasters_paquets.py` ouvre les paquets normaux comme le bouton du site :

- **la nuit** (21 h → 8 h, heure de Paris, `--nuit 21-8`) : tout ce qui est disponible ;
- **le jour** : seulement quand le stock est plein (20/20 en premium, 10/10 sinon). Rien n'est perdu de la recharge, et tu gardes des paquets à ouvrir à la main.

Le stock vient de la fonction qu'appelle la page Paquets à son chargement (`sync_profile_packs`), qui dit aussi si le compte est premium. Entre deux passages, le service dort jusqu'au prochain moment utile : la nuit, toutes les 30 à 45 min en premium, avant que le stock ne soit plein ; le jour, jusqu'à l'heure où il le sera. Il fait donc quelques requêtes par heure, pas une toutes les 3 minutes.

```bash
python wikimasters_paquets.py                                 # passage à blanc : stock, décision, prochain passage
python wikimasters_paquets.py --apply --once                  # un passage réel
python wikimasters_paquets.py --apply --auto-refresh --notify # service : boucle sans fin
```

- Chaque carte tirée est notée dans `packs_log.jsonl`. Avec `--notify`, une UR ou une L part tout de suite sur ntfy / Discord, et le récap de la nuit au premier passage après 8 h.
- **Récap** à la demande, sans requête vers le site : `python wikimasters_recap.py --depuis 12h` (ou `2j`, ou une date ISO), sur le serveur `ssh -t vps wm-recap`. Nombre de paquets, cartes par rareté, puis les meilleures, par rareté puis prix (≈ moyenne du cache des prix).
- Le paquet PRO du jour n'est pas ouvert : sa requête d'ouverture n'est pas encore relevée.
- Le service ne tague rien : la surveillance horaire s'occupe des nouvelles cartes.

### Mise en vente automatique

`wikimasters_vente.py` met en vente les cartes qui ont un **tag de palier** (`Prix 0075+` … `Prix 4800+`), un exemplaire à la fois par carte, aux enchères :

- **prix de départ** : la médiane des ventes récentes de la carte dans sa rareté, relue juste avant (le site en donne 5 au plus). Une vente hors norme ne la déplace pas, contrairement à la moyenne. Sans vente récente dans la rareté : le seuil du palier ;
- **durée** : 30 min (`--duree`) ;
- **places** : toutes celles que le site permet (10 en premium, 5 sinon, lu sur le site), moins `--garder-places N` ;
- **ordre** : tout est essayé une fois avant le moindre deuxième essai ; dans chaque passe, les plus chères d'abord (médiane, en cache 48 h). Deuxième passe au même prix, au plus tôt 2 jours après l'invendu (`--relance-jours`), puis la carte n'est plus proposée. Un exemplaire vendu libère le suivant ;
- **dernier recours** : les `Tri · jamais vendu`, quand plus aucune carte à palier n'attend, et seulement avec un prix par rareté (`--prix-jamais-vendu SR=150,UR=300,L=600`) ;
- **jamais en vente** : favoris, shiny, `GUERRE`, cartes en cours d'échange. Les `Animée` se vendent.

```bash
python wikimasters_vente.py                                   # passage à blanc : places libres, cartes et prix
python wikimasters_vente.py --apply --once                    # remplit les places libres, puis sortie
python wikimasters_vente.py --apply --auto-refresh --notify   # service : boucle sans fin
```

Pendant une pause anti-bot (voir plus haut), les enchères en cours restent suivies, mais rien n'est mis en vente. Le service se réveille juste après la fin de l'enchère la plus proche (30 min au plus), note l'issue de chaque vente (`vente_state.json`, `vente_log.jsonl`) et relit la collection toutes les 3 h (`--relecture`).

**Protections communes aux deux services** : arrêt, avec notification, au moindre avertissement sur le compte (le profil du site porte `cheat_strikes`, un blocage d'activité et la dernière sanction : tout à zéro au 20/12/2026), sur un refus d'ouverture inattendu (un stock vidé entre-temps par une ouverture sur le site finit seulement le passage), une session refusée ou un `403 automation_limit`. Ces arrêts sortent avec le code 4, que systemd ne relance pas. Une erreur passagère (serveur) est relancée 15 min plus tard.

### Un seul tag par carte

Toutes les cartes ont **au plus un tag**, sauf `GUERRE` (partie Bataille) et `Animée` qui peuvent se superposer à n'importe quel autre. Les autres scripts ne les touchent jamais, et ils ne comptent pas : une carte `Animée` reçoit son thème, son palier ou son `Tri` comme les autres. Ordre de priorité : ton tag posé à la main (thème ou autre), puis le thème automatique (SR, UR et L), puis `Tri · …` et `Prix …`.

- Les scripts (`discard`, `tiers`, `no_sales`, `watch`, `themes`) **n'ajoutent rien** à une carte qui a déjà un autre tag.
- Les tags `Tri` et `Prix` se remplacent entre eux (une carte qui change de prix change de palier ou de Tri). Une carte dont le prix tombe sous 75 perd son palier et passe en `Tri · discard` ; un favori, un shiny ou une carte en échange perd seulement son palier. Un thème automatique remplace le palier de prix ou le `Tri` de la carte : le résultat ne dépend pas de l'ordre de passage des scripts.
- `wikimasters_clean.py` applique la règle aux cartes déjà taguées : une carte avec un thème (ou un tag à toi) **et** un palier ou un `Tri` perd le palier et le `Tri`. Les cas à trancher (deux thèmes, `Tri` + palier) sont seulement listés.

```bash
python wikimasters_clean.py                        # simulation : liste les doublons, CSV dans exports/
python wikimasters_clean.py --apply --limit 2      # test réel sur 2 cartes
python wikimasters_clean.py --apply                # nettoyage complet (retraits groupés)
```

## Sur un serveur : surveillance continue

`wikimasters_watch.py` ne traite que les cartes obtenues depuis son dernier passage (packs, récompenses…). Une carte reconnue par `themes.json` reçoit son thème, sans requête de prix. Les autres reçoivent directement `Tri · discard`, leur palier ou, pour une SR, UR ou L sans vente, `Tri · jamais vendu`, avec les mêmes protections que les autres scripts. Lancé toutes les heures, il tague les nouvelles cartes peu après leur arrivée. Il lui faut une requête de prix par carte non classée par thème, et les tags sont posés par lots de 50 en une seule requête (`--batch` pour changer, `--batch 1` pour écrire carte par carte ; si le site refuse un lot, il retombe sur l’écriture carte par carte). Le discard écrit lui aussi par lots de 50. Au plafond de 10 requêtes par minute, ça fait près de 600 cartes par heure, de quoi suivre un compte PRO qui ouvre tous ses paquets (environ 100 cartes par heure). Il met ensuite à jour `Animée` sur toute la collection (voir [Cartes animées](#cartes-animées)).

```bash
python wikimasters_watch.py                                   # simulation, cartes des dernières 24 h au 1er passage
python wikimasters_watch.py --apply --auto-refresh --notify   # vrai passage, avec résumé envoyé
```

Les prix bougent : un passage complet régulier (`run_wikimasters.py`) reste utile pour mettre à jour les paliers et retirer `Tri · jamais vendu` des cartes vendues depuis. Compte environ 13 h pour 7000 cartes, un peu plus si la surveillance tourne en même temps : les deux se partagent les 10 requêtes par minute.

### Notifications

Avec `--notify`, le résumé de chaque passage part sur ntfy et/ou Discord, selon ce qui est rempli dans `.env` :

```bash
NTFY_SERVER="https://ntfy.sh"         # ou ton serveur ntfy
NTFY_TOPIC="un-sujet-difficile-a-deviner"
NTFY_TOKEN=""                         # si ton serveur demande une authentification
DISCORD_WEBHOOK_URL=""                # Paramètres du salon → Intégrations → Webhooks
```

Une session expirée ou un arrêt imprévu est aussi notifié, pour que la surveillance ne s'arrête pas en silence.

### Installation avec systemd

Le dossier `deploy/` contient les unités :

| Unité | Rôle |
|---|---|
| `wikimasters-watch.timer` | lance `wikimasters_watch.py` toutes les heures |
| `wikimasters-full.timer` | lance le passage complet chaque dimanche à 1 h |
| `wikimasters-paquets.service` | ouverture automatique des paquets, en continu |
| `wikimasters-vente.service` | mise en vente automatique, en continu |

```bash
sudo mkdir -p /opt/wikimasters && sudo cp -r *.py themes.json requirements.txt deploy /opt/wikimasters/
sudo python3 -m venv /opt/wikimasters/.venv && sudo /opt/wikimasters/.venv/bin/pip install -r /opt/wikimasters/requirements.txt
sudo install -m 600 .env /etc/wikimasters.env    # ajoute WM_DATA_DIR=/var/lib/wikimasters
sudo cp deploy/wikimasters-* /etc/systemd/system/ && sudo systemctl daemon-reload
sudo install -m 755 deploy/wm-valeur /usr/local/bin/   # wm-valeur : valeur des cartes à thème
sudo install -m 755 deploy/wm-recap /usr/local/bin/    # wm-recap : cartes tirées par l'ouverture automatique
sudo systemctl enable --now wikimasters-watch.timer wikimasters-full.timer
sudo systemctl enable --now wikimasters-paquets wikimasters-vente   # ouverture et vente automatiques
journalctl -u wikimasters-watch -f                # suivre les passages
```

La session, le cache et les rapports vont dans `/var/lib/wikimasters` (`WM_DATA_DIR`). Le serveur doit avoir **sa propre session** : ne lance pas en parallèle les scripts avec `--auto-refresh` sur un autre ordinateur avec le même cookie, sinon le site vous déconnecte tous les deux.

## Rapports

Chaque passage écrit un CSV dans `exports/` (séparateur `;`, s'ouvre dans Excel ou LibreOffice) : une ligne par carte avec son prix moyen, la décision (`discard`, `tag`, `untag`, `keep`, `skip`, `error`) et la raison.

## En cas de problème

| Message | Que faire |
|---|---|
| `WM_COOKIE et SUPABASE_APIKEY doivent être définis` | `.env` manquant ou vide : voir [Configuration](#configuration). |
| `401` / `403`, ou `renouvellement refusé` | Session expirée ou coupée : refais les étapes 1, 2 et 4 de la configuration. |
| `Tag '…' introuvable` | Relance avec `--create-tags`, ou crée le tag dans le jeu. |
| `429 … nouvel essai dans N s` | Le site limite : tous les scripts attendent (10, 20, 40, 80, 160 s, ou le `Retry-After` du site s'il est plus long) puis renvoient la même requête. Rien à faire. |
| `429 … encore après 6 essais` | Le site limite depuis plusieurs minutes : attends un peu, ou augmente `--delay` (pause minimale entre deux requêtes d'un script). |
| `Erreurs serveur ou réseau … arrêt propre` | Site saturé ou connexion coupée : relance plus tard, le travail déjà fait est gardé. |

## Fichiers

| Fichier | Rôle |
|---|---|
| `run_wikimasters.py` | lanceur : thèmes, `Tri · discard`, paliers, `Tri · jamais vendu`, `Animée`, relevé de valeur, anti-veille |
| `wikimasters_discard.py` | tag `Tri · discard` des cartes bon marché |
| `wikimasters_tiers.py` | tags de palier de prix |
| `wikimasters_no_sales.py` | tag `Tri · jamais vendu` des SR, UR et L sans vente |
| `wikimasters_animated.py` | tag `Animée` des cartes dont l'image est un GIF animé |
| `wikimasters_themes.py` | tags de thème (Personnalités, Lieux, Médias…) d'après la description des cartes ; ils gagnent sur Tri et Prix |
| `wikimasters_valeur.py` | relevé et affichage du prix des cartes à thème (aucun tag modifié) |
| `wikimasters_jeter.py` | discard sur le site des cartes `Tri · discard` (C par défaut), sans retour |
| `wikimasters_paquets.py` | ouverture automatique des paquets : tout la nuit, au stock plein le jour |
| `wikimasters_recap.py` | récap des cartes tirées par l'ouverture automatique (aucune requête) |
| `wikimasters_vente.py` | mise en vente automatique des cartes à palier, les plus chères d'abord |
| `wikimasters_clean.py` | applique « un seul tag par carte » aux cartes déjà taguées (retire palier et Tri en trop) |
| `themes.json` | règles de classement par thème, modifiables |
| `wikimasters_watch.py` | tags des cartes obtenues depuis le dernier passage, avec notifications |
| `deploy/` | unités systemd pour un serveur |
| `wikimasters_common.py` | code partagé : connexion, cache des prix, appels au site |
| `.env` | ta configuration (secrète, non versionnée) |
| `.wm_session.json`, `.wm_rate`, `price_cache.json`, `value_cache.json`, `valeur.json`, `anim_cache.json`, `watch_state.json`, `no_sales_state.json`, `packs_log.jsonl`, `paquets_state.json`, `vente_state.json`, `vente_log.jsonl`, `exports/` | créés par les scripts, non versionnés |

## Licence

[MIT](LICENSE) : libre d'utiliser, modifier et partager, sans garantie.
