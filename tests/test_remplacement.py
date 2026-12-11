"""Remplacant d'une entree perdue : il doit garder chaque sortie a son palier.

Une collection, deux entrees Mil-Spec de ranges differents, une sortie
Restricted sur 0-1 visee en Field-Tested (moyenne normalisee dans
[0,15 ; 0,38[).
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tradeupfinder.db import SkinDatabase
from tradeupfinder.remplacement import (
    chercher_remplacant,
    intervalle_moyenne,
    skin_du_nom,
)

RAW = {"version": "t", "collections": [{
    "id": "c", "name": "C", "skins": [
        {"key": "a", "name": "Arme A", "rarity": "Mil-Spec Grade",
         "min_float": 0.0, "max_float": 1.0},
        {"key": "b", "name": "Arme B", "rarity": "Mil-Spec Grade",
         "min_float": 0.10, "max_float": 0.50},
        {"key": "s", "name": "Sortie", "rarity": "Restricted",
         "min_float": 0.0, "max_float": 1.0}]}]}

SORTIE_FT = {"name": "Sortie (Field-Tested)", "probability": 1.0, "net": 15.0}


@dataclass
class Objet:
    id: str
    market_hash_name: str
    float_value: float
    price: float
    listing_id: str | None = None


@dataclass
class Annonce:
    price: float
    float_value: float
    listing_id: str


class Source:
    def __init__(self, carnet):
        self.carnet = carnet
        self.lus: list[str] = []

    def listings(self, name, limit=30):
        self.lus.append(name)
        return self.carnet.get(name, [])


def _objets(float_value):
    """Dix Arme A au meme float, a 1,00 piece ; l'objet 0 est a remplacer."""
    from tradeupfinder.wear import wear_of

    nom = f"Arme A ({wear_of(float_value).label})"
    return [Objet(f"i{k}", nom, float_value, 1.0, listing_id=f"l{k}")
            for k in range(10)]


def test_le_remplacant_retenu_est_le_moins_cher_qui_garde_le_palier():
    db = SkinDatabase.from_dict(RAW)
    objets = _objets(0.36)
    # Neuf entrees gardees a 0,36 : somme 3,24. La moyenne doit rester sous
    # 0,38, donc le substitut sous 3,80 - 3,24 = 0,56 en normalise.
    source = Source({
        "Arme A (Battle-Scarred)": [Annonce(0.50, 0.60, "trop_haut")],
        "Arme A (Field-Tested)": [Annonce(0.90, 0.30, "a_ok"),
                                  Annonce(0.10, 0.30, "l3")],  # deja au contrat
        # 0,30 sur 0,10-0,50 vaut 0,5 normalise : admis, et moins cher.
        "Arme B (Field-Tested)": [Annonce(0.80, 0.30, "b_ok")],
    })
    r = chercher_remplacant(db, {"outcomes": [SORTIE_FT], "currency": "USD"},
                            objets, "i0", source)

    assert r["normalized_range"] == [0.0, 0.56]
    assert [p["listing_id"] for p in r["proposals"]] == ["b_ok", "a_ok"]
    meilleur = r["proposals"][0]
    assert meilleur["name"] == "Arme B (Field-Tested)"
    assert meilleur["cost"] == pytest.approx(9.80)
    assert meilleur["price_change"] == pytest.approx(-0.20)
    assert meilleur["worst_profit"] == pytest.approx(15.0 - 9.80)
    assert meilleur["all_profitable"]
    # Arme B plafonne a 0,10 + 0,56 x 0,40 = 0,324 : ni Well-Worn ni
    # Battle-Scarred ne sont lus pour elle.
    assert "Arme B (Well-Worn)" not in source.lus
    assert "Arme B (Battle-Scarred)" not in source.lus
    assert r["requests"] == len(source.lus)


def test_un_remplacant_trop_bas_est_ecarte_aussi():
    """Un meilleur palier n'est pas un palier plus cher : on ne le paie pas."""
    db = SkinDatabase.from_dict(RAW)
    objets = _objets(0.16)
    # Somme gardee 1,44 : le substitut doit valoir au moins 1,50 - 1,44 = 0,06.
    source = Source({
        "Arme A (Factory New)": [Annonce(0.10, 0.01, "trop_bas"),
                                 Annonce(0.70, 0.065, "juste")],
    })
    r = chercher_remplacant(db, {"outcomes": [SORTIE_FT]}, objets, "i0", source)
    assert r["normalized_range"][0] == pytest.approx(0.06)
    assert [p["listing_id"] for p in r["proposals"]] == ["juste"]


def test_les_prix_sont_convertis_dans_la_devise_du_plan():
    db = SkinDatabase.from_dict(RAW)
    source = Source({"Arme B (Field-Tested)": [Annonce(1.00, 0.30, "b")]})
    r = chercher_remplacant(db, {"outcomes": [SORTIE_FT], "currency": "EUR"},
                            _objets(0.36), "i0", source, conv=lambda usd: usd * 0.9)
    (p,) = r["proposals"]
    assert p["price"] == pytest.approx(0.90)
    assert p["cost"] == pytest.approx(9.90)
    assert r["currency"] == "EUR"


def test_un_remplacant_qui_ferait_perdre_est_rendu_et_marque():
    db = SkinDatabase.from_dict(RAW)
    source = Source({"Arme B (Field-Tested)": [Annonce(7.00, 0.30, "cher")]})
    r = chercher_remplacant(db, {"outcomes": [SORTIE_FT]}, _objets(0.36),
                            "i0", source)
    (p,) = r["proposals"]
    assert p["worst_profit"] == pytest.approx(15.0 - 16.0)
    assert not p["all_profitable"]


def test_sans_float_possible_rien_n_est_lu():
    """Neuf entrees deja trop hautes : aucun substitut ne sauve le palier, et
    aucune requete n'est depensee pour le constater."""
    db = SkinDatabase.from_dict(RAW)
    objets = _objets(0.43)          # somme gardee 3,87 > 3,80
    source = Source({})
    r = chercher_remplacant(db, {"outcomes": [SORTIE_FT]}, objets, "i0", source)
    assert r["proposals"] == [] and r["requests"] == 0
    assert r["normalized_range"] is None
    assert "aucun float" in r["reason"]


def test_l_intervalle_croise_toutes_les_sorties():
    db = SkinDatabase.from_dict(RAW)
    sortie = db.find("Sortie")
    etroite = db.find("Arme B")     # 0,10-0,50, servie ici de sortie fictive
    from tradeupfinder.models import Wear

    bas, haut = intervalle_moyenne([(sortie, Wear.FIELD_TESTED),
                                    (etroite, Wear.FIELD_TESTED)])
    # Sortie : [0,15 ; 0,38[ ; Arme B en FT : [(0,15-0,10)/0,40 ; (0,38-0,10)/0,40[.
    assert (bas, haut) == pytest.approx((0.15, 0.38))
    assert intervalle_moyenne([(etroite, Wear.FIELD_TESTED)]) == pytest.approx((0.125, 0.70))


def test_le_nom_de_marche_garde_le_stattrak_et_retrouve_le_skin():
    db = SkinDatabase.from_dict(RAW)
    skin, usure, st = skin_du_nom(db, "StatTrak™ Arme A (Minimal Wear)")
    assert skin.name == "Arme A" and usure.label == "Minimal Wear" and st
    with pytest.raises(ValueError):
        skin_du_nom(db, "Inconnue (Field-Tested)")
