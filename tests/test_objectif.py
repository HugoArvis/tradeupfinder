"""Objectif de selection du panier : gain espere ou pire cas.

Le scenario est construit pour que les deux objectifs se separent. Une seule
entree possible, deux sorties de meme probabilite :

- en Field-Tested, le panier coute 10 et la sortie rare vaut cher : meilleur
  gain espere, mais la sortie commune fait perdre ;
- en Minimal Wear, le panier coute 24 et les deux sorties couvrent la mise :
  gain espere plus faible, aucun tirage perdant.

Avant l'objectif "pire_cas", le second panier etait calcule puis jete.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from tradeupfinder.db import SkinDatabase
from tradeupfinder.models import Rarity
from tradeupfinder.plan import (
    MARGE_PIRE_CAS,
    _bat_ses_monos,
    build_plan,
    plan_payload,
    rendement_pire_cas,
)

RAW = {"version": "t", "collections": [{
    "id": "c", "name": "C", "skins": [
        {"key": "i", "name": "Arme", "rarity": "Mil-Spec Grade",
         "min_float": 0.0, "max_float": 1.0},
        {"key": "r", "name": "Rare", "rarity": "Restricted",
         "min_float": 0.0, "max_float": 1.0},
        {"key": "k", "name": "Commune", "rarity": "Restricted",
         "min_float": 0.0, "max_float": 1.0}]}]}

# Prix CSFloat des sorties, par nom de marche. La valorisation retient la plus
# basse annonce nue, moins 2 % de frais et 5 % de decote de securite.
PRIX_SORTIES = {
    "Rare (Factory New)": 45.0, "Commune (Factory New)": 31.0,
    "Rare (Minimal Wear)": 40.0, "Commune (Minimal Wear)": 30.0,
    "Rare (Field-Tested)": 50.0, "Commune (Field-Tested)": 5.0,
    "Rare (Well-Worn)": 20.0, "Commune (Well-Worn)": 3.0,
    "Rare (Battle-Scarred)": 15.0, "Commune (Battle-Scarred)": 2.0,
}
NET = 0.98 * 0.95


@dataclass
class Annonce:
    price: float
    float_value: float
    listing_id: str
    plain: bool = True


class SourceObjectif:
    """Dix entrees bon marche a haut float, dix cheres a bas float."""

    def listings(self, name, limit=30):
        if name == "Arme (Field-Tested)":
            return [Annonce(1.0, 0.30, f"ft{i}") for i in range(10)]
        if name == "Arme (Factory New)":
            return [Annonce(3.0, 0.05, f"fn{i}") for i in range(10)]
        if name in PRIX_SORTIES:
            # Un float au milieu de l'usure, pour que l'annonce soit coherente.
            return [Annonce(PRIX_SORTIES[name], 0.5, name)]
        return []


def _plan(objectif):
    db = SkinDatabase.from_dict(RAW)
    return build_plan(db, db.collection("c"), Rarity.MIL_SPEC, SourceObjectif(),
                      objectif=objectif)


def test_par_defaut_le_panier_retenu_est_celui_du_meilleur_gain_espere():
    plan = _plan("ev")
    assert plan.result.cost == pytest.approx(10.0)
    assert not plan.all_outcomes_profitable
    assert plan.objectif == "ev"


def test_le_pire_cas_retient_le_palier_ou_toutes_les_sorties_gagnent():
    ev, sur = _plan("ev"), _plan("pire_cas")

    assert sur.all_outcomes_profitable
    assert sur.result.cost == pytest.approx(24.0)   # 3 entrees FT + 7 FN
    assert sur.worst_roi == pytest.approx((30.0 * NET - 24.0) / 24.0)
    # Le prix de la surete : un gain espere plus faible que le panier "ev".
    assert sur.result.ev_profit < ev.result.ev_profit
    assert sur.objectif == "pire_cas"


def test_un_objectif_inconnu_est_refuse():
    db = SkinDatabase.from_dict(RAW)
    with pytest.raises(ValueError):
        build_plan(db, db.collection("c"), Rarity.MIL_SPEC, SourceObjectif(),
                   objectif="pire-cas")  # le tiret est la forme de la CLI


def test_le_payload_porte_l_objectif_et_le_rendement_du_pire_cas():
    sur = _plan("pire_cas")
    payload = plan_payload(sur, "EUR", lambda v: round(v * 0.9, 4))
    assert payload["objectif"] == "pire_cas"
    # Un rapport ne se convertit pas dans la devise du compte.
    assert payload["worst_roi"] == pytest.approx(sur.worst_roi, abs=1e-4)


def test_une_sortie_sans_prix_fait_du_pire_cas_la_perte_de_la_mise():
    sorties = (SimpleNamespace(net_value=12.0), SimpleNamespace(net_value=0.0))
    result = SimpleNamespace(outcomes=sorties, cost=10.0)
    assert rendement_pire_cas(result) == pytest.approx(-1.0)
    assert rendement_pire_cas(SimpleNamespace(outcomes=(), cost=10.0)) is None


def _faux_plan(ev_profit, worst_profit):
    return SimpleNamespace(result=SimpleNamespace(ev_profit=ev_profit),
                           worst_profit=worst_profit)


def test_un_melange_doit_battre_ses_monos_sur_le_pire_cas():
    monos = (_faux_plan(1.00, -0.40), _faux_plan(0.80, 0.10))
    # Meilleur en esperance, pire en pire cas : retenu en "ev" seulement.
    gourmand = _faux_plan(1.50, -0.20)
    assert _bat_ses_monos(gourmand, monos, "ev")
    assert not _bat_ses_monos(gourmand, monos, "pire_cas")
    # Pire cas meilleur de plus de 0,05 $ que le meilleur mono.
    prudent = _faux_plan(0.90, 0.20)
    assert _bat_ses_monos(prudent, monos, "pire_cas")
    assert not _bat_ses_monos(prudent, monos, "ev")


def test_le_marqueur_du_balayage_distingue_un_pire_cas_serre():
    from tradeupfinder.cli import _marque_sur

    def faux(roi):
        return SimpleNamespace(all_outcomes_profitable=roi > 0, worst_roi=roi)

    assert _marque_sur(faux(-0.30)) == ""
    assert "SERRE" in _marque_sur(faux(MARGE_PIRE_CAS / 2))
    assert "SERRE" not in _marque_sur(faux(MARGE_PIRE_CAS + 0.05))
    assert "SUR" in _marque_sur(faux(MARGE_PIRE_CAS + 0.05))
