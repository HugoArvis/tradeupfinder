"""Tests de la selection 0/1 et de la construction de panier reel.

La difference avec la selection de `scan` est subtile mais critique : une annonce
CSFloat est un objet UNIQUE. Un selecteur qui autorise la repetition produirait
un panier impossible a passer en caisse.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tradeupfinder.generator import (
    InputOption,
    Recipe,
    _select_across_collections,
    cheapest_unique_selection,
    options_from_listings,
)
from tradeupfinder.models import Rarity, Skin, Wear
from tradeupfinder.plan import horloge

SKIN = Skin(key="s", name="Arme", collection_id="c", rarity=Rarity.MIL_SPEC,
            min_float=0.0, max_float=1.0)
ETROIT = Skin(key="e", name="Etroit", collection_id="c", rarity=Rarity.MIL_SPEC,
              min_float=0.10, max_float=0.50)


def opt(cost, flt, wear=Wear.FACTORY_NEW, skin=SKIN):
    return InputOption(skin=skin, wear=wear, unit_cost=cost, float_value=flt)


@dataclass
class FakeListing:
    price: float
    float_value: float | None


# --- Selection sans repetition -----------------------------------------------

def test_une_annonce_ne_peut_servir_quune_fois():
    """Le coeur du sujet : 3 annonces ne suffisent pas pour 10 entrees."""
    options = [opt(1.0, 0.01), opt(1.0, 0.01), opt(1.0, 0.01)]

    # Le selecteur a repetition de `scan` accepte : il croit a un stock infini.
    recette = Recipe(counts=(("c", 10),), rarity=Rarity.MIL_SPEC)
    assert _select_across_collections(recette, {"c": options}, 1.0) is not None
    # Le selecteur unique refuse : il n'y a que 3 objets reels.
    assert cheapest_unique_selection(options, 10, float_budget=1.0) is None


def test_selectionne_les_moins_cheres_sous_contrainte():
    options = [opt(5.0, 0.01), opt(1.0, 0.30), opt(2.0, 0.02), opt(3.0, 0.03)]
    sel = cheapest_unique_selection(options, 2, float_budget=0.10)

    assert sel is not None
    assert len(sel) == 2
    assert len({id(o) for o in sel}) == 2  # deux objets distincts
    assert sum(o.float_value for o in sel) <= 0.10 + 1e-9
    # 2.00 + 3.00 : la moins chere (1.00) a un float trop eleve.
    assert sum(o.unit_cost for o in sel) == pytest.approx(5.0)


def test_budget_serre_force_les_bas_floats_meme_chers():
    options = [opt(1.0, 0.20), opt(1.0, 0.20), opt(9.0, 0.01), opt(9.0, 0.01)]
    sel = cheapest_unique_selection(options, 2, float_budget=0.05)
    assert sel is not None
    assert sum(o.unit_cost for o in sel) == pytest.approx(18.0)


def test_budget_inatteignable():
    options = [opt(1.0, 0.20) for _ in range(10)]
    assert cheapest_unique_selection(options, 10, float_budget=0.5) is None


def test_cas_limites():
    assert cheapest_unique_selection([], 0, 1.0) == []
    assert cheapest_unique_selection([], 5, 1.0) is None
    # Exactement le nombre requis, budget suffisant.
    options = [opt(1.0, 0.01) for _ in range(10)]
    sel = cheapest_unique_selection(options, 10, float_budget=0.2)
    assert sel is not None and len(sel) == 10


def test_les_dix_objets_sont_bien_distincts():
    options = [opt(1.0 + i * 0.1, 0.01 * (i + 1)) for i in range(20)]
    sel = cheapest_unique_selection(options, 10, float_budget=10.0)
    assert sel is not None
    assert len({id(o) for o in sel}) == 10


# --- Conversion des offres reelles -------------------------------------------

def test_le_float_reel_remplace_lhypothese():
    listings = [FakeListing(price=1.43, float_value=0.0438),
                FakeListing(price=1.47, float_value=0.0296)]
    options = options_from_listings(SKIN, listings)

    assert [o.float_value for o in options] == [0.0438, 0.0296]
    assert [o.unit_cost for o in options] == [1.43, 1.47]  # triees par prix
    # L'usure est deduite du float, pas fournie par l'appelant.
    assert all(o.wear is Wear.FACTORY_NEW for o in options)


def test_offres_inexploitables_ecartees():
    listings = [
        FakeListing(price=1.0, float_value=None),  # float inconnu
        FakeListing(price=0.0, float_value=0.05),  # prix nul
        FakeListing(price=-1.0, float_value=0.05),  # prix negatif
        FakeListing(price=2.0, float_value=0.05),  # valide
    ]
    options = options_from_listings(SKIN, listings)
    assert len(options) == 1
    assert options[0].unit_cost == 2.0


def test_float_incoherent_avec_la_base_est_rejete():
    """Un float hors du range connu du skin signale une donnee douteuse.

    On prefere ignorer l'offre plutot que de calculer une sortie sur une base
    fausse.
    """
    listings = [FakeListing(price=1.0, float_value=0.05),  # < min_float 0.10
                FakeListing(price=1.0, float_value=0.90),  # > max_float 0.50
                FakeListing(price=1.0, float_value=0.30)]  # valide
    options = options_from_listings(ETROIT, listings)
    assert len(options) == 1
    assert options[0].float_value == 0.30


def test_limitation_du_nombre_doffres_par_skin():
    listings = [FakeListing(price=float(i), float_value=0.05) for i in range(1, 21)]
    options = options_from_listings(SKIN, listings, max_per_skin=5)
    assert len(options) == 5
    # Les 5 moins cheres.
    assert [o.unit_cost for o in options] == [1.0, 2.0, 3.0, 4.0, 5.0]


def test_le_plan_porte_la_rarete_dentree():
    """Sans elle, rien en aval ne pouvait l'afficher : ni le rapport, ni le
    nom du fichier, ni l'historique de l'application web."""
    from tradeupfinder.models import Rarity
    from tradeupfinder.plan import Plan

    assert "rarity" in Plan.__dataclass_fields__
    assert Plan.__dataclass_fields__["rarity"].default is Rarity.MIL_SPEC


# --- Frais du marche de REVENTE ----------------------------------------------
# On achete sur CSFloat et on revend sur Steam. Ce n'est pas le prix d'une
# sortie qui decide d'un contrat, c'est ce qu'on encaisse : les frais Steam
# ont un plancher de 0.01 PAR FRAIS, ce qui devore les petits montants.


class FauxMarcheDeVente:
    """Source de prix minimale, pour verifier le chemin de valorisation."""

    name = "faux"

    def __init__(self, prix: dict[str, float], volume: int | None = 50):
        self.prix = prix
        self.volume = volume
        self.appels: list[str] = []

    def fetch(self, market_hash_name: str, *, use_cache: bool = True):
        from tradeupfinder.pricing.base import Quote

        self.appels.append(market_hash_name)
        p = self.prix.get(market_hash_name)
        if p is None:
            return None
        return Quote(market_hash_name=market_hash_name, source="faux",
                     lowest_price=p, median_price=p, volume=self.volume,
                     currency="USD")


def _pricer(prix_steam, **kw):
    from tradeupfinder.fees import STEAM
    from tradeupfinder.plan import CSFloatPricer

    marche = FauxMarcheDeVente(prix_steam, **kw)
    return CSFloatPricer(source=None, safety_margin=0.0,
                         sell_source=marche, sell_fees=STEAM), marche


def test_le_plancher_de_frais_steam_devore_les_petits_montants():
    """Regle du domaine : 0.01 minimum PAR frais, il y en a deux.

    A 0.03 le vendeur touche 0.01 -- 66 % de frais. Un modele a taux fixe
    annoncerait 0.026 et rendrait rentable un contrat qui perd.
    """
    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    pricer, _ = _pricer({nom: 0.03})
    assert pricer.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(0.01)

    pricer, _ = _pricer({nom: 0.07})
    # 0.05 net : 28.6 % de frais, tres loin des 13 % du haut de l'echelle.
    assert pricer.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(0.05)

    pricer, _ = _pricer({nom: 10.0})
    net = pricer.sell_net(SKIN, Wear.FACTORY_NEW)
    assert 0.86 < net / 10.0 < 0.88  # regime normal : ~13 %


def test_sans_prix_de_vente_ni_marche_de_repli_la_sortie_ne_vaut_rien():
    """Mieux vaut une sortie sans prix qu'un prix invente.

    Le repli sur CSFloat suppose une source CSFloat. Sans elle, il n'y a rien
    a quoi se rabattre -- et c'est un fait, pas une panne a masquer.
    """
    pricer, _ = _pricer({})
    assert pricer.source is None
    assert pricer.sell_net(SKIN, Wear.FACTORY_NEW) is None


def test_une_sortie_sans_prix_steam_se_rabat_sur_csfloat():
    """Le repli est CONSERVATEUR : CSFloat rend 17 a 37 % de moins que Steam.

    Un contrat rentable ainsi valorise l'est donc forcement sur Steam. Sans ce
    repli, une panne de Steam rend tout le balayage inexploitable -- mesure du
    22 septembre, 9 collections sur 88 et zero enregistree.
    """
    from tradeupfinder.fees import STEAM
    from tradeupfinder.plan import CSFloatPricer

    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    marche = FauxMarcheDeVente({})          # Steam ne connait rien
    p = CSFloatPricer(source=object(), sell_source=marche, sell_fees=STEAM,
                      safety_margin=0.0, sell_fee=0.02)
    p._book[nom] = [(0.01, 10.0)]           # mais CSFloat a des annonces

    assert p.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(9.8)
    assert p.replis == 1


def test_le_float_ne_change_pas_le_prix_quand_on_revend_sur_steam():
    """Steam n'affiche pas le float, donc ne le price pas.

    Viser 0.001 plutot que 0.06 dans un meme palier ne rapporte rien de plus :
    le modele ne doit pas payer une prime pour un avantage inexistant.
    """
    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    pricer, _ = _pricer({nom: 10.0})
    bas = pricer.sell_net_at_float(SKIN, Wear.FACTORY_NEW, False, 0.001)
    haut = pricer.sell_net_at_float(SKIN, Wear.FACTORY_NEW, False, 0.060)
    assert bas == haut == pricer.sell_net(SKIN, Wear.FACTORY_NEW)


def test_la_liquidite_est_lue_sur_le_marche_de_vente_sans_requete_de_plus():
    """Le volume arrive avec la cotation ; l'interroger a part coute un appel."""
    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    pricer, marche = _pricer({nom: 10.0}, volume=98)

    pricer.sell_net(SKIN, Wear.FACTORY_NEW)
    stats = pricer.sales_stats(nom)

    assert stats["ventes_jour"] == 98
    assert marche.appels == [nom]  # une seule cotation pour prix ET volume


