"""Remplacer une entree d'un contrat suivi quand son annonce est perdue.

Le cas est courant : un vendeur annule, ou l'annonce part avant qu'on l'achete.
Choisir le substitut a l'oeil est le moment ou un contrat sur devient perdant.
Les neuf autres floats sont deja fixes : le substitut doit tenir dans ce qui
reste du budget de float, sans quoi la moyenne franchit une frontiere et une
sortie change de palier.

Le calcul est exact et ne cote aucune sortie. Les paliers de sortie prevus
donnent l'intervalle ou doit tomber la moyenne normalisee des dix entrees ; les
neuf entrees gardees en fixent la somme ; reste l'intervalle du float
normalise du substitut. Tant qu'aucune sortie ne change de palier, leur valeur
est celle du plan : seul le cout bouge, et le pire cas se recalcule avec lui.

Seules les annonces des entrees admissibles sont lues, et seulement aux usures
qui recoupent cet intervalle : une requete CSFloat par couple (skin, usure).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from .db import SkinDatabase
from .generator import options_from_listings
from .models import Skin, Wear
from .wear import TRADEUP_INPUT_COUNT, output_wear

#: Annonces lues par couple (skin, usure). Le parametre ne coute aucune
#: requete de plus ; les moins cheres sont souvent hors de l'intervalle.
ANNONCES_PAR_REQUETE = 50

#: Propositions renvoyees, la moins chere d'abord.
PROPOSITIONS_MAX = 3

PREFIXE_STATTRAK = "StatTrak™ "

#: Marge de moyenne normalisee sous laquelle un contrat est dit serre : la
#: meme que `build_plan` garde sous la frontiere (`float_margin`).
MARGE_FLOAT = 0.005


def skin_du_nom(db: SkinDatabase, nom: str) -> tuple[Skin, Wear, bool]:
    """Skin, usure et StatTrak d'un nom de marche ("AK-47 | Redline (Field-Tested)").

    Le prefixe doit etre retire pour retrouver le skin dans la base, sinon
    l'objet est ignore sans bruit (CLAUDE.md, Souvenir).
    """
    stattrak = nom.startswith(PREFIXE_STATTRAK)
    base = nom.replace(PREFIXE_STATTRAK, "").replace("Souvenir ", "")
    if "(" not in base:
        raise ValueError(f"Nom de marche sans usure : {nom!r}")
    usure = Wear.from_label(base[base.rindex("(") + 1:].rstrip(")").strip())
    skin = db.find(base[: base.rindex("(")].strip())
    if skin is None:
        raise ValueError(f"Skin inconnu de la base : {nom!r}")
    return skin, usure, stattrak


def intervalle_moyenne(sorties: Sequence[tuple[Skin, Wear]]) -> tuple[float, float]:
    """Moyennes normalisees [bas, haut[ qui gardent CHAQUE sortie a son palier.

    Le float d'une sortie vaut min + moyenne x span ; il doit rester dans
    [palier.lo, palier.hi[. Un substitut trop bas compte autant qu'un trop
    haut : la sortie changerait de palier aussi, et un meilleur palier n'est
    pas un palier plus cher (CLAUDE.md, test Overpass).
    """
    bas, haut = 0.0, 1.0
    for skin, palier in sorties:
        if skin.float_span <= 0:
            continue
        bas = max(bas, (palier.lo - skin.min_float) / skin.float_span)
        haut = min(haut, (palier.hi - skin.min_float) / skin.float_span)
    return bas, haut


def etat_du_float(db: SkinDatabase, payload: dict, items: Sequence) -> dict | None:
    """Ou en est le float d'un contrat suivi, et ses sorties gardent-elles
    leur palier ?

    La moyenne porte sur les DIX entrees, normalisees : le float reel des
    objets achetes, le float prevu des autres. Moyenner les floats affiches
    est la regle que CLAUDE.md interdit -- c'est elle qui a fait rater le
    contrat Bank, 0,0789 affiche valant 0,4011 normalise. L'alerte de derive
    la faisait encore, et sur les seuls objets achetes, comparee a la moyenne
    des dix du plan.

    None si le plan ne permet pas le calcul (sorties ou noms inconnus de la
    base) : mieux vaut ne rien dire qu'un chiffre faux.
    """
    try:
        sorties = [skin_du_nom(db, o["name"])[:2] for o in payload.get("outcomes", [])]
        actuel = [skin_du_nom(db, i.market_hash_name)[0].normalized(i.float_value)
                  for i in items]
        prevu = [skin_du_nom(db, e["name"])[0].normalized(e["float"])
                 for e in payload.get("inputs", [])]
    except (KeyError, ValueError):
        return None
    if not sorties or len(actuel) != TRADEUP_INPUT_COUNT or not prevu:
        return None

    moyenne = sum(actuel) / len(actuel)
    moyenne_prevue = sum(prevu) / len(prevu)
    bas, haut = intervalle_moyenne(sorties)
    changees = []
    for skin, palier in sorties:
        maintenant = output_wear(moyenne, skin)
        if maintenant is not palier:
            changees.append({"name": skin.market_hash_name(palier),
                             "planned": palier.label, "now": maintenant.label})
    marge = min(moyenne - bas, haut - moyenne)
    return {
        "avg_normalized": round(moyenne, 5),
        "planned_avg_normalized": round(moyenne_prevue, 5),
        "drift": round(moyenne - moyenne_prevue, 5),
        # Negative quand la moyenne est deja hors de l'intervalle.
        "tolerance": round(marge, 5),
        "tight": marge < MARGE_FLOAT,
        "changed_outcomes": changees,
    }


def chercher_remplacant(
    db: SkinDatabase,
    payload: dict,
    items: Sequence,
    item_id: str,
    source,
    *,
    conv: Callable[[float], float] = lambda usd: usd,
) -> dict:
    """Les annonces qui remplacent l'objet `item_id` sans changer aucune sortie.

    `payload` : le plan suivi (sorties et valeur nette, dans sa devise).
    `items` : les dix objets du contrat (achetes ou non), `journal.Item`.
    `source` : une source CSFloat (`listings`). `conv` : USD -> devise du plan.

    Renvoie l'intervalle de float admis, le nombre de requetes et jusqu'a
    `PROPOSITIONS_MAX` propositions, la moins chere d'abord, chacune avec le
    cout total du contrat et son pire cas. Une proposition qui ferait perdre
    le contrat est rendue quand meme, marquee : c'est une information.
    """
    cible = next((i for i in items if i.id == item_id), None)
    if cible is None:
        raise KeyError(f"objet inconnu : {item_id}")
    gardes = [i for i in items if i.id != item_id]

    skin, _, stattrak = skin_du_nom(db, cible.market_hash_name)
    somme = sum(skin_du_nom(db, i.market_hash_name)[0].normalized(i.float_value)
                for i in gardes)

    sorties = []
    for o in payload.get("outcomes", []):
        s, palier, _ = skin_du_nom(db, o["name"])
        sorties.append((s, palier, o["net"]))
    if not sorties:
        raise ValueError("Plan sans sorties : rien a preserver")
    paliers = [(s, p) for s, p, _ in sorties]
    pire_net = min(net for _, _, net in sorties)
    cout_gardes = sum(i.price for i in gardes)

    bas, haut = intervalle_moyenne(paliers)
    n_bas = max(0.0, TRADEUP_INPUT_COUNT * bas - somme)
    n_haut = min(1.0, TRADEUP_INPUT_COUNT * haut - somme)
    reponse = {
        "item": cible.market_hash_name,
        "normalized_range": [round(n_bas, 4), round(n_haut, 4)],
        "requests": 0,
        "proposals": [],
        "currency": payload.get("currency"),
    }
    if n_bas >= n_haut:
        # Une plage a l'envers n'a pas de sens a afficher. Le cas n'est pas
        # theorique : sur le contrat Bank de septembre 2026, calcule sur la
        # moyenne des floats affiches, aucune entree n'aurait garde les
        # sorties en Factory New -- le contrat a produit du Minimal Wear.
        reponse["normalized_range"] = None
        reponse["reason"] = ("aucun float ne garde toutes les sorties a leur "
                             "palier avec les neuf autres entrees")
        return reponse

    # Meme collection et meme rarete que l'objet perdu : en melange, changer
    # de collection changerait les probabilites de sortie.
    collection = db.collection(skin.collection_id)
    deja = {i.listing_id for i in items if i.listing_id}
    candidats = []
    for s in collection.by_rarity(skin.rarity):
        if stattrak and not s.stattrak:
            continue
        f_bas = s.min_float + n_bas * s.float_span
        f_haut = s.min_float + n_haut * s.float_span
        for usure in s.available_wears():
            if usure.hi <= f_bas or usure.lo >= f_haut:
                continue
            nom = s.market_hash_name(usure, stattrak)
            annonces = source.listings(nom, limit=ANNONCES_PAR_REQUETE)
            reponse["requests"] += 1
            for opt in options_from_listings(s, annonces):
                if opt.listing_id in deja:
                    continue
                moyenne = (somme + s.normalized(opt.float_value)) / TRADEUP_INPUT_COUNT
                # Le juge final est la regle du jeu elle-meme, pas l'intervalle :
                # celui-ci ne sert qu'a choisir les usures a lire.
                if any(output_wear(moyenne, so) is not p for so, p in paliers):
                    continue
                candidats.append((opt, moyenne))

    candidats.sort(key=lambda c: c[0].unit_cost)
    for opt, moyenne in candidats[:PROPOSITIONS_MAX]:
        prix = conv(opt.unit_cost)
        cout = cout_gardes + prix
        pire = pire_net - cout
        reponse["proposals"].append({
            # `opt.name` n'a pas le prefixe StatTrak : c'est un autre objet de
            # marche, il doit figurer dans le contrat sous son vrai nom.
            "name": opt.skin.market_hash_name(opt.wear, stattrak),
            "float": round(opt.float_value, 6),
            "price": round(prix, 2),
            "listing_id": opt.listing_id,
            "url": (f"https://csfloat.com/item/{opt.listing_id}"
                    if opt.listing_id else None),
            "cost": round(cout, 2),
            "price_change": round(prix - cible.price, 2),
            "worst_profit": round(pire, 2),
            "worst_roi": round(pire / cout, 4) if cout else None,
            "all_profitable": pire > 0,
            # Marge avant la frontiere la plus proche, en moyenne normalisee :
            # ce que les entrees encore a acheter peuvent deriver.
            "tolerance": round(min(moyenne - bas, haut - moyenne), 5),
        })
    if not reponse["proposals"]:
        reponse["reason"] = "aucune annonce dans l'intervalle de float admis"
    return reponse
