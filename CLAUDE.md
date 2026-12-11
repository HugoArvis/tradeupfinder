# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Code, commentaires et commits en français : sans accents dans le code Python,
avec accents dans la documentation.

Ce fichier ne porte que ce qui **ne se déduit pas** du code : pièges
d'environnement, règles du domaine issues de bugs mesurés, contraintes des API.
Le reste vit ailleurs et n'a pas à être dupliqué ici — objectif, installation,
état d'avancement et limites de modélisation dans `README.md`, mode d'emploi pas
à pas dans `GUIDE.md`, travail restant dans le ClickUp du projet.

## Début de session

Avant toute autre chose, consulter le ClickUp du projet et relever les tâches
ajoutées depuis la dernière session.

Les traiter **une par une**, jamais en parallèle.

Après chaque tâche terminée, faire un retour dans la conversation : ce qui a été
fait, comment, et ce qui a été vérifié.

Si le serveur MCP ClickUp est injoignable, le dire et demander quoi faire — ne
jamais sauter la vérification en silence.

## Flux de travail

Trois branches, trois rôles : `main` porte la version du projet, `dev` intègre
ce qui est relu, et **chaque feature a sa propre branche**. Ne jamais commiter
directement sur `main` ni sur `dev` — vérifier la branche courante avant le
premier commit, pas après.

Une feature terminée se pousse (`git push -u origin <branche>`) puis s'ouvre en
**pull request avec `dev` pour base**. La relecture est faite par une **autre
instance de Claude**, précisément pour qu'elle ne soit pas biaisée par le
travail relu : `/code-review ultra <PR#>`. C'est une commande déclenchée par
l'utilisateur et facturée — l'instance auteure ne peut pas la lancer elle-même,
elle donne le numéro de PR et s'arrête là. Le merge est accepté par
l'utilisateur.

Ce détour n'est pas une formalité : les bugs les plus coûteux du projet
— devises mélangées dans le balayage, `median_price` retenu sur un volume de 1,
`SEUIL_PROFITABLE` disparu du JavaScript — ont tous été attrapés par
l'utilisateur en lisant un résultat, jamais par l'instance qui venait de les
écrire.

Chaque pull request déclenche le workflow `Tests` (pyflakes, pytest,
`check_js`, sous Python 3.11 et 3.14). Il ne touche à aucune API : le dépôt est
public, et ses journaux d'exécution aussi — un balayage réel y exposerait les
contrats rentables. Un workflow rouge se corrige avant de demander la relecture.

`gh` n'est pas installé sur la machine de développement. À défaut, l'URL
`https://github.com/HugoArvis/tradeupfinder/compare/dev...<branche>?expand=1`
ouvre la pull request avec la bonne base.

## Commandes

```bash
python -m pip install -e ".[dev]"     # `pip` seul vise Python 3.9, pas 3.11
python -m scripts.build_db            # (re)construit data/collections.json
python -m pytest -q                   # ~400 tests, < 15 s
python -m pytest tests/test_core.py -k probabilites
python scripts/check_js.py            # apres toute retouche du JS de web.py
python -m tradeupfinder.web                 # application locale, port 8765
python -m tradeupfinder.cli plan "The Bank Collection" --rarity industrial --html
python -m tradeupfinder.cli verify --collection "The Bank Collection" --rarity industrial
python -m tradeupfinder.cli orders --rarity mil-spec   # prix d'ordre d'achat a placer
python -m tradeupfinder.cli daily --rarity industrial  # passage quotidien, code 10 si actionnable
```

Le raccourci `tradeupfinder` n'est pas dans le `PATH` : passer par `python -m tradeupfinder.cli`.

## Environnement

- Les noms de skins contiennent `|`, ce qui casse `python -c` sous PowerShell.
  Passer par un fichier de script.
- Les heredocs bash transforment les `\n` des chaînes Python en vrais sauts de
  ligne (`SyntaxError: unterminated string literal`). Utiliser l'outil Edit pour
  du code contenant des échappements.
- `/tmp` ne désigne pas le même dossier pour Python (Windows) et bash (Git Bash).
- Un script de patch doit vérifier `assert motif in source` avant de remplacer :
  `str.replace` ne signale pas un motif absent.

## Architecture

`ev.evaluate()` ne connaît aucune marketplace : il dépend du protocole
`PriceLookup`. D'où deux chaînes distinctes qu'il ne faut pas confondre.

| | `scan` | `plan` |
|---|---|---|
| Source | Steam ou CSFloat (`MarketPricer`) | achat et revente CSFloat par défaut (`plan.CSFloatPricer`) |
| Prix | un par palier d'usure | annonces réelles |
| Float | supposé (`--float-pct`) | exact |
| Sélection | avec répétition | 0/1, une annonce est unique |
| Usage | explorer sans clé API | **exécuter** |

Un panier issu de `scan` n'est pas achetable tel quel.

`scan` choisit indépendamment son marché d'achat (`--buy-market`) et de revente
(`--sell-market`). Les deux exigent `--currency USD` côté CSFloat, et une seule
instance `CSFloat` est partagée : deux rate-limiters doubleraient le débit réel.
Un `scan` entièrement CSFloat coûte une cotation par objet et par palier —
réservé à quelques collections, `plan` ne cote que ce qu'il achète.

Si une source expose `sell_net_at_float(...)`, `evaluate()` l'utilise au lieu de
`sell_net()` — point d'extension pour une valorisation sensible au float.

**L'EV est constante par morceaux** en fonction de la moyenne des floats
d'entrée : elle ne saute qu'aux frontières d'usure. `wear.wear_breakpoints()`
les calcule, l'optimiseur évalue un point par palier au lieu d'échantillonner.
`plan` fait de même (`_points_a_tester`) : la valeur d'une sortie ne dépend que
de son palier, la prime de bas float étant ignorée. Il ajoutait autrefois un
point au float de chaque annonce de sortie, ce qui obligeait à lire **toutes**
les usures de **toutes** les sorties — 8 % des lectures en médiane, 20 % au
plus, sur un faux carnet des 88 collections Mil-Spec — et plafonnait les points
à 60 en en jetant au hasard, frontières d'usure comprises.

**La tolérance de float se mesure à la vraie frontière**, pas à la limite
donnée à la sélection : le panier le moins cher sous une limite peut tomber un
palier plus bas, sa falaise est alors plus proche (`_distance_a_la_falaise`).
Sur le même faux carnet, l'ancien calcul affichait une tolérance fausse sur
18 des 21 plans qui ont changé, presque toujours trop rassurante — 0,027
annoncé pour 0,001 réel —, et 15 de ces paniers étaient sous la marge de
0,005. Ces paniers ne sont pas écartés : la sélection ne rend que le moins
cher sous une limite, les écarter ferait perdre des paniers valables du même
palier. Ils sont annoncés tels qu'ils sont.
La sélection sous contrainte de float est une DP sur frontière de Pareto
(`generator._extend_frontier`, `cheapest_unique_selection`).

## Règles du domaine

Chacune vient d'un bug mesuré ; les tests les verrouillent.

**Probabilité d'une sortie** : on tire un ticket (une entrée), ce qui désigne
une collection, puis un skin uniformément dedans.

    P(collection C)       = n_C / N
    P(un skin donné de C) = n_C / (N × k_C)

La part d'une collection ne dépend **que de ses entrées** : cinq entrées de The
Bank Collection donnent 50 % de chances d'une sortie Bank, qu'elle ait deux
sorties ou dix. Son nombre de sorties ne fait que répartir cette part — une
collection à peu de sorties concentre la sienne, chaque skin y vaut donc plus.