def test_sans_marche_de_vente_le_comportement_dorigine_est_conserve():
    """Le mode historique -- revendre sur CSFloat -- reste disponible."""
    from tradeupfinder.plan import CSFloatPricer

    pricer = CSFloatPricer(source=None, sell_fee=0.02, safety_margin=0.0)
    pricer._book[SKIN.market_hash_name(Wear.FACTORY_NEW)] = [(0.01, 10.0)]
    assert pricer.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(9.8)


def test_les_frais_sappliquent_avant_la_conversion_de_devise():
    """Le plancher de Steam vaut 0,01 dans la devise ou l'on encaisse.

    Convertir d'abord puis appliquer les frais deplace le plancher, et le
    deplace precisement la ou il decide : en bas de l'echelle.
    """
    from tradeupfinder.fees import STEAM, steam_net_proceeds

    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    eur_vers_usd = 1 / 0.92
    pricer, _ = _pricer({nom: 0.08})
    pricer.sell_to_usd = eur_vers_usd

    # 0,08 EUR -> 0,06 EUR net -> converti ensuite.
    attendu = steam_net_proceeds(0.08) * eur_vers_usd
    assert pricer.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(attendu)

    # L'ordre inverse donnerait un autre chiffre : c'est bien un choix, pas
    # une equivalence.
    a_lenvers = STEAM.net_from_sale(0.08 * eur_vers_usd)
    assert a_lenvers != pytest.approx(attendu, rel=0.01)


def test_sans_conversion_le_net_reste_dans_la_devise_dorigine():
    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    pricer, _ = _pricer({nom: 0.08})
    assert pricer.sell_to_usd == 1.0
    assert pricer.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(0.06)


# --- Prix demande contre prix negocie ----------------------------------------
# La methode des guides : ce qui compte n'est pas ce qu'un vendeur DEMANDE,
# c'est ce a quoi les transactions se CONCLUENT. Les deux chiffres divergent,
# et pas toujours dans le meme sens.


class MarcheAvecHistorique(FauxMarcheDeVente):
    """Source distinguant la plus basse annonce du prix median des ventes."""

    def __init__(self, annonces: dict[str, float], ventes: dict[str, float]):
        super().__init__(annonces)
        self.ventes = ventes

    def fetch(self, market_hash_name: str, *, use_cache: bool = True):
        from tradeupfinder.pricing.base import Quote

        self.appels.append(market_hash_name)
        if market_hash_name not in self.prix:
            return None
        return Quote(market_hash_name=market_hash_name, source="faux",
                     lowest_price=self.prix[market_hash_name],
                     median_price=self.ventes.get(market_hash_name),
                     volume=50, currency="EUR")


def _pricer_historique(annonces, ventes, basis):
    from tradeupfinder.fees import STEAM
    from tradeupfinder.plan import CSFloatPricer

    marche = MarcheAvecHistorique(annonces, ventes)
    return CSFloatPricer(source=None, safety_margin=0.0, sell_source=marche,
                         sell_fees=STEAM, sell_basis=basis)


def test_la_base_ventes_retient_le_prix_negocie_pas_le_prix_demande():
    """Mesure sur une sortie Bank : affichee 0,28, vendue 0,24."""
    from tradeupfinder.fees import steam_net_proceeds

    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    ventes = _pricer_historique({nom: 0.28}, {nom: 0.24}, "sales")
    annonces = _pricer_historique({nom: 0.28}, {nom: 0.24}, "listing")

    assert ventes.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(
        steam_net_proceeds(0.24))
    # En base "listing" on retient la plus prudente des deux, donc 0,24 aussi
    # ici : `sell_reference` prend le minimum. La difference se voit quand le
    # prix negocie est SUPERIEUR au prix demande.
    assert annonces.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(
        steam_net_proceeds(0.24))


def test_un_prix_negocie_superieur_a_l_annonce_est_plafonne():
    """Le Galil Tuxedo se vendait 0,91 alors qu'il s'affichait 0,88.

    Ce test affirmait le contraire jusqu'au 20 septembre : que la base
    "ventes" devait retenir 0,91. C'etait faux, et la meme erreur a valorise
    un M4A4 | Radiation Hazard (FT) a 165 EUR sur UNE vente alors qu'un
    exemplaire etait affiche a 35,65.

    On ne vend pas au-dessus de la plus basse annonce : personne n'achete le
    second exemplaire quand le premier est moins cher. Les deux bases
    coincident donc ici, et c'est normal.
    """
    from tradeupfinder.fees import steam_net_proceeds

    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    ventes = _pricer_historique({nom: 0.88}, {nom: 0.91}, "sales")
    annonces = _pricer_historique({nom: 0.88}, {nom: 0.91}, "listing")

    attendu = pytest.approx(steam_net_proceeds(0.88))
    assert ventes.sell_net(SKIN, Wear.FACTORY_NEW) == attendu
    assert annonces.sell_net(SKIN, Wear.FACTORY_NEW) == attendu


def test_sans_historique_de_vente_on_retombe_sur_l_annonce():
    """Un objet jamais vendu n'est pas un objet gratuit."""
    from tradeupfinder.fees import steam_net_proceeds

    nom = SKIN.market_hash_name(Wear.FACTORY_NEW)
    p = _pricer_historique({nom: 0.50}, {}, "sales")
    assert p.sell_net(SKIN, Wear.FACTORY_NEW) == pytest.approx(
        steam_net_proceeds(0.50))


def test_un_marche_de_revente_en_panne_est_reconnu():
    """Trois refus d'affilee ne sont plus un hasard, c'est une panne.

    Mesure du 22 septembre : un balayage de nuit a fait 9 collections sur 88
    en 155 minutes, presque entierement passees a attendre des 429 -- 75 s de
    backoff par nom, pour un echec certain d'avance.
    """
    import urllib.error

    from tradeupfinder.fees import STEAM
    from tradeupfinder.plan import CSFloatPricer

    class MarcheMort:
        name = "steam"

        def fetch(self, nom, *, use_cache=True):
            raise urllib.error.URLError("429")

    p = CSFloatPricer(source=None, sell_source=MarcheMort(), sell_fees=STEAM)
    assert not p.revente_en_panne
    for i in range(3):
        p.sell_net(SKIN, Wear.FACTORY_NEW) if i else None
        p._quote_de_vente(f"objet {i}")
    assert p.revente_en_panne


def test_une_cotation_reussie_remet_le_compteur_a_zero():
    """Deux echecs isoles separes par une reussite ne sont pas une panne."""
    from tradeupfinder.fees import STEAM
    from tradeupfinder.plan import CSFloatPricer

    class MarcheCapricieux:
        name = "steam"

        def __init__(self):
            self.n = 0

        def fetch(self, nom, *, use_cache=True):
            from tradeupfinder.pricing.base import Quote

            self.n += 1
            if self.n % 2:
                raise RuntimeError("refus")
            return Quote(market_hash_name=nom, source="steam", lowest_price=1.0,
                         median_price=1.0, volume=50, currency="EUR")

    p = CSFloatPricer(source=None, sell_source=MarcheCapricieux(), sell_fees=STEAM)
    for i in range(6):
        p._quote_de_vente(f"objet {i}")
    assert not p.revente_en_panne


def test_un_marche_en_panne_nest_plus_interroge():
    """Le repli ne suffit pas : il faut aussi cesser d'attendre.

    Chaque tentative sur un marche qui refuse coute 75 s de backoff. Sans ce
    court-circuit, le balayage se rabat correctement mais reste aussi lent
    qu'avant -- 37 minutes d'attente par collection pour un echec connu des le
    troisieme nom.
    """
    from tradeupfinder.fees import STEAM
    from tradeupfinder.plan import CSFloatPricer

    class MarcheMortCompteur:
        name = "steam"

        def __init__(self):
            self.appels = 0

        def fetch(self, nom, *, use_cache=True):
            self.appels += 1
            raise RuntimeError("429")

    marche = MarcheMortCompteur()
    p = CSFloatPricer(source=None, sell_source=marche, sell_fees=STEAM)
    for i in range(20):
        p._quote_de_vente(f"objet {i}")

    assert p.revente_en_panne
    assert marche.appels == 3, f"{marche.appels} appels au lieu de 3"


# --- Profondeur du carnet ----------------------------------------------------
# `plan` retient par construction les annonces les MOINS cheres : tout autre
# acheteur faisant le meme calcul les prend avant nous. La question n'est donc
# pas seulement "ce contrat est-il rentable" mais "l'est-il encore si je
# n'arrive pas premier".


def _plan_factice(cout_base, cout_profond, ev):
    """Un Plan minimal, pour exercer les seules proprietes de profondeur."""
    from tradeupfinder.plan import Plan

    class FauxResultat:
        ev_net = ev
        ev_profit = ev - cout_base
        cost = cout_base
        outcomes = ()

        @property
        def profitability(self):
            return ev / cout_base

    return Plan(result=FauxResultat(), options=(), collection=None,
                listings_examined=0, deep_cost=cout_profond)


def test_un_contrat_profond_reste_rentable_sans_arriver_premier():
    """Mesure sur The Dead Hand Collection : 942 annonces exploitables, 5
    points perdus seulement a profondeur 4."""
    p = _plan_factice(cout_base=1.19, cout_profond=1.25, ev=1.36)
    assert p.result.profitability == pytest.approx(1.143, abs=0.01)
    assert p.deep_profitability == pytest.approx(1.088, abs=0.01)
    assert not p.fragile


def test_un_contrat_qui_ne_tient_qu_en_arrivant_premier_est_fragile():
    """Le cas dangereux : rentable sur le papier, perdant des que quelques
    annonces sont prises. C'est une course, pas une occasion."""
    p = _plan_factice(cout_base=1.00, cout_profond=1.40, ev=1.10)
    assert p.result.profitability >= 1.0
    assert p.deep_profitability < 1.0
    assert p.fragile


def test_un_panier_impossible_en_profondeur_est_fragile():
    """Si le panier ne peut meme plus etre compose, c'est le cas le plus
    fragile -- et `None` ne doit surtout pas se lire comme "pas de probleme"."""
    p = _plan_factice(cout_base=1.00, cout_profond=None, ev=1.50)
    assert p.deep_profitability is None
    assert p.fragile


def test_un_contrat_deja_perdant_n_est_pas_dit_fragile():
    """La fragilite qualifie ce qui BASCULE : un contrat perdant des le depart
    est simplement perdant, et le marquer fragile noierait le signal."""
    p = _plan_factice(cout_base=1.00, cout_profond=1.40, ev=0.80)
    assert p.result.profitability < 1.0
    assert not p.fragile


# --- Budget de temps ---------------------------------------------------------
# Le controle ne s'exercait qu'ENTRE deux collections. Or une seule collection
# peut prendre des heures quand un marche refuse : chaque cotation paie 75 s de
# backoff et certaines collections ont plus de cent sorties. Un balayage a
# tourne 978 minutes pour un budget demande de 240.