*Corrigé en septembre 2026*, sur l'indication d'un guide vidéo. Le projet
pondérait auparavant la part de chaque collection par son nombre de sorties
(`n_C / Σ n_C'×k_C'`) : sur « 9 entrées d'une collection à 2 sorties + 1 entrée
d'une à 1 sortie », cela donnait 94,7 / 5,3 au lieu de **90 / 10** — soit la
moitié de sa vraie part pour la collection intruse, celle qu'on ajoute justement
pour diluer. Les deux formules coïncident exactement en mono-collection (toutes
deux donnent `1/k`), ce qui a rendu l'erreur invisible sur tous les contrats
recommandés jusque-là.

**Une collection sans sortie sort du dénominateur.** Ses entrées sont du coût
pur ; les compter ferait une masse totale inférieure à 1.

**Profitabilité = `EV / coût`, où 1,0 est le point mort** — convention des
guides et calculateurs publics, exposée par `TradeUpResult.profitability` et
`GoldPlan.profitability`. Un contrat annoncé « à 40 % » rend 40 centimes par
euro engagé : il en détruit 60. C'est `1 + roi`, mais comparer un chiffre du
projet à celui d'une vidéo exige la même convention, sans quoi on compare 10
à 110.

**Le float cap de la SORTIE décide de la difficulté**, pas celui de l'entrée.
Une sortie plafonnée à 0,08 passe en Factory New tant que la moyenne d'entrée
reste sous 0,875 — presque n'importe quelle entrée suffit. Une sortie allant
jusqu'à 1,00 exige une moyenne sous 0,07, donc un tri annonce par annonce.
`Collection.factory_new_threshold()` calcule ce seuil **sans aucune cotation**,
et `collections` l'affiche : c'est un critère de sourcing gratuit qui dit où
chercher. Contraste mesuré sur la base réelle — Aztec 0,875 contre Nuke 0,014,
deux collections à sortie unique pourtant.

**Ce n'est plus vrai : Steam price le float lui aussi.** Mesuré le
20 septembre 2026 sur la G3SG1 Green Apple (FN) : **0,19 € au palier, 0,48 €
sous 0,026** de float, soit **+153 %**. Les extensions de lecture de float sont
assez répandues pour que les vendeurs l'intègrent. L'inefficience sur laquelle
reposait toute la stratégie de tri a disparu, et avec elle la légitimité de
`--float-model fixed` : il suppose qu'un bas float est gratuit.

Conséquence directe, mesurée le même jour sur The Bank Collection en
Industrial : `scan` annonçait **148 %**, `plan` sur 356 annonces réelles
donnait **−0,3 %**. Ce n'est pas une imprécision, c'est un renversement. D'où
l'étape `daily --confirm` : un chiffre de `scan` est une **piste**, seul un
chiffre de `plan` engage. `Ligne.actionnable` exige désormais **trois**
conditions — confirmé par `plan`, au-dessus du point mort, prix de moins de
24 h.

Le paragraphe ci-dessous décrit l'état antérieur, conservé parce qu'il explique
d'où vient le modèle `fixed` :

**Sur Steam, le prix ne dépendait pas du float** : il n'apparaît pas dans la liste,
il faut inspecter chaque annonce. Les vendeurs ne le pricent donc pas, et un bas
float s'y obtient au prix du palier — c'est l'inefficience que la stratégie de
tri exploite. Sur **CSFloat**, le float est visible et pricé : la prime y est
réelle (P250 Kintsugi 22,62 € au palier, 40,27 € sous 0,0105). D'où le choix du
modèle de float : `fixed` est légitime si l'on trie les annonces Steam,
`random` si l'on achète sans regarder.

**L'écart entre les deux modèles décide du verdict**, il ne le nuance pas.
Mesuré le 20 septembre 2026 sur le même cache Industrial : Bank **96 % en
`random` contre 158 % en `fixed`**, Italy 93 % contre 120 %, Train 17 % contre
76 %. Deux contrats passent le point mort en changeant ce seul réglage. Choisir
le modèle revient donc à choisir la méthode d'approvisionnement, et se tromper
de modèle rend le classement entier inutilisable. `daily` est par défaut en
`fixed`, la stratégie visée étant le tri d'annonces Steam.

Ce que `fixed` ne facture pas : **la recherche**. Viser `--float-pct 0.15`
suppose de trouver dix annonces dans le premier sixième du palier, donc d'en
inspecter beaucoup plus — le float n'étant pas affiché dans la liste Steam. Ce
coût est en temps, pas en argent, et n'apparaît dans aucun chiffre du modèle.

**Float de sortie** : moyenne des floats **normalisés** — chaque entrée ramenée
à `(float − min_skin) / (max_skin − min_skin)` — puis remappée sur le range du
skin de **sortie**. Moyenner les floats affichés est faux : sur un contrat réel,
0,0789 de moyenne affichée valait 0,4011 en normalisé et a produit du Minimal
Wear là où le calcul annonçait Factory New.

**Exclure les objets stickés de la valorisation** — une sortie de contrat naît
nue. Les compter valorisait une Five-SeveN Candy Apple 582 USD contre 85 réels.
La règle vaut pour les **deux** sources CSFloat (`plan.CSFloatPricer` et
`pricing.csfloat`), et impose d'examiner 50 annonces, pas 10 : sur l'AK-47
Redline (FT), les dix moins chères sont toutes stickées — 3 nues sur 50. La
fenêtre est un paramètre de requête, elle ne coûte aucun quota.

**CSFloat ne donne le volume que sur demande** (`--csfloat-volume`), via un
appel `/history/{nom}/graph` qui **double** la consommation de quota. Sans lui,
`--min-volume` ne filtre rien et la capacité d'exécution reste « inconnue » —
silencieusement.

**Une sortie se valorise sur le marche ou on la VEND, nette de ses frais.**
`plan` achète sur CSFloat et revend sur Steam : `CSFloatPricer` reçoit un
`sell_source` et son `FeeModel`. Le valoriser au prix CSFloat moins 2 %
supposait qu'on revend là où l'on a acheté — mesuré sur les 383 sorties
Mil-Spec cotées, Steam prélève **13,2 %** en moyenne et **23,2 %** entre 0,05
et 0,10 €. Deux conséquences que le code tire de lui-même : `sell_net_at_float`
cesse d'être sensible au float (Steam ne le price pas, viser 0,001 plutôt que
0,06 n'achète rien), et les paliers de prix CSFloat des sorties sortent de
`_breakpoints_avec_annonces` — les coter devenait une dépense de quota sans
objet. Les deux côtés sont cotés en **USD** : mélanger les devises donne un
nombre qui ressemble à un profit sans en être un.

**Le prix DEMANDE n'est pas le prix NEGOCIE.** `lowest_price` est la plus
basse annonce en cours, `median_price` la mediane des ventes recentes.
`--price-basis sales` (et `sell_basis` cote `plan`, ou c'est le defaut)
raisonne sur le second, via `Quote.realised_reference()`. L'ecart coupe dans
les deux sens — mesuré sur le contrat Bank le 19 septembre 2026 : entrée
G3SG1 Green Apple (MW) **0,09 vendu contre 0,11 demandé** (−18 %), sortie
CZ75-Auto Tuxedo (FT) 0,24 contre 0,28, mais Galil Tuxedo (FT) 0,91 contre
0,88. Le contrat passe de **81,5 % à 100 %** de profitabilité, tout l'écart
venant de l'entrée.

Deux limites qui interdisent d'en faire le défaut partout :
- viser le prix négocié à l'ACHAT suppose un **ordre d'achat** qui attend
  d'être servi. On ne clique pas sur une annonce à 0,09 quand la moins chère
  est à 0,11 — c'est ce que la méthode échange contre son gain ;
- c'est **instable** sur les petits montants. Le même contrat donnait 100 %
  sur le cache de la veille et 87,3 % re-coté le lendemain, l'écart de 18 %
  sur l'entrée ayant disparu. À 1 € de mise, un centime vaut 10 points.

`market/pricehistory/` (la vraie moyenne sur 7 jours) répond **HTTP 400 sans
session Steam connectée** : la médiane des ventes récentes est le meilleur
substitut automatisable.

**Aucune prime de bas float dans le calcul** — elle existe (+40 %) mais ce sont
des prix demandés, rien ne dit qu'ils se concluent. Retenir la moins chère
annonce nue du palier.

**Sur CSFloat, la sortie vaut le plus bas entre l'annonce et les ventes.**
`_revaloriser_sur_ventes` plafonne, une fois le panier choisi, la valeur de
chaque sortie à la médiane de ses ventes récentes — jamais à la hausse, et
seulement à partir de **5 ventes observées** (`VENTES_MIN`), pour ne pas
refaire l'erreur d'une médiane sur un volume de 1. Aucune requête de plus : ces
ventes sont déjà lues pour la liquidité. La sélection n'est pas refaite, seul
le chiffre annoncé devient plus prudent ; `Plan.sur_ventes` compte les sorties
abaissées. Origine : le guide 2026 de slyk (« ajuster les prix de sortie aux
ventes récentes, pas aux annonces »), et le contrat Overpass annoncé à 131 %
puis 107 %, arrivé à l'équilibre.

**Le plafond se lit près du float de la sortie, pas sur tout le palier**
(`CSFloatPricer.prix_vendu_pres`, les `VENTES_PROCHES` = 7 ventes nues les plus
proches). Mesuré le 11 décembre 2026 sur 30 sorties de plans Mil-Spec, 40
ventes conclues chacune : le premier quart du palier se **vend** 62 % plus cher
en Factory New, 35 % en Field-Tested, rien en Well-Worn — la prime de bas
float n'est plus seulement un prix demandé. Mais un plan prend le panier le
moins cher qui atteint juste le palier : ses sorties tombent en **haut** du
palier (position médiane 0,92, 2 sur 30 dans le premier quart), là où les
ventes sont les plus basses. La médiane du palier y surestimait la sortie
jusqu'à 20 % (MP5-SD | Gauss, Factory New ; P90 | Randy Rush −13 %).
Conséquence pour la stratégie : la prime existe, mais nos contrats ne la
touchent pas ; il n'y a pas de marge cachée dans la valorisation actuelle.
Viser le bas du palier serait un autre contrat, aux entrées plus chères.

**Une sortie qui se vend moins d'une fois par jour se brade.** Les mêmes ventes
lues pour la liquidité signalent, sans requête de plus, chaque sortie d'au
moins 10 % de probabilité (`PROBA_SORTIE_SIGNIFICATIVE`) vendue moins d'une
fois par jour (`VENTES_JOUR_MIN`) : `Plan.sorties_peu_liquides`, alerte
« Revente lente » dans l'application, marqueur `[REVENTE LENTE xN]` dans
`sweep`. Le chiffre n'est pas corrigé — on ne sait pas de combien la décote
d'une revente pressée dépasse les ~8 % mesurés —, il est annoncé. Une sortie
improbable n'est pas signalée, une sortie sans données de ventes non plus :
inconnu n'est pas lent.

**Un prix qui vient de flamber retombe.** `/history/{nom}/graph` rend tout
l'historique, du jour le plus récent au plus ancien (1 989 jours pour l'AK-47
Redline) : lire 30 jours plutôt que 7 ne coûte rien. Mesuré le
4 novembre 2026 sur 16 sorties de plans récents, en rejouant 6 062 dates : le
rapport des 3 derniers jours de vente aux jours 8 à 30 vaut −1,6 % en médiane,
et dix jours plus tard le prix a bougé de **−0,8 %** sans hausse, **−7 %**
après une hausse de 15 à 25 %, **−23 %** au-delà. D'où `HAUSSE_MAX` (15 %),
`Plan.sorties_en_hausse`, l'alerte « Prix gonflé » et `[PRIX GONFLE xN]`.
Deux pièges : `avg_price` mélange ventes stickées et nues — une moyenne
journalière isolée double d'un jour à l'autre, d'où des **médianes** de jours
(`hausse_recente`) ; et les « jours » sont ceux qui ont eu des ventes, pas le
calendrier.

**Mais l'ignorer à l'ACHAT rend `scan` systématiquement optimiste**, et cette
asymétrie est dangereuse : l'ignorer à la revente est prudent, l'ignorer à
l'achat ne l'est pas. `build_options` retient le prix du palier tout en visant
un float à `--float-pct` du bas — or un bas float coûte plus cher que le palier,
quand il existe. Mesuré sur The Dead Hand Collection : `scan` proposait 5×
P250 Kintsugi (FN) à 22,62 € sous 0,0105 de float ; sur CSFloat il n'en existait
**qu'une seule** parmi 49 annonces nues, à **40,27 €** — 78 % de plus. Le contrat
passait de +20 € annoncés à ~−93 € réels.

Conséquence : `scan` sert à **pré-filtrer**, jamais à décider. Seul `plan`, qui
lit des annonces réelles avec leurs floats et leurs prix, donne un chiffre
opposable — et plus `--float-pct` est bas, plus l'écart se creuse.

**Le prix affiché n'est pas ce qu'on encaisse.** Un contrat annoncé à +0,37 € a
fini à −0,02 € : la valorisation était juste à 3 % près, mais la revente s'est
faite 33 % sous le marché. `/history/{nom}/graph` donne les ventes par jour,
`/history/{nom}/sales` les transactions réelles — `CSFloatPricer.sales_stats()`
les expose pour dire combien de temps une revente prendra.

C'est le facteur **dominant**, devant le choix de stratégie. Mesuré sur quatre
collections Mil-Spec aux prix d'ordre : le gain s'annule autour de **18 % de
décote de revente**, que le contrat gagne 100 % du temps ou 51 % du temps — le
seuil est le même (18,8 % pour Bank, 18,1 % pour Fracture). Or le seul contrat
réellement exécuté du projet a subi 33 %. Tant que sa propre décote n'est pas
mesurée, arbitrer entre un contrat sûr et un contrat répété revient à comparer
deux nombres dont le troisième décide.