def test_le_budget_est_respecte_pendant_la_collecte_des_annonces():
    """L'echeance doit couper AVANT la premiere cotation si elle est passee.

    Sinon la tache planifiee, que Windows tue a 3 h, serait coupee en plein
    milieu -- donc sans rien enregistrer de la collection en cours.
    """

    from tradeupfinder.db import SkinDatabase
    from tradeupfinder.models import Rarity
    from tradeupfinder.plan import BudgetEpuise, build_plan

    RAW = {"version": "t", "collections": [{
        "id": "c", "name": "C", "skins": [
            {"key": "i", "name": "Arme", "rarity": "Mil-Spec Grade",
             "min_float": 0.0, "max_float": 1.0},
            {"key": "o", "name": "Sortie", "rarity": "Restricted",
             "min_float": 0.0, "max_float": 1.0}]}]}
    db = SkinDatabase.from_dict(RAW)

    class SourceQuiCompte:
        def __init__(self):
            self.appels = 0

        def listings(self, nom, limit=30):
            self.appels += 1
            return []

    src = SourceQuiCompte()
    with pytest.raises(BudgetEpuise):
        build_plan(db, db.collection("c"), Rarity.MIL_SPEC, src,
                   deadline=horloge() - 1)
    assert src.appels == 0, "aucune cotation ne doit partir apres l'echeance"


def test_sans_echeance_le_comportement_est_inchange():
    """Le budget est optionnel : `plan` en ligne de commande n'en a pas."""
    from tradeupfinder.plan import _verifie_budget

    _verifie_budget(None)          # ne doit rien lever


def test_une_echeance_future_ne_coupe_pas():

    from tradeupfinder.plan import _verifie_budget

    _verifie_budget(horloge() + 3600)


def test_le_budget_coupe_aussi_la_valorisation_des_sorties():
    """C'est LA que le temps part : une collection a plus de cent sorties.

    Le controle en amont -- entre deux collections, puis dans la collecte des
    entrees -- ne suffisait pas : `evaluate()` cote chaque sortie une par une,
    et cette boucle-la echappait au budget.
    """

    from tradeupfinder.fees import STEAM
    from tradeupfinder.plan import BudgetEpuise, CSFloatPricer

    class MarcheCompteur:
        name = "steam"

        def __init__(self):
            self.appels = 0

        def fetch(self, nom, *, use_cache=True):
            self.appels += 1
            from tradeupfinder.pricing.base import Quote
            return Quote(market_hash_name=nom, source="steam", lowest_price=1.0,
                         median_price=1.0, volume=50, currency="EUR")

    marche = MarcheCompteur()
    p = CSFloatPricer(source=None, sell_source=marche, sell_fees=STEAM,
                      deadline=horloge() - 1)
    with pytest.raises(BudgetEpuise):
        p.sell_net(SKIN, Wear.FACTORY_NEW)
    assert marche.appels == 0, "aucune cotation apres l'echeance"


# --- Le prix d'ordre OBJET PAR OBJET ------------------------------------------
# Un budget total ne se place pas : on pose un ordre par objet, a un prix. Tant
# que `_cout_ailleurs` sommait les prix Steam puis les jetait, la carte ne
# pouvait donner qu'un budget global -- et les ordres devaient vivre dans un
# onglet separe qui refaisait tout le calcul.


class _PlanMinimal:
    """Juste ce que `steam_order_lines` lit, sans construire un vrai plan."""

    def __init__(self, ev_net, alt_cost, alt_prices, options):
        self.result = type("R", (), {"ev_net": ev_net})()
        self.alt_cost = alt_cost
        self.alt_prices = alt_prices
        self.options = options

    steam_order_budget = None  # remplace ci-dessous par la vraie methode
    steam_order_lines = None


def _plan_minimal(ev_net, alt_cost, alt_prices, noms):
    from tradeupfinder.plan import Plan

    p = _PlanMinimal(ev_net, alt_cost, alt_prices,
                     tuple(type("O", (), {"name": n})() for n in noms))
    # On emprunte les vraies methodes : le test doit exercer le code livre,
    # pas une copie.
    p.steam_order_budget = Plan.steam_order_budget.__get__(p)
    p.steam_order_lines = Plan.steam_order_lines.__get__(p)
    return p


def test_le_prix_dordre_se_deduit_du_prix_steam_de_chaque_objet():
    """Le budget est reparti proportionnellement : le MEME rabais partout.

    Repartir autrement supposerait de savoir sur quels objets les vendeurs
    cedent le plus, ce qu'aucune donnee ici ne dit.
    """
    # EV 12, rendement visé +20 % -> budget 10. Panier Steam a 20 -> facteur 0.5.
    plan = _plan_minimal(12.0, 20.0, {"A": 2.0, "B": 1.0}, ["A"] * 9 + ["B"])
    lignes = {l["name"]: l for l in plan.steam_order_lines()}

    assert lignes["A"]["quantity"] == 9 and lignes["B"]["quantity"] == 1
    assert lignes["A"]["order_price"] == pytest.approx(1.0)
    assert lignes["B"]["order_price"] == pytest.approx(0.5)
    # Le total des ordres ne DEPASSE pas le budget -- c'est tout l'objet de
    # l'arrondi vers le bas.
    total = sum(l["quantity"] * l["order_price"] for l in lignes.values())
    assert total <= plan.steam_order_budget() + 1e-9


def test_le_prix_dordre_sarrondit_vers_le_BAS():
    """Arrondir vers le haut depasserait le budget et mangerait la marge."""
    # facteur = 10/20 = 0.5 ; 0.07 * 0.5 = 0.035 -> 0.03, pas 0.04.
    plan = _plan_minimal(12.0, 20.0, {"A": 0.07}, ["A"] * 10)
    assert plan.steam_order_lines()[0]["order_price"] == pytest.approx(0.03)


def test_larrondi_vers_le_bas_ne_perd_pas_un_centime_au_binaire():
    """0.58 * 0.5 vaut 0.29, mais 28.999999999999996 une fois multiplie par
    100 : `int()` tronquait a 0.28. Releve par la relecture de la PR #4."""
    plan = _plan_minimal(12.0, 20.0, {"A": 0.58}, ["A"] * 10)
    assert plan.steam_order_lines()[0]["order_price"] == 0.29


def test_un_ordre_sous_le_plancher_steam_est_signale():
    """Un ordre sous 0.03 ne sera jamais servi : aucun rabais ne le sauve."""
    plan = _plan_minimal(12.0, 20.0, {"A": 0.03}, ["A"] * 10)
    assert plan.steam_order_lines()[0]["below_floor"] is True


def test_sans_prix_steam_il_ny_a_pas_de_prix_dordre():
    """Un detail incomplet vaut moins que pas de detail : on renvoie None
    plutot que des ordres pour une partie du panier seulement."""
    assert _plan_minimal(12.0, 20.0, None, ["A"] * 10).steam_order_lines() is None
    assert _plan_minimal(12.0, None, {"A": 1.0}, ["A"] * 10).steam_order_lines() is None
    # Un nom du panier absent des prix : meme conclusion.
    plan = _plan_minimal(12.0, 20.0, {"A": 1.0}, ["A"] * 9 + ["B"])
    assert plan.steam_order_lines() is None


# --- Paniers suivants --------------------------------------------------------
# Le panier n. 1 ne se refait pas -- ses annonces sont uniques -- mais le carnet
# en contient souvent d'autres. Les paniers suivants disent combien de contrats
# on peut lancer en parallele, sans une requete de plus.


def _annonces(prix, flt=0.05):
    return [InputOption(skin=SKIN, wear=Wear.FACTORY_NEW, unit_cost=p,
                        float_value=flt, listing_id=f"L{i}-{p}-{flt}")
            for i, p in enumerate(prix)]


def _plan_paniers(toutes, ev, budget):
    from tradeupfinder.plan import Plan

    premier = tuple(cheapest_unique_selection(toutes, 10, budget))

    class FauxResultat:
        ev_net = ev
        outcomes = ()

    return Plan(result=FauxResultat(), options=premier, collection=None,
                listings_examined=len(toutes), float_budget=budget)


def test_les_paniers_suivants_reprennent_les_annonces_restantes():
    from tradeupfinder.plan import _paniers_suivants

    # 30 annonces de 1.00 a 1.29 : paniers a 10.45, 11.45, 12.45.
    toutes = _annonces([1.0 + 0.01 * i for i in range(30)])
    plan = _plan_paniers(toutes, ev=12.0, budget=0.6)
    suivants = _paniers_suivants(toutes, plan)

    # Le n. 2 tient (12 / 11.45), le n. 3 non (12 / 12.45) : arret.
    assert len(suivants) == 1
    assert sum(o.unit_cost for o in suivants[0]) == pytest.approx(11.45)
    assert plan.basket_profitability(suivants[0]) == pytest.approx(1.048, abs=1e-3)
    # Aucune annonce n'est achetee deux fois.
    ids = [o.listing_id for o in plan.options + suivants[0]]
    assert len(ids) == len(set(ids)) == 20


def test_les_paniers_suivants_gardent_la_contrainte_de_float():
    """Une annonce bon marche mais trop haute en float changerait les sorties
    de palier : c'est un autre contrat, pas un panier de plus."""
    from tradeupfinder.plan import _paniers_suivants

    toutes = (_annonces([1.0] * 10)                 # le panier n. 1
              + _annonces([0.5] * 10, flt=0.50)     # moins cheres, trop hautes
              + _annonces([1.1] * 10))              # le vrai panier n. 2
    plan = _plan_paniers(toutes, ev=20.0, budget=0.6)
    (suivant,) = _paniers_suivants(toutes, plan)
    assert all(o.float_value == 0.05 for o in suivant)
    assert sum(o.unit_cost for o in suivant) == pytest.approx(11.0)


def test_pas_de_paniers_suivants_sans_contrainte_de_float_connue():
    from tradeupfinder.plan import Plan, _paniers_suivants

    toutes = _annonces([1.0] * 30)
    plan = Plan(result=None, options=tuple(toutes[:10]), collection=None,
                listings_examined=30)
    assert _paniers_suivants(toutes, plan) == ()


# --- Points testes et tolerance de float --------------------------------------
# La valeur d'une sortie ne depend que de son palier : seules les frontieres
# d'usure sont testees, et la tolerance se mesure a la VRAIE frontiere.


def test_la_distance_se_mesure_a_la_vraie_frontiere():
    from tradeupfinder.plan import _distance_a_la_falaise

    frontieres = [0.0, 0.1429, 0.1892, 1.0]
    assert _distance_a_la_falaise(0.18, frontieres) == pytest.approx(0.0092)
    # Pile sur une frontiere : c'est la suivante qui compte.
    assert _distance_a_la_falaise(0.1429, frontieres) == pytest.approx(0.0463)


def _plan_sur_faux_carnet():
    """Entree et sortie de range 0-1. Les dix Factory New a 0,068 sont les
    moins cheres : elles tiennent sous la limite du palier Minimal Wear, mais
    sortent en Factory New -- a 0,002 de la frontiere 0,07."""
    from collections import Counter

    from tradeupfinder.db import SkinDatabase
    from tradeupfinder.models import Rarity
    from tradeupfinder.plan import build_plan

    db = SkinDatabase.from_dict({"version": "t", "collections": [{
        "id": "c", "name": "C", "skins": [
            {"key": "i", "name": "Arme", "rarity": "Mil-Spec Grade",
             "min_float": 0.0, "max_float": 1.0},
            {"key": "o", "name": "Sortie", "rarity": "Restricted",
             "min_float": 0.0, "max_float": 1.0}]}]})
    carnet = {
        "Arme (Factory New)": [FakeListing(1.0, 0.068) for _ in range(10)],
        "Arme (Minimal Wear)": [FakeListing(1.5, 0.10) for _ in range(10)],
        "Sortie (Factory New)": [FakeListing(30.0, 0.01)],
        "Sortie (Minimal Wear)": [FakeListing(12.0, 0.10)],
    }

    class Source:
        def __init__(self):
            self.lectures = Counter()

        def listings(self, nom, limit=30):
            self.lectures[nom] += 1
            return carnet.get(nom, [])

        def daily_sales(self, nom):
            return None

        def sales_history(self, nom):
            return []

    src = Source()
    return build_plan(db, db.collection("c"), Rarity.MIL_SPEC, src), src


def test_la_tolerance_annoncee_est_la_vraie():
    """Mesurer par rapport a la limite donnee a la selection (0,15) annoncait
    0,082 de marge pour un panier a 0,002 de la falaise."""
    plan, _ = _plan_sur_faux_carnet()
    assert plan is not None
    assert sum(o.normalized for o in plan.options) / 10 == pytest.approx(0.068)
    assert plan.result.cliff_distance == pytest.approx(0.002)


def test_les_usures_de_sortie_inatteignables_ne_sont_pas_lues():
    """Lire toutes les usures de toutes les sorties coutait du quota sans
    jamais changer de resultat : la valeur ne depend que du palier atteint."""
    _, src = _plan_sur_faux_carnet()
    assert src.lectures["Sortie (Battle-Scarred)"] == 0
    assert src.lectures["Sortie (Well-Worn)"] == 0


def test_la_mise_en_veille_n_epuise_pas_le_budget(monkeypatch):
    """Mesure le 19 octobre 2026 : un passage d'une heure, portable mis en
    veille, s'est arrete au reveil "apres 1018 min" en ayant tourne un quart
    d'heure. L'horloge murale avance pendant la veille, pas l'horloge des
    budgets."""
    import time as _t

    from tradeupfinder.plan import _verifie_budget

    echeance = horloge() + 60
    reel = _t.time()
    monkeypatch.setattr(_t, "time", lambda: reel + 17 * 3600)  # une nuit
    _verifie_budget(echeance)  # ne doit rien lever


# --- Deux collections ---------------------------------------------------------
# Les contrats gagnants des guides publics melangent presque toujours une
# collection principale et un "remplissage" : quelques entrees a bas float
# d'une autre collection, qui font tomber la moyenne sous un palier.


AUTRE = Skin(key="a", name="Autre", collection_id="d", rarity=Rarity.MIL_SPEC,
             min_float=0.0, max_float=1.0)


def test_la_selection_mixte_est_exacte():
    """Comparee a l'enumeration de toutes les combinaisons, sur des carnets
    tires au hasard : meme cout minimal, a chaque repartition et budget."""
    import itertools
    import random

    from tradeupfinder.generator import cheapest_mixed_selection

    hasard = random.Random(7)
    for _ in range(40):
        a = [opt(round(hasard.uniform(0.1, 3), 2), round(hasard.uniform(0, 0.6), 3))
             for _ in range(7)]
        b = [opt(round(hasard.uniform(0.1, 3), 2), round(hasard.uniform(0, 0.6), 3),
                 skin=AUTRE) for _ in range(7)]
        budget = hasard.uniform(0.3, 2.0)
        for n_a in range(0, 6):
            sel = cheapest_mixed_selection(a, b, n_a, budget, total=5)
            meilleur = None
            for ca in itertools.combinations(a, n_a):
                for cb in itertools.combinations(b, 5 - n_a):
                    if sum(o.normalized for o in ca + cb) <= budget + 1e-9:
                        cout = sum(o.unit_cost for o in ca + cb)
                        meilleur = cout if meilleur is None else min(meilleur, cout)
            if meilleur is None:
                assert sel is None
            else:
                assert sel is not None
                assert sum(o.unit_cost for o in sel) == pytest.approx(meilleur)
                assert sum(1 for o in sel if o.skin is SKIN) == n_a
                assert sum(o.normalized for o in sel) <= budget + 1e-9


def _carnet_mixte():
    from collections import Counter

    from tradeupfinder.db import SkinDatabase

    db = SkinDatabase.from_dict({"version": "t", "collections": [
        {"id": "c", "name": "Principale", "skins": [
            {"key": "ci", "name": "Entree C", "rarity": "Mil-Spec Grade",
             "min_float": 0.0, "max_float": 1.0},
            {"key": "co", "name": "Sortie C", "rarity": "Restricted",
             "min_float": 0.0, "max_float": 1.0}]},
        {"id": "d", "name": "Remplissage", "skins": [
            {"key": "di", "name": "Entree D", "rarity": "Mil-Spec Grade",
             "min_float": 0.0, "max_float": 1.0},
            {"key": "do", "name": "Sortie D", "rarity": "Restricted",
             "min_float": 0.0, "max_float": 1.0}]},
    ]})
    carnet = {
        # La principale n'existe qu'en Minimal Wear a 0,10 : seule, sa sortie
        # tombe en Minimal Wear (12).
        "Entree C (Minimal Wear)": [FakeListing(1.0, 0.10) for _ in range(10)],
        # Le remplissage, a 0,01, fait tomber la moyenne sous 0,07.
        "Entree D (Factory New)": [FakeListing(1.0, 0.01) for _ in range(10)],
        "Sortie C (Factory New)": [FakeListing(30.0, 0.01)],
        "Sortie C (Minimal Wear)": [FakeListing(12.0, 0.10)],
        "Sortie D (Factory New)": [FakeListing(10.0, 0.01)],
        "Sortie D (Minimal Wear)": [FakeListing(8.0, 0.10)],
    }

    class Source:
        def __init__(self):
            self.lectures = Counter()

        def listings(self, nom, limit=30):
            self.lectures[nom] += 1
            return [FakeListing(l.price, l.float_value) for l in carnet.get(nom, [])]

        def daily_sales(self, nom):
            return None

        def sales_history(self, nom):
            return []

    return db, Source()


def test_le_remplissage_fait_passer_la_principale_un_palier_plus_haut():
    from tradeupfinder.plan import build_plan, build_plan_mixte

    db, src = _carnet_mixte()
    mono = build_plan(db, db.collection("c"), Rarity.MIL_SPEC, src)
    mixte = build_plan_mixte(db, db.collection("c"), db.collection("d"),
                             Rarity.MIL_SPEC, src)

    assert mixte is not None and mixte.remplissage is db.collection("d")
    assert 1 <= mixte.n_principale < 10
    # Les dix entrees respectent la repartition annoncee.
    assert sum(1 for o in mixte.options if o.skin.collection_id == "c") == mixte.n_principale
    # Et la principale sort en Factory New : le melange bat le contrat mono.
    assert mixte.result.ev_net > mono.result.ev_net
    assert "Principale + Remplissage" in mixte.nom


def test_sans_gain_le_melange_rend_le_contrat_mono():
    """La repartition 10/0 est testee dans le meme calcul : un remplissage
    qui ne rapporte rien ne doit jamais etre impose."""
    from tradeupfinder.plan import build_plan_mixte

    db, src = _carnet_mixte()
    # Plus aucune annonce pour les sorties du remplissage : chaque entree D
    # coute 1 et ne rapporte rien, et la principale n'a pas besoin de son
    # bas float pour rester ou elle est.
    lire = src.listings
    src.listings = lambda nom, limit=30: [] if nom.startswith("Sortie D") else lire(nom, limit)
    src_c = db.collection("c")
    # Principale a 0,01 : deja en Factory New, rien a gagner a melanger.
    lire_c = src.listings
    src.listings = lambda nom, limit=30: (
        [FakeListing(1.0, 0.01) for _ in range(10)] if nom == "Entree C (Factory New)"
        else [] if nom == "Entree C (Minimal Wear)" else lire_c(nom, limit))
    mixte = build_plan_mixte(db, src_c, db.collection("d"), Rarity.MIL_SPEC, src)
    assert mixte is not None
    assert mixte.n_principale == 10 and mixte.remplissage is None
    assert mixte.nom == "Principale"


# --- Melanges dans le balayage ---------------------------------------------------


def test_la_source_memorisee_ne_fait_chaque_appel_qu_une_fois():
    from tradeupfinder.plan import SourceMemorisee
    from tradeupfinder.pricing.http import RateLimited

    class Source:
        appels = 0
        refus = 1

        def listings(self, nom, limit=30):
            if self.refus:
                self.refus -= 1
                raise RateLimited("429")
            self.appels += 1
            return [nom]

    brute = Source()
    src = SourceMemorisee(brute)
    # Un refus de quota n'est pas memorise : l'appel suivant est refait.
    with pytest.raises(RateLimited):
        src.listings("X")
    assert src.listings("X") == ["X"] and src.listings("X") == ["X"]
    assert brute.appels == 1


def _plan_factice_mono(prof, profit):
    import types

    return types.SimpleNamespace(result=types.SimpleNamespace(
        profitability=prof, ev_profit=profit))


def test_un_melange_qui_bat_ses_deux_monos_est_retenu():
    from tradeupfinder.plan import build_plan, melanges_gagnants

    db, src = _carnet_mixte()
    mono_c = build_plan(db, db.collection("c"), Rarity.MIL_SPEC, src)
    candidats = [(db.collection("d"), _plan_factice_mono(1.0, -0.69))]
    trouves = melanges_gagnants(db, db.collection("c"), mono_c, candidats,
                                Rarity.MIL_SPEC, src)
    assert len(trouves) == 1
    assert trouves[0].remplissage is db.collection("d")
    assert trouves[0].result.ev_profit > mono_c.result.ev_profit + 0.05


def test_rien_n_est_essaye_loin_du_point_mort():
    from tradeupfinder.plan import melanges_gagnants

    db, src = _carnet_mixte()
    candidats = [(db.collection("d"), _plan_factice_mono(1.0, 0.0))]
    assert melanges_gagnants(db, db.collection("c"), _plan_factice_mono(0.80, -2.0),
                             candidats, Rarity.MIL_SPEC, src) == []
    # Et un candidat loin du point mort n'est pas essaye non plus.
    assert melanges_gagnants(db, db.collection("c"), _plan_factice_mono(1.0, 0.0),
                             [(db.collection("d"), _plan_factice_mono(0.5, -5))],
                             Rarity.MIL_SPEC, src) == []
    assert sum(src.lectures.values()) == 0

# --- Valorisation aux ventes recentes -------------------------------------------
# Une annonce est un prix DEMANDE. Quand les ventes recentes se sont faites plus
# bas, la sortie vaut ce qui s'est vendu, pas ce qui est affiche.


def _plan_avec_ventes(ventes):
    from dataclasses import dataclass as _dc

    from tradeupfinder.db import SkinDatabase
    from tradeupfinder.plan import build_plan

    @_dc
    class Vente:
        price: float
        float_value: float | None = None
        plain: bool = True

    db = SkinDatabase.from_dict({"version": "t", "collections": [{
        "id": "c", "name": "C", "skins": [
            {"key": "i", "name": "Arme", "rarity": "Mil-Spec Grade",
             "min_float": 0.0, "max_float": 1.0},
            {"key": "o", "name": "Sortie", "rarity": "Restricted",
             "min_float": 0.0, "max_float": 1.0}]}]})
    carnet = {"Arme (Factory New)": [FakeListing(1.0, 0.02) for _ in range(10)],
              "Sortie (Factory New)": [FakeListing(20.0, 0.01)]}

    class Source:
        def listings(self, nom, limit=30):
            return carnet.get(nom, [])

        def daily_sales(self, nom, jours=7):
            return [{"ventes": 4}]

        def sales_history(self, nom):
            if nom != "Sortie (Factory New)":
                return []
            return [Vente(*v) if isinstance(v, tuple) else Vente(v) for v in ventes]

    return build_plan(db, db.collection("c"), Rarity.MIL_SPEC, Source())


def test_des_ventes_plus_basses_que_l_annonce_abaissent_la_valeur():
    plan = _plan_avec_ventes([14.0, 15.0, 15.0, 16.0, 17.0])
    assert plan.sur_ventes == 1
    # 15 (mediane des ventes) au lieu de 20 (annonce), frais et marge deduits.
    assert plan.result.ev_net == pytest.approx(15.0 * 0.98 * 0.95)


def test_des_ventes_plus_hautes_ne_relevent_jamais_la_valeur():
    plan = _plan_avec_ventes([25.0, 26.0, 27.0, 28.0, 29.0])
    assert plan.sur_ventes == 0
    assert plan.result.ev_net == pytest.approx(20.0 * 0.98 * 0.95)


def test_la_sortie_se_plafonne_aux_ventes_proches_de_son_float():
    """La sortie tombe a 0,02. Les ventes a bas float, plus cheres, tiraient
    la mediane du palier au-dessus de l'annonce : rien n'etait abaisse. Pres
    de 0,02, on vend a 14, pas a 30."""
    pres = [(14.0, 0.019 + i * 0.0004) for i in range(6)]
    bas = [(30.0, 0.001 + i * 0.0005) for i in range(8)]
    plan = _plan_avec_ventes(pres + bas)
    assert plan.sur_ventes == 1
    assert plan.result.ev_net == pytest.approx(14.0 * 0.98 * 0.95)


def test_des_ventes_lointaines_ne_font_pas_baisser_la_sortie():
    """Symetrique : des ventes bon marche a haut float ne font pas le prix
    d'une sortie qui tombe plus bas dans le palier."""
    hauts = [(10.0, 0.060 + i * 0.001) for i in range(8)]
    pres = [(25.0, 0.019 + i * 0.0004) for i in range(6)]
    plan = _plan_avec_ventes(hauts + pres)
    assert plan.sur_ventes == 0
    assert plan.result.ev_net == pytest.approx(20.0 * 0.98 * 0.95)


def test_trop_peu_de_ventes_ne_font_pas_le_prix():
    """Une mediane sur une poignee de ventes, c'est une vente isolee."""
    plan = _plan_avec_ventes([5.0, 5.0, 5.0])
    assert plan.sur_ventes == 0
    assert plan.result.ev_net == pytest.approx(20.0 * 0.98 * 0.95)



def test_un_plan_a_issue_rare_est_signale():
    """Une issue gagnante a 20 %, une perdante a 80 % : le payload le signale,
    et dit combien de contrats il faudrait pour que l'avantage se voie. C'est
    lui, pas le JavaScript, qui porte le seuil."""
    from tradeupfinder.ev import InputItem, Outcome, TradeUpResult
    from tradeupfinder.plan import Plan, plan_payload

    sortie = Skin(key="o", name="Sortie", collection_id="c",
                  rarity=Rarity.RESTRICTED, min_float=0.0, max_float=1.0)
    options = tuple(opt(1.0, 0.05) for _ in range(10))
    result = TradeUpResult(
        outcomes=(
            Outcome(skin=sortie, float_value=0.05, wear=Wear.FACTORY_NEW,
                    probability=0.2, net_value=60.0, priced=True),
            Outcome(skin=sortie, float_value=0.05, wear=Wear.MINIMAL_WEAR,
                    probability=0.8, net_value=1.0, priced=True),
        ),
        inputs=tuple(InputItem(o.skin, o.float_value, o.unit_cost) for o in options),
        cost=10.0, avg_input_float=0.05, avg_normalized=0.05, stattrak=False,
        unpriced_probability=0.0, cliff_distance=0.01,
    )
    from tradeupfinder.models import Collection

    plan = Plan(result=result, options=options, listings_examined=10,
                collection=Collection(id="c", name="C", skins=(SKIN, sortie)))
    d = plan_payload(plan, "USD")
    assert result.profit_probability == pytest.approx(0.2)
    assert d["low_win_chance"] is True
    assert d["repetitions"] > 10


def test_seules_les_sorties_probables_et_lentes_sont_signalees():
    """Une sortie qui se vend moins d'une fois par jour force une decote, mais
    seulement si on a des chances de la tirer -- et inconnu n'est pas lent."""
    from tradeupfinder.ev import InputItem, Outcome, TradeUpResult
    from tradeupfinder.models import Collection
    from tradeupfinder.plan import Plan

    def sortie(cle, nom):
        return Skin(key=cle, name=nom, collection_id="c", rarity=Rarity.RESTRICTED,
                    min_float=0.0, max_float=1.0)

    lente, rapide, rare, inconnue = (sortie("a", "Lente"), sortie("b", "Rapide"),
                                     sortie("c", "Rare"), sortie("d", "Inconnue"))
    issues = tuple(Outcome(skin=s, float_value=0.05, wear=Wear.FACTORY_NEW,
                           probability=p, net_value=5.0, priced=True)
                   for s, p in ((lente, 0.3), (rapide, 0.3), (rare, 0.05), (inconnue, 0.35)))
    options = tuple(opt(1.0, 0.05) for _ in range(10))
    result = TradeUpResult(
        outcomes=issues,
        inputs=tuple(InputItem(o.skin, o.float_value, o.unit_cost) for o in options),
        cost=10.0, avg_input_float=0.05, avg_normalized=0.05, stattrak=False,
        unpriced_probability=0.0, cliff_distance=0.01)
    plan = Plan(result=result, options=options, listings_examined=10,
                collection=Collection(id="c", name="C", skins=(SKIN,)),
                liquidity={"Lente (Factory New)": {"ventes_jour": 0},
                           "Rapide (Factory New)": {"ventes_jour": 6},
                           "Rare (Factory New)": {"ventes_jour": 0},
                           "Inconnue (Factory New)": None})
    assert plan.sorties_peu_liquides == [("Lente (Factory New)", 0)]


def _jours(prix):
    return [{"jour": "", "ventes": 4, "prix_moyen": p} for p in prix]


def test_la_hausse_compare_trois_jours_a_la_reference_en_medianes():
    from tradeupfinder.plan import hausse_recente

    # 3 jours recents a 1,3 (dont un aberrant), 4 jours tampon, reference a 1,0.
    jours = _jours([1.3, 9.0, 1.3] + [5.0] * 4 + [1.0] * 20 + [7.0])
    assert hausse_recente(jours) == pytest.approx(0.3)
    # Un jour aberrant ne fait pas une hausse : la mediane l'ignore.
    assert hausse_recente(_jours([9.0, 1.0, 1.0] + [1.0] * 20)) == pytest.approx(0.0)
    # Trop peu d'historique : on ne sait pas, on ne signale rien.
    assert hausse_recente(_jours([2.0] * 3 + [1.0] * 10)) is None


def test_les_ventes_sont_lues_sur_trente_jours_et_le_volume_sur_sept():
    from tradeupfinder.plan import CSFloatPricer

    class Source:
        demande = None

        def daily_sales(self, nom, jours=7):
            Source.demande = jours
            return [{"jour": "", "ventes": 10 if i < 7 else 0, "prix_moyen": 1.0}
                    for i in range(jours)]

        def sales_history(self, nom):
            return []

    stats = CSFloatPricer(source=Source(), safety_margin=0.0).sales_stats("X")
    assert Source.demande == 30
    assert stats["ventes_jour"] == 10
    assert stats["hausse"] == pytest.approx(0.0)


def test_seules_les_sorties_probables_en_hausse_sont_signalees():
    from tradeupfinder.ev import InputItem, Outcome, TradeUpResult
    from tradeupfinder.models import Collection
    from tradeupfinder.plan import Plan

    def sortie(cle, nom):
        return Skin(key=cle, name=nom, collection_id="c", rarity=Rarity.RESTRICTED,
                    min_float=0.0, max_float=1.0)

    s = [sortie(k, n) for k, n in (("a", "Gonflee"), ("b", "Stable"),
                                   ("c", "Rare"), ("d", "Neuve"))]
    issues = tuple(Outcome(skin=x, float_value=0.05, wear=Wear.FACTORY_NEW,
                           probability=p, net_value=5.0, priced=True)
                   for x, p in zip(s, (0.3, 0.3, 0.05, 0.35)))
    options = tuple(opt(1.0, 0.05) for _ in range(10))
    result = TradeUpResult(
        outcomes=issues,
        inputs=tuple(InputItem(o.skin, o.float_value, o.unit_cost) for o in options),
        cost=10.0, avg_input_float=0.05, avg_normalized=0.05, stattrak=False,
        unpriced_probability=0.0, cliff_distance=0.01)
    plan = Plan(result=result, options=options, listings_examined=10,
                collection=Collection(id="c", name="C", skins=(SKIN,)),
                liquidity={"Gonflee (Factory New)": {"ventes_jour": 5, "hausse": 0.3},
                           "Stable (Factory New)": {"ventes_jour": 5, "hausse": 0.1},
                           "Rare (Factory New)": {"ventes_jour": 5, "hausse": 0.9},
                           "Neuve (Factory New)": {"ventes_jour": 5, "hausse": None}})
    assert plan.sorties_en_hausse == [("Gonflee (Factory New)", 0.3)]


def test_les_reglages_d_ordre_csfloat_partagent_un_plafond_normalise():
    """Un plafond normalise commun garde la moyenne sous la limite du panier,
    quelle que soit l'entree recue : chaque skin a son float max, un seul prix
    vaut pour tous."""
    from dataclasses import replace
    from tradeupfinder.ev import InputItem, Outcome, TradeUpResult
    from tradeupfinder.models import Collection
    from tradeupfinder.plan import Plan

    sortie = Skin(key="o", name="Sortie", collection_id="c", rarity=Rarity.RESTRICTED,
                  min_float=0.0, max_float=1.0)
    options = tuple(opt(1.0, 0.05) for _ in range(10))
    result = TradeUpResult(
        outcomes=(Outcome(skin=sortie, float_value=0.05, wear=Wear.FACTORY_NEW,
                          probability=1.0, net_value=12.0, priced=True),),
        inputs=tuple(InputItem(o.skin, o.float_value, o.unit_cost) for o in options),
        cost=10.0, avg_input_float=0.05, avg_normalized=0.05, stattrak=False,
        unpriced_probability=0.0, cliff_distance=0.01)
    collection = Collection(id="c", name="C", skins=(SKIN, ETROIT, sortie))
    plan = Plan(result=result, options=options, listings_examined=10,
                collection=collection, rarity=Rarity.MIL_SPEC, float_budget=4.2)

    regles = plan.csfloat_order_rules()
    assert regles["normalized_cap"] == pytest.approx(0.42)
    # 12 de revente pour 10 entrees : 1,20 au point mort, 1,00 pour +20 %.
    assert regles["max_price"] == pytest.approx(1.00)
    assert regles["breakeven_price"] == pytest.approx(1.20)
    arme, etroit = regles["skins"]
    assert (arme["float_min"], arme["float_max"]) == (0.0, 0.42)
    assert arme["wears"] == ["Factory New", "Minimal Wear", "Field-Tested", "Well-Worn"]
    # Range 0,10-0,50 : 0,10 + 0,42 x 0,40 = 0,268, MW et FT seulement.
    assert (etroit["float_min"], etroit["float_max"]) == (0.10, 0.268)
    assert etroit["wears"] == ["Minimal Wear", "Field-Tested"]
    # Un melange : les entrees des deux collections ne pesent pas pareil.
    assert replace(plan, remplissage=collection).csfloat_order_rules() is None


def test_le_retrait_ne_frappe_que_ce_qui_sort():
    """Mise reinvestie : seuls les gains paient le retrait. Tout retirer : la
    mise aussi. L'argent Steam ne se retire pas du tout."""
    from dataclasses import replace
    from tradeupfinder.ev import InputItem, Outcome, TradeUpResult
    from tradeupfinder.plan import Plan

    sortie = Skin(key="o", name="Sortie", collection_id="c", rarity=Rarity.RESTRICTED,
                  min_float=0.0, max_float=1.0)
    options = tuple(opt(1.0, 0.05) for _ in range(10))

    def plan(net):
        result = TradeUpResult(
            outcomes=(Outcome(skin=sortie, float_value=0.05, wear=Wear.FACTORY_NEW,
                              probability=1.0, net_value=net, priced=True),),
            inputs=tuple(InputItem(o.skin, o.float_value, o.unit_cost) for o in options),
            cost=10.0, avg_input_float=0.05, avg_normalized=0.05, stattrak=False,
            unpriced_probability=0.0, cliff_distance=0.01)
        return Plan(result=result, options=options, listings_examined=10,
                    collection=None)

    reinvesti, tout = plan(12.0).withdrawable(0.025)
    assert reinvesti == pytest.approx(2.0 * 0.975)
    assert tout == pytest.approx(12.0 * 0.975 - 10.0)
    # Une perte ne se retire pas : elle reste entiere, sans "frais negatifs".
    assert plan(9.0).withdrawable(0.025)[0] == pytest.approx(-1.0)
    assert replace(plan(12.0), sell_market="Steam").withdrawable() is None