**Mélanger deux collections est possible mais gagne rarement**
(`scan --max-collections 2` ; `plan` et `inventory` restent mono-collection).
À paliers de sortie fixes, l'EV brute vaut `(n_A·V_A + n_B·V_B) / (n_A·k_A +
n_B·k_B)` : une homographie de la répartition, donc **monotone** — son maximum
est à une borne, c'est-à-dire en mono-collection. Un mélange ne peut donc gagner
que par le **coût** des entrées, jamais par la valeur des sorties. La monotonie
tombe seulement quand la répartition change le palier d'usure atteignable.

Mesuré sur 10 collections Mil-Spec entièrement cotées : 405 recettes mixtes
évaluées, meilleure à **+1,17** contre **+1,38** en mono — et cette meilleure
mixte n'est qu'un « 9× Fracture + 1× Recoil », soit le mono dilué. Taux de
contrats rentables : 20 % en mono, 5,7 % en mixte.

Le seul mélange gagnant de l'échantillon illustre pourquoi le défaut est
`risk_adjusted` et non l'EV brute — *9× Bank + 1× Lake* contre *10× Bank* :
profit +0,99 contre +0,97 et ROI 6,4 % contre 5,6 %, mais **pire cas 0,82 au
lieu de 18,19** et P(gain) 90 % au lieu de 100 %. Soit 0,02 € d'espérance
achetés au prix d'une perte de 16,40 € une fois sur dix.

**Sur annonces réelles, un mélange peut transformer deux perdants en
gagnant** — ce que la mesure `scan` ne pouvait pas voir, faute de floats
réels. `plan --remplissage` (`build_plan_mixte`) teste chaque palier des
sorties des deux collections et chaque répartition de 1 à 10 entrées
principales, avec une sélection exacte (`combiner_fronts`). Mesuré le
26 octobre 2026 sur les 15 paires de 6 collections Mil-Spec proches du point
mort, 247 requêtes CSFloat :

| paire | mono A / mono B | meilleur mélange | P(gain) |
|---|---|---|---|
| Boreal + 2018 Nuke | −0,05 / −0,05 € | **+0,52 €** (4/6), 106 % | 20 % |
| Boreal + 2021 Mirage | −0,05 / −2,14 € | **+0,30 €** (7/3), 105 % | 30 % |
| Achroma + Boreal | +0,09 / −0,05 € | +0,17 € (7/3), 110 % | 35 % |
| 12 autres | — | mono, ou ±0,03 € | — |

Trois paires sur quinze font mieux que leurs deux contrats mono, dont deux
avec deux monos perdants. Mais les gains restent de quelques dizaines de
centimes, à faible probabilité de gain (20 à 35 %), et aucun mélange ne passe
les 115 % : le meilleur contrat du jour restait un mono (Ascent, 114 %,
P(gain) 50 %). La règle « monotone, maximum en mono » tient à paliers fixes ;
c'est exactement là où le remplissage change le palier qu'elle tombe.

D'où les mélanges dans `sweep`, au moindre coût de quota : chaque annonce lue
reste en mémoire le temps du passage (`SourceMemorisee`), et une collection à
95 % ou plus (`SEUIL_MELANGE`) est essayée avec celles du même passage qui le
sont aussi (`melanges_gagnants`). Seules leurs sorties encore jamais cotées
coûtent des requêtes. Un mélange n'est enregistré que s'il bat ses deux monos
d'au moins 0,05 $ (`GAIN_MIN_MELANGE`), sous l'identifiant `a+b` : il ne
compte pas comme collection calculée, et l'application l'affiche comme un
contrat à part. Un refus de quota pendant les essais les arrête sans pause —
le mono suivant la fera. Le balayage de l'application, lui, reste mono.

**`all_outcomes_profitable` prime sur le nombre de sorties** — trois issues
toutes rentables valent mieux qu'une issue unique au gain marginal. D'où le
classement : `scoring.sort_key` renvoie un **tuple** (probabilité puis gain pour
`safety`), là où `score()` encodait ce départage en `proba × 1000 + profit` —
exact sur les montants du projet, faux au-delà de 1000. Les quatre critères sont
partagés par `scan --rank`, `inventory --rank` et les deux listes de
l'application web, qui reclassent **côté client** : réordonner des contrats déjà
calculés ne doit rien recoûter en quota.

**Mais reclasser ne retrouve pas un panier jeté.** `build_plan` teste chaque
palier d'usure des sorties et n'en garde **qu'un** par collection : celui du
meilleur gain espéré. Or ce panier vise souvent une sortie rare et chère au
prix d'une sortie perdante, quand un palier voisin rendait toutes les sorties
gagnantes pour une espérance plus faible. Ce second panier était calculé puis
jeté : aucun classement en aval ne pouvait le faire apparaître. D'où
l'`objectif` de la sélection (`plan.OBJECTIFS`), choisi au lancement —
`plan --objectif pire-cas`, `sweep --objectif pire-cas`,
`python -m tradeupfinder.web --objectif pire-cas` : `"pire_cas"` retient le
meilleur **rendement de la pire sortie** (`Plan.worst_roi`), puis l'espérance à
égalité, et les mélanges ne sont gardés que s'ils battent leurs monos sur ce
même pire cas. Un rendement plutôt qu'un montant : le panier le plus cher a
souvent le meilleur pire cas en euros et le moins bon par euro engagé.

Deux limites : la sélection compare les paliers **avant**
`_revaloriser_sur_ventes`, qui peut encore abaisser une sortie — le chiffre
affiché reste celui d'après ; et `MARGE_PIRE_CAS` (10 %) n'est qu'un seuil
d'alerte (`[SUR SERRE]` dans `sweep`), car le pire cas est net des frais et de
la décote de sécurité, mais pas de la décote de revente réelle (~8 % sur
l'Arabesque) ni de deux semaines de dérive. Un mélange n'est retenu que s'il
bat ses monos sur le **rendement** de la pire sortie — le critère qui a choisi
les monos — et de 0,05 $ au moins sur son montant. Le journal ne rend que les
plans de l'objectif demandé (`objectif=` de `last_swept`, `recent_plans`,
`latest_profitable`) : un plan `ev` pris pour déjà calculé ferait sauter la
collection à un balayage `pire_cas`. Un plan sans le champ est un plan `ev`,
pas une inconnue — c'était le seul objectif.

**Un ordre d'achat ne subit pas le prix, il le fixe** — d'où la commande
`orders`, qui renverse le calcul : au lieu de `profit = EV − coût(marché)`, elle
résout `budget = EV / (1 + rendement visé)` et en déduit le prix maximal de
chaque entrée. La valeur de la sortie ne dépend pas de ce qu'on a payé les
entrées, donc elle se calcule une fois et le reste suit.

Trois contraintes que ce mode ne doit pas perdre de vue :
- le float est **subi** (`float_model="random"` imposé) : un ordre ne filtre
  aucune annonce, viser un bas float serait mentir ;
- la probabilité de gain se calcule **au prix d'ordre**, pas au prix du marché.
  Mesuré sur The Bank Collection en Mil-Spec : 0 % de chances de gagner au prix
  demandé, **100 % avec 32 % de rabais**. Afficher la probabilité du marché à
  côté d'un budget réduit donnait deux lignes contradictoires ;
- un ordre trop bas n'est jamais servi. `max_discount` (35 %) écarte ces cas au
  lieu de les présenter comme des occasions, et `STEAM_MIN_PRICE` (0,03) marque
  ceux qu'aucun rabais ne peut sauver.

**Mais 35 % est très au-delà de ce que Steam sert.** Test réel : deux ordres
posés fin septembre 2026 sur les entrées du contrat Arabesque, relevés le
12 octobre — **zéro exécution en 14 jours** :

| ordre | prix | plus basse annonce | médiane | écart | ventes / 24 h |
|---|---|---|---|---|---|
| FAMAS \| Snake Song (WW) × 12 | 0,19 € | 0,28 € | 0,26 € | −32 % | 62 à 112 |
| Sawed-Off \| Lunar Wyrm (FT) × 8 | 0,25 € | 0,38 € | 0,38 € | −34 % | 105 à 146 |

Plus d'un millier de ventes sont passées pendant ce temps sans en toucher
aucun. Un vendeur pressé sert **l'ordre le plus haut**, et la file au-dessus
de ces prix les absorbe tous.

Ce qui rend le résultat lisible : ces prix d'ordre valent à peu près le prix
**CSFloat** du même objet (0,20 $ et 0,29 $ le même jour). Un ordre à −30 %
revient à demander à un vendeur Steam de céder au prix d'un marché retirable,
alors que l'argent Steam vaut moins — rien ne l'y pousse. Sur un objet liquide,
un ordre n'est servi que **quelques centimes sous la plus basse annonce** : il
épargne la surveillance, pas de la marge. `max_discount` doit donc descendre
nettement, et le prix du meilleur ordre (`highest_buy_order`) devenir la
référence — il n'est lisible qu'à la main tant que les `item_nameid` manquent.

**Sur CSFloat, un ordre d'achat avec filtre de float se remplit en quelques
jours.** Test réel lancé le 14 octobre 2026 pour le contrat Overpass 2024
(Mil-Spec), deux ordres de 10 exemplaires à 0,13 €, le prix au-delà duquel le
contrat ne rapportait plus — soit le niveau du meilleur ordre déjà posé, pas
en dessous :

| ordre | filtre de float | reçus | délai |
|---|---|---|---|
| Galil AR \| Metallic Squeezer (FT) | 0,15 – 0,308, presque tout le palier | **10/10** | **≈ 3,5 jours** (84 h) |
| Nova \| Wurst Hölle (BS) | 0,45 – 0,514, ≈ 1/8 du palier | 2/10 en 3,5 jours | — |

Trois enseignements :
- **un ordre CSFloat n'est pas plus lent que l'achat d'annonces** — une
  semaine pour réunir les entrées du contrat Arabesque, vendeurs défaillants
  compris — et ne demande aucune surveillance. Le rythme n'est pas régulier :
  2, puis 3, puis 5 exemplaires par jour ;
- **la largeur du filtre décide du délai** : un filtre étroit (la Nova) a été
  servi cinq fois moins vite. Viser le plafond de float utile plutôt qu'une
  tranche étroite ;
- **une vente annulée par le vendeur décompte quand même l'ordre.** CSFloat a
  pénalisé le vendeur, mais l'ordre est passé de 8 à 7 exemplaires restants au
  lieu de rester à 8 : sans correction à la main, il se serait arrêté à 9 et le
  contrat ne serait jamais complet, sans aucun message. Après toute
  annulation, vérifier la quantité restante.

**La Nova était étroite par erreur de réglage, pas par nécessité.** Les deux
plafonds calculés à la main (0,308 et 0,514) valent le même float
**normalisé**, 0,514 : c'est lui que le contrat contraint, pas l'usure. Or
l'ordre Nova était posé sur le nom de marché Battle-Scarred, donc à partir de
0,45 — un huitième du palier. Le même contrat acceptait tout float de 0 à
0,514, Field-Tested et Well-Worn compris. `Plan.csfloat_order_rules` donne
donc, par skin de la rareté, `[min_float, min + plafond × span]` toutes
usures confondues, un prix unique et une règle en OU : en mono-collection,
toute entrée sous le plafond pèse pareil dans l'EV. Aucune règle en mélange,
où les entrées des deux collections ne pèsent pas pareil.

Le filtre a aussi amené les dix floats sous le plan (normalisé 0,42 contre
0,51) : les sorties passent du Well-Worn visé au **Field-Tested**. Sans rien y
gagner : le 17 octobre, les deux paliers valaient le même prix sur CSFloat
(1,31 à 1,36 € contre 1,30 à 1,49 €). Un meilleur palier n'est pas un palier
plus cher — le prix tranche, pas l'usure.

Les frais Steam ont un **plancher de 0,01 par frais**, donc ils écrasent les
petits montants à la vente : 66 % sur un objet à 0,03 €, 28,6 % à 0,07 €, contre
12–13 % au-delà de 0,25 €. À l'achat, le prix affiché est ce qu'on paie.

**Un skin possédé coûte ce qu'il vaut à la revente, pas ce qu'on l'a payé.** Le
prix d'achat est irrécupérable et ne doit peser sur aucune décision ; le compter
à zéro (« je l'ai déjà ») rend tout contrat rentable et pousse à fondre des skins
qui valaient mieux vendus. `inventory.best_tradeups` valorise donc les entrées à
`sell_net` — fondre, c'est renoncer à vendre. Beaucoup de contrats « gratuits »
apparaissent alors perdants : c'est le résultat correct, le coût était seulement
invisible.

Un objet possédé a un float **exact** (σ = 0) et est **unique** (sélection 0/1).
`/me/inventory` sur CSFloat est la seule source qui donne ces floats — Steam ne
renvoie que des noms. `tradable` y porte le verrou de 7 jours.

**Les Souvenir sont admis depuis le 21 mai 2026** — « Souvenir quality items can
now be selected in Trade Up Contract alongside normal quality items. All Souvenir
attributes will be removed ». La sortie est donc un skin **normal**, ce que le
moteur produit déjà. Deux pièges :
- le préfixe du nom de marché fait foi, et il doit être retiré pour retrouver le
  skin dans la base, sinon l'objet est ignoré sans bruit ;
- le champ `Skin.souvenir` de la base statique vaut **True sur les 1451 skins**
  (`stattrak`, lui, est correctement réparti 754/697). Il ne distingue rien et ne
  doit servir à aucune décision — il vient tel quel de l'API source.

**Les caisses SONT dans la base, sous un autre nom.** Valve appelle le
conteneur « Clutch Case » et sa collection « The Clutch Collection » : chercher
« Case » parmi les noms de collections n'en trouve qu'une seule et fait croire
à un trou. 39 des 43 caisses connues sont présentes avec tout leur contenu ;
les 4 absentes sont les trois « CS:GO Weapon Case » d'origine et un conteneur
spécial, sans Covert exploitable. `sans_collection` vaut **0** au rebuild : rien
n'est écarté faute de collection.

Leur poids dépend entièrement de la rareté d'entrée, parce qu'une caisse ne
descend jamais sous le Mil-Spec :

| rarété d'entrée | collections | dont caisses |
|---|---|---|
| Consumer / Industrial | 38 / 46 | **0** |
| Mil-Spec | 88 | 39 (44 %) |
| Restricted | 78 | 39 (50 %) |
| Classified | 65 | 39 (60 %) |

C'est aussi pourquoi l'Industrial est si pauvre : c'est la seule zone où les
caisses n'apportent rien.

**Le contrat vers un GOLD est une autre mécanique** (module `gold`, commande
`knife`) : **cinq** Covert d'une même **caisse** — pas dix, pas une collection —
donnent un couteau ou des gants de son pool, à probabilité **uniforme**
(vérifié contre un calculateur de référence : 13 Kukri, même chance chacun).
Les golds n'ont aucune `collections` dans la source, seulement des `crates`,
d'où la structure séparée ; `build_db` les excluait jusqu'ici.

**Les golds d'une même caisse n'ont pas le même range de float**, et c'est le
piège : Kukri Fade 0–0,08, Safari Mesh 0,06–0,80, Slaughter 0,01–0,26. Pour une
seule moyenne d'entrée, le premier sort Factory New à 148 €, le deuxième
Field-Tested à 37 €. Supposer un range commun faisait annoncer +8,5 % un contrat
qui perd 58 %. `ev.evaluate()` gérait déjà ce cas — `output_float` lit le range
de chaque sortie ; c'est un script d'analyse qui avait triché, pas le moteur.

**Un contrat StatTrak ne mélange rien** : entrées StatTrak, sorties StatTrak, et
`StatTrak™ AK-47 | Redline (FT)` est un **autre objet de marché** avec son prix
et son volume. `--stattrak` filtre entrées et sorties (`inputs_for_rarity`,
`outcomes_for_input_rarity`) — retirer des sorties **redistribue** la masse de
probabilité, ce n'est pas les mettre à zéro. Aucune collection sous le Mil-Spec
n'en a ; 44 sur 88 en Mil-Spec.

**Un contrat exige dix exemplaires du même objet.** Le prix affiché vaut pour la
première annonce, pas pour les neuf suivantes. `--min-input-volume` (défaut 3)
écarte les entrées trop peu vendues — miroir de `--min-volume` côté sortie — et
`CapacityReport.sourcing_days` alerte quand réunir les entrées d'**un seul**
contrat prend plus d'une journée. Question distincte du rythme de répétition :
avant de savoir combien de fois refaire le contrat, il faut savoir si on peut le
faire une fois.

`volume()` cote le marché de **revente**, `buy_volume()` celui d'**achat**. Les
confondre faisait disparaître en silence toute contrainte d'approvisionnement
dès que la revente passait sur CSFloat, qui ne publie aucun volume.

**Le float d'entrée est un tirage, pas une valeur choisie.** Sur Steam on achète
un palier, pas un float. `--float-model random` (module `floatrisk`) chiffre ce
risque au lieu de l'éviter par la marge forfaitaire `--float-safety` : float
normalisé uniforme sur le palier, moyenne des 10 approchée par une normale
**corrigée au 4ᵉ ordre** (Edgeworth — dix tirages ne font pas une gaussienne :
l'erreur passe de 1,9 à 0,3 point sur les probabilités de palier, mesuré contre
Monte-Carlo), puis EV pondérée par segment et aplatie dans la distribution des
sorties, si bien que tout l'aval en profite sans le savoir.

Deux conséquences qu'il ne faut pas défaire :
- ce mode impose `--float-pct 0.5`. L'espérance d'un tirage uniforme tombe au
  milieu du palier ; viser 0,15 sans pouvoir filtrer les floats n'est pas une
  hypothèse prudente, c'est une moyenne fausse (μ décalé de 0,12 en v1) ;
- l'EV intégrée n'est plus constante par morceaux, donc l'optimiseur teste
  plusieurs reculs (0 à 3 σ) sous chaque frontière. La marge de sécurité devient
  une décision prise contrat par contrat, pas un réglage subi.

**Un classement n'a pas un âge moyen, il a l'âge de son plus vieux prix.**
D'où `daily` (module `daily`), qui n'est pas un scan de plus : il classe
d'abord sur le cache — gratuit — pour savoir **où** dépenser les requêtes,
recote les objets des `--top` meilleurs candidats du plus vieux prix au plus
récent, puis reclasse. Recoter avant de savoir quoi recoter dépenserait le
budget au hasard, et rafraîchir le 40e du classement ne change aucune décision.

`Ligne.actionnable` exige **rentable ET prix de moins de 24 h**, les deux ou
rien. Mesuré le 19 septembre 2026 : The Italy Collection ressortait à 94 % sur
un cache de quelques jours et à **84 %** re-cotée en direct, le MP7 | Anodized
Navy (FN) — un tiers des issues — ayant perdu **31 %** entre-temps. Le calcul
était juste, les prix étaient morts. Un refus de Steam en cours de route
n'interrompt pas le passage : il s'arrête avec ce qu'il a, et la colonne d'âge
dit lesquelles des lignes sont fraîches. Code de sortie **10** si quelque chose
est actionnable, de quoi alerter un planificateur sans relire la sortie.

**Une dérive se lit du côté du portefeuille, pas du prix.** Une entrée qui
renchérit et une sortie qui se déprécie sont toutes deux défavorables, avec des
signes opposés en variation brute. `refresh.Drift.impact` porte ce signe ;
`verify` sort en code 1 dès qu'une dérive défavorable dépasse le seuil, pour
qu'un script s'arrête avant d'exécuter.

**Revendre sur Steam rapporte plus que sur CSFloat, malgré des frais 6× plus
élevés.** Contre-intuitif, donc mesuré en direct sur trois sorties Mil-Spec :
net Steam 4,01 / 2,09 / 1,00 € contre 3,42 / 1,52 / 0,75 € sur CSFloat, soit
+17 à +37 % pour Steam. Les prix bruts CSFloat sont structurellement plus bas —
c'est bien pour cela que `plan` y **achète**. La liquidité va dans le même sens
sur ce segment : 98 et 83 ventes/jour sur Steam contre 8 et 10 sur CSFloat.
CSFloat ne l'emporte que sur un point, décisif si l'objectif est de sortir de
l'argent : son porte-monnaie est retirable, pas celui de Steam.

**Le porte-monnaie Steam n'est pas perdu, il est décoté de 38 % à la sortie.**
On en sort en achetant un skin sur Steam pour le revendre sur CSFloat ; ce
passage rend **62 %**, mesuré le 28 septembre 2026 sur les trois sorties
Arabesque (65 / 63 / 57 %). C'est l'autre face du paragraphe ci-dessus : si les
prix bruts CSFloat sont structurellement plus bas, alors convertir du Steam en
retirable paie cet écart.

Ce taux décide des contrats, pas seulement des retraits. Un contrat rentable
uniquement à la revente Steam ne l'est **en circuit fermé retirable** que si
son gain dépasse 38 % — sinon il transforme de l'argent retirable en argent
décoté. Mesuré sur l'Arabesque, 128 % annoncés : fondre puis faire sortir rend
3,82 €, revendre les dix entrées telles quelles en rend 4,89. Le contrat est
donc gagnant **à l'intérieur de Steam** (+1,28 € de pouvoir d'achat, de quoi
placer les ordres suivants) et perdant si l'on veut retirer. Choisir le marché
de revente n'est pas un réglage : c'est choisir dans quelle monnaie on
capitalise.

Corollaire, et c'est la seule application correcte de la règle du coût
irrécupérable à un panier déjà acheté : un panier d'entrées se compare à la
**revente de ses entrées**, jamais au prix payé. Les dix entrées Arabesque
payées 4,84 € en revalaient 4,89 € — le contrat ne se jugeait donc pas sur
+1,33 € de profit annoncé mais sur 6,17 € contre 4,89 €.

**Si l'on vise le retirable, la sortie se revend sur CSFloat, jamais par le
détour Steam.** Le même contrat Arabesque, mené à terme le 13 octobre 2026 :
l'AUG | Lapis Lazuli (MW) sortie, valorisée **6,23 € nets sur Steam** par le
plan, s'est vendue **5,28 € sur CSFloat** en moins d'une journée — soit
≈ 5,17 € nets de 2 % de frais, pour **4,90 €** d'entrées réellement payées.

| voie | retirable | contre 4,90 € engagés |
|---|---|---|
| revente Steam (6,23 €) puis sortie à 62 % | ≈ 3,86 € | −1,04 € |
| **revente directe CSFloat (5,28 €)** | **≈ 5,17 €** | **+0,27 € (+5,6 %)** |

Premier contrat du projet gagnant en argent retirable, et il ne l'est que par le
choix du marché de revente : la voie Steam le rendait perdant. Le paragraphe
« Revendre sur Steam rapporte plus » reste vrai **en monnaie Steam** ; dès qu'on
compte en retirable, l'écart de 17 à 37 % qu'il mesure est plus que repris par
les 38 % de la sortie.

Deux autres mesures sur la même vente :
- **décote de revente ≈ 8 %** sous la plus basse annonce CSFloat du palier
  (6,67 $ la veille), contre 33 % sur le seul contrat mesuré jusque-là — une
  vente unique, pas encore une moyenne, mais sous le seuil d'environ 18 % où le
  gain s'annule ;
- **deux semaines de cycle** (achats du 29/09 au 05/10, verrou, fusion,
  vente), dont une semaine perdue en vendeurs défaillants et remplacements.
  C'est le rythme, pas la marge, qui borne ce circuit.

D'où le passage, en octobre 2026, de l'application et de `sweep` à la revente
CSFloat (`plan` la faisait déjà : aucun `sell_source`). `Plan.sell_market` et
le payload portent le marché de revente, et la reprise d'un balayage comme
l'affichage du dernier ne retiennent que les plans de CSFloat
(`Journal.*(sell_market=...)`). Un plan **sans** ce champ est de marché
inconnu : il ne passe aucun filtre plutôt que d'être supposé. Steam reste
possible (`sweep --sell-market steam`, `daily`) pour qui capitalise en monnaie
Steam ; ne plus l'interroger supprime aussi ses 5 minutes d'attente par
collection quand il refuse.

**Le retrait CSFloat ne frappe que ce qui sort.** 2,5 % sous 2 500 $ de
ventes cumulées, dégressif jusqu'à 0,5 % au-delà de 100 000 $, sans frais de
virement (relevé le 4 novembre 2026 ; la page officielle des frais ne se lit
pas sans navigateur, d'où `FRAIS_RETRAIT` et `plan --frais-retrait`). Il
n'entre pas dans la valorisation : qui réinvestit sa mise ne retire que le
gain, et 2,5 % d'un gain ne déplacent ni le point mort ni le classement.
`Plan.withdrawable` donne les deux chiffres — mise réinvestie, tout retiré —
et rien pour une revente Steam, dont l'argent ne se retire pas.

**Le TTL se decide dans la SOURCE, pas dans le cache.** `QuoteCache`
conserve tout ; a chaque lecture `SteamMarket`/`CSFloat` lui impose son propre
`ttl_seconds` (6 h et 3 h par defaut). Tant que `--ttl` n'arrivait qu'au cache,
la source gardait son defaut et redemandait des prix deja acquis : un scan
Industrial a passe des heures a recoter les memes 813 noms sans jamais
atteindre les 865 manquants, en affichant une progression parfaitement
normale. Le budget Steam etant la ressource rare, le scan ne pouvait pas
aboutir — jamais par erreur visible, toujours par epuisement.

**Hors ligne, le TTL du cache est ignoré : un prix de six semaines est servi
sans un mot** et donne un scan d'apparence normale, entièrement faux. Mesuré :
un Tec-9 | Brother (Factory New) affiché à 12,97 € par un cache de 42 jours en
valait 4,61 € au marché, soit −64 %. `MarketPricer.quote_age()` expose l'âge
médian et maximal ; `scan` et `orders` alertent au-delà de 24 h.

**L'API CSFloat cote en USD**, le site facture dans la devise du profil.
`web.App.conv()` convertit ; le cache SQLite indexe par devise.

**Verrou de 7 jours** : un objet reçu par échange (tout achat CSFloat) ne peut
pas entrer dans un contrat avant 7 jours ; un achat sur le marché Steam le peut.
Le compteur part à la réception de chaque objet.

**Quand le marché de revente refuse, on se rabat sur celui d'achat.**
`CSFloatPricer._net_ici()` valorise alors la sortie sur CSFloat. Le repli est
**conservateur par construction** : mesuré en direct sur trois sorties
Mil-Spec, CSFloat rend 17 à 37 % de moins que Steam. Un contrat rentable ainsi
valorisé l'est donc *forcément* sur Steam — pas de faux positif, seulement des
occasions manquées, ce qui est le bon sens de l'erreur pour un outil qui engage
de l'argent. `Plan.replis` compte les sorties concernées, et l'interface comme
le balayage l'affichent : une sous-estimation tue doit rester visible.

Deux mécanismes s'ajoutent, et le second n'est pas optionnel :
`revente_en_panne` (trois refus d'affilée, une réussite remettant le compteur
à zéro) **coupe les appels** au marché défaillant. Sans ce court-circuit le
repli fonctionne mais ne fait rien gagner : chaque sortie paie quand même 75 s
de backoff (5+10+20+40). Mesuré le 22 septembre avant correction — **9
collections sur 88 en 155 minutes, zéro enregistrée**.

**Un plan est PERISSABLE, et son prix d'entree n'est pas celui de Steam.**
Deux confusions distinctes, toutes deux constatees sur le meme contrat le
27 septembre 2026 :

- `plan` achete sur **CSFloat** et estime la revente sur **Steam**. Verifier une
  entree sur Steam donne donc un chiffre plus eleve sans que l'un des deux soit
  faux — mesure sur le M4A4 | Zubastick (WW), **0,07 € sur CSFloat contre 0,11 €
  sur Steam**. Le payload porte `buy_market` et `sell_market`, et l'interface
  comme le balayage les nomment : sans cela, l'ecart se lit comme une erreur.
`Plan.alt_cost` porte le cout du MEME panier achete sur le marche de revente,
et l'interface affiche les deux cote a cote. Cela repond a la confusion, mais
dit aussi quelque chose qu'aucune des deux colonnes seule ne montre : **si un
contrat ne tient QUE grace a l'ecart entre les marches**. Dead Hand etait a
108 % sur CSFloat et **78 % sur Steam** — l'ecart EST la marge, et il se paie
par le verrou de 7 jours. Un prix manquant rend `alt_cost` a None plutot qu'un
total partiel : un cout incomplet compare a un cout complet fabriquerait un
ecart.

- une annonce est **unique et publique**. Les cinq entrees annoncees a 0,06 $
  avaient disparu 15 h plus tard ; les cinq moins cheres valaient alors 0,08 /
  0,09 / 0,10 / 0,16 / **0,19** — la cinquieme au double de la premiere. Le
  panier n'etait plus achetable a son prix, et la profitabilite passait de
  126 % a ~107 %. L'echelle des prix est **raide** en bas de gamme : prendre
  cinq exemplaires coute bien plus que cinq fois le moins cher.

**Remplacer une entrée perdue se calcule, ne se choisit pas à l'œil.** Un
vendeur qui annule laisse neuf floats déjà fixés : le substitut doit tenir dans
ce qui reste du budget de float, sinon une sortie change de palier — vers le
haut comme vers le bas, un meilleur palier n'étant pas un palier plus cher.
`remplacement.chercher_remplacant` (bouton « Remplaçant » d'un contrat suivi)
tire des paliers prévus l'intervalle du float normalisé du substitut, ne lit
que les usures qui le recoupent, dans la même collection et la même rareté
que l'objet perdu, et juge chaque annonce par `output_wear` lui-même. Aucune
sortie n'est cotée : à paliers inchangés, leur valeur est celle du plan, et
seul le coût bouge. Vérifié sur les deux contrats réels du journal : sur
l'Arabesque, chaque float acheté tombe dans l'intervalle calculé ; sur le
contrat Bank de septembre, l'outil répond qu'aucun substitut n'est possible —
c'est exact, le plan visait des sorties Factory New que ses entrées ne
pouvaient pas donner (moyenne des floats affichés), et il a produit du
Minimal Wear. Coût : 12 requêtes pour une entrée de l'Arabesque, soit plus
d'une minute à 10 requêtes par minute.

**La dérive d'un contrat suivi se juge comme le contrat lui-même** : en float
normalisé, sur les dix objets — float réel pour ceux achetés, prévu pour les
autres —, et par le palier que chaque sortie atteint (`output_wear`), pas par
un écart de moyenne. C'est `remplacement.etat_du_float`, affiché dans la
modale ; une marge sous 0,005 (`MARGE_FLOAT`) y devient une alerte.
L'ancienne alerte (`Contract.actual_avg_float`, retirée) moyennait les floats
**affichés** des seuls objets achetés : sur le contrat Bank du journal elle
annonçait un écart nul, alors que ses trois sorties tombaient un palier
ou deux plus usées que prévu (marge −0,31 en normalisé). Un substitut d'un autre
skin rend l'écart brut sans objet : 0,34 vaut 0,40 normalisé sur un skin de
range 0,30–0,40, et 0,68 sur un skin de range 0–0,50.

**Une recette est faite des annonces les MOINS cheres, donc des plus
fragiles.** Tout autre acheteur faisant le meme calcul les prend avant vous.
`Plan.deep_cost` recompose donc le panier en ignorant les **3** annonces les
moins cheres de chaque objet, sous la meme contrainte de float, et sans aucun
appel reseau — les annonces sont deja en memoire. `Plan.fragile` est vrai quand
le contrat **basculerait** sous le point mort, ou quand le panier deviendrait
impossible.

La mesure du 28 septembre 2026 a renverse l'intuition : sur The Dead Hand
Collection, **942 annonces exploitables et 5 points perdus seulement** a
profondeur 4 — le carnet est profond, ce n'est pas une course. Alors que sur
The Bank Collection en Industrial, ou il fallait du Factory New sous 0,026, il
n'existait qu'une poignee d'annonces et le prix passait de 0,19 a 0,48 €.

Le contrat ne differe pas : c'est la **profondeur du carnet au float exige** qui
differe. C'est elle qui explique pourquoi certains contrats affichent des prix
« impossibles » et d'autres pas, et rien ne l'affichait. Un contrat deja
perdant n'est PAS dit fragile : la fragilite qualifie ce qui bascule, sans quoi
le signal se noierait.

**Un balayage long doit REPRENDRE, jamais recommencer.** 88 collections
Mil-Spec en `plan` depassent largement une nuit : le quota CSFloat s'épuise, ou
le planificateur coupe à 3 h. Si le passage suivant repart de la première
collection, il refait éternellement les mêmes et celles de la fin ne sont
**jamais** calculées. `Journal.last_swept()` donne la date du dernier plan par
collection ; `sweep` trie dessus — jamais vues d'abord, puis les plus
anciennes — et s'arrête proprement à `--max-minutes` (150 par défaut, sous la
limite de 3 h de la tâche). La couverture se complète alors en quelques nuits
au lieu de stagner.

Parmi les jamais calculées, **les plus prometteuses d'abord**
(`journal.cle_de_reprise`) : le dernier plan d'un **autre** objectif ne se
reprend pas, mais il dit où chercher. Sur un même panier, la pire sortie vaut
au plus l'espérance, donc la profitabilité d'un plan `ev` borne celle d'un plan
`pire_cas`, aux variations de prix près (`Journal.potentiel`). Une collection
sans aucun plan se range au point mort. Mesuré le 11 décembre 2026 : le premier
balayage `pire_cas` calculait 5 collections sur 88 par passage, dans l'ordre de
la base ; les 7 que les plans `ev` donnaient au-dessus du point mort étaient
aux rangs 1 à 72, soit environ quinze jours pour les avoir toutes vues. Elles
passent aux rangs 0 à 6.

**Le budget doit se vérifier À L'INTÉRIEUR d'une collection**, pas seulement
entre deux. Une seule collection peut prendre des heures : chaque cotation paie
75 s de backoff quand un marché refuse, et certaines ont plus de **cent**
sorties. Mesuré : **978 minutes pour un budget de 240**. `build_plan` prend donc
un `deadline`, propagé jusqu'à `CSFloatPricer` — c'est là que le temps part
réellement, `evaluate()` cotant les sorties une par une. Vérifié : 2 min
demandées, 6 min tenues avec le contrôle en amont seul, **2 min** une fois
l'échéance descendue dans le pricer.

**Le budget se compte sans la mise en veille.** Mesuré le 19 octobre 2026 : un
passage de 60 minutes lancé à 16:36, portable mis en veille, s'est arrêté au
réveil le lendemain matin après 2 collections — « terminé en 1018 min ».
`time.time()` avance pendant la veille ; `plan.horloge()`, qui lit
`time.monotonic()`, s'arrête sous Linux, comme l'horloge des délais `systemd`.
Toute échéance passée à `build_plan` se calcule avec elle, jamais avec
`time.time()` : mélanger les deux horloges donnerait une échéance déjà passée,
ou jamais atteinte.

**Un seul balayage à la fois, tous lanceurs confondus** : `verrou.py` tient un
fichier `data/balayage.lock` (PID et heure de prise), pris par `sweep` et par le
balayage de l'application. Sans lui, l'application ne voyait pas un `sweep` —
autre processus —, et la planification Linux rend le cas courant : le balayage
démarre seul à l'allumage du portable, pendant qu'on ouvre la page. Un verrou
dont le processus est mort, ou vieux de plus de 4 h, est abandonné. `sweep`
sort en code **3** quand le verrou est pris ; le service `systemd` accepte 3 et
10 comme réussites. Les tests redirigent le verrou vers un dossier temporaire
(`tests/conftest.py`) : sinon ils prendraient le vrai.

**Sous Linux, le balayage est un minuteur `systemd` de l'utilisateur**
(`schedule --install`), pas un passage de nuit : un portable ne tourne pas la
nuit. Une fois par jour, 60 minutes, `Persistent=true` pour rattraper au
démarrage un passage manqué — l'équivalent de `StartWhenAvailable`. Dans les
unités, un `$` littéral s'écrit `$$`, et les chemins sont entre guillemets : le
dossier du projet peut contenir un espace. `schedule --install --objectif
pire-cas` fait chercher au passage quotidien les contrats gagnants quelle que
soit la sortie (variable `OBJECTIF` de `balayage.sh`).

**Déplacer le dossier du projet casse deux choses, sans un mot.** Mesuré le
11 décembre 2026, après le passage de `projets vscode` à `projets_vscode` :
le service échouait toutes les 15 minutes en `203/EXEC` (script introuvable)
et **aucun plan n'avait été calculé depuis 10 jours** — rien dans
`data/balayage.log`, le script ne démarrant jamais. Et l'installation
« editable » du venv pointait toujours vers l'ancien `src` : `import
tradeupfinder` échouait. Après tout déplacement : `python -m pip install -e
".[dev]"` puis `schedule --install`. `schedule` sans argument signale
désormais une unité installée pour un autre dossier
(`unite_installee_ailleurs`).

**Au réveil d'un portable, le réseau n'est pas là.** Mesuré le 15 octobre 2026 :
passage parti à 10:00, Wi-Fi absent plus de 5 minutes, `sweep` en échec sur le
taux de change — et la journée perdue, le minuteur ne repassant que le
lendemain. `balayage.sh` attend donc CSFloat 5 minutes puis sort en code **75**
(échec temporaire) sans lancer `sweep`, et le service se relance toutes les
15 minutes (`Restart=on-failure`), 3 heures au plus (`StartLimitBurst`).
L'attente était d'abord une pré-commande qui finissait par `exit 0` : elle
laissait partir `sweep` hors ligne.

`BudgetEpuise` est distincte d'un échec : la collection n'a pas raté, elle n'a
pas fini. Elle reste donc dans la file et le passage suivant la reprend comme
jamais calculée.

C'est le même piège que le TTL qui ne remontait pas jusqu'à la source : dans
les deux cas le travail semble avancer, la barre de progression est normale, et
le résultat n'arrive jamais.

## Contraintes externes

Le quota CSFloat porte sur une fenêtre longue, pas seulement par minute. Un 429
persistant ne se réessaie pas, il s'attend — `web.Batch` met en pause 10 min
sans retirer la collection de la file.

**Steam refuse tout `User-Agent` qu'il ne reconnaît pas** — 429 dès la
*première* requête, sans rapport avec le débit. Mesuré le 19 septembre 2026 sur
cinq chaînes (`cs-tradeup-algo/0.1`, la forme `Mozilla/5.0 (compatible; ...)`,
une chaîne quelconque, un mot isolé, la chaîne vide) : toutes refusées à
l'instant où `Python-urllib/3.x` passait. `HttpClient` n'en envoie donc plus
aucun par défaut. Le piège est qu'un tel 429 **ressemble à un quota** : deux
heures d'attente et six reprises automatiques n'y ont rien changé, et chaque
tentative mourait en 80 secondes sur la première cotation non mise en cache.

Steam renvoie par ailleurs `success=true` **sans aucun champ de prix** pour un
objet sans annonce : `Quote.is_empty` distingue ce cas d'une erreur.

Steam limite à ~15 req/min et ne donne aucun float. Son carnet d'ordres est
inaccessible — `SteamMarket.order_book()`, qui le lisait, a été retiré — mais
pas pour la raison qu'on croit : **l'endpoint
`itemordershistogram` répond toujours** (`success=1`, `highest_buy_order`
renseigné, vérifié en septembre 2026). C'est la table nom → `item_nameid` qui
est perdue — les pages marché sont devenues une application cliente qui adresse
les objets par un identifiant opaque (`G182320AB023004`), et le HTML de 2,9 Mo
ne contient plus aucun entier exploitable. Rouvrir le carnet demande donc une
source d'identifiants, pas un nouvel endpoint.

## Données locales

`data/collections.json` régénérable, `data/prices.db` cache jetable,
`data/journal.db` achats réels de l'utilisateur (jamais versionné ni purgé),
`.env` porte `CSFLOAT_API_KEY`.