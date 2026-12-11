"""Tests de l'application web locale.

Deux points sensibles, testes ici :
  - la cle API ne doit JAMAIS sortir du serveur ;
  - une tache qui echoue (quota, bug) doit produire un etat lisible, pas une
    page figee : l'interface interroge l'avancement et doit toujours obtenir
    une reponse exploitable.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from tradeupfinder.db import SkinDatabase
from tradeupfinder.pricing.http import RateLimited
from tradeupfinder.web import App

RAW_DB = {
    "version": "test",
    "collections": [
        {
            "id": "col_a",
            "name": "Collection A",
            "skins": [
                {"key": "a_in", "name": "Arme A", "rarity": "Mil-Spec Grade",
                 "min_float": 0.0, "max_float": 1.0},
                {"key": "a_out", "name": "Sortie A", "rarity": "Restricted",
                 "min_float": 0.0, "max_float": 1.0},
            ],
        },
        {
            "id": "col_b",
            "name": "Collection B",
            "skins": [
                # max_float 0.40 : Battle-Scarred (0.45+) devient inatteignable,
                # donc 4 usures a coter au lieu de 5.
                {"key": "b_in", "name": "Arme B", "rarity": "Mil-Spec Grade",
                 "min_float": 0.0, "max_float": 0.40},
                {"key": "b_o1", "name": "Sortie B1", "rarity": "Restricted",
                 "min_float": 0.0, "max_float": 1.0},
                {"key": "b_o2", "name": "Sortie B2", "rarity": "Restricted",
                 "min_float": 0.0, "max_float": 1.0},
            ],
        },
    ],
}


@pytest.fixture
def app() -> App:
    return App(SkinDatabase.from_dict(RAW_DB), "cle-secrete-a-ne-pas-fuiter")


# --- Liste des collections ---------------------------------------------------


def test_collections_triees_par_variance(app):
    rows = app.collections("mil-spec")
    assert [r["name"] for r in rows] == ["Collection A", "Collection B"]
    assert rows[0]["outcomes"] == 1  # le resultat certain d'abord
    assert rows[1]["outcomes"] == 2


def test_le_cout_en_requetes_est_annonce(app):
    """L'interface doit pouvoir prevenir AVANT de bruler le quota."""
    rows = {r["id"]: r for r in app.collections("mil-spec")}
    # Arme A couvre les 5 usures, Arme B plafonne a 0.40 donc 4.
    assert rows["col_a"]["requests"] == 5
    assert rows["col_b"]["requests"] == 4


def test_rarete_sans_collection_exploitable(app):
    assert app.collections("classified") == []


# --- Balayages : un echec doit donner un etat lisible -------------------------
# La page interroge l'avancement toutes les 5 s. Quoi qu'il arrive a une
# collection, elle doit obtenir une reponse exploitable, jamais un balayage
# fige ni une collection perdue en silence.


def _balayer(app, monkeypatch, build_plan):
    monkeypatch.setattr("tradeupfinder.web.build_plan", build_plan)
    monkeypatch.setattr(app, "load_currency", lambda: None)
    monkeypatch.setattr("tradeupfinder.web.CSFloat", lambda *a, **k: None)
    return app.start_batch("mil-spec")


def _attendre(batch, *etats: str, timeout: float = 5.0) -> None:
    debut = time.time()
    while batch.state not in etats and time.time() - debut < timeout:
        time.sleep(0.01)
    assert batch.state in etats, f"balayage bloque en {batch.state}"


def test_le_quota_epuise_met_le_balayage_en_pause(app, monkeypatch):
    def boom(*a, **kw):
        raise RateLimited("429")

    batch = _balayer(app, monkeypatch, boom)
    _attendre(batch, "paused")
    try:
        # La collection reste dans la file : le quota reviendra, et la perdre
        # serait un trou silencieux dans le balayage.
        assert batch.pending[0] == "col_a" and not batch.failed
        payload = app.batch_payload(batch)
        assert payload["state"] == "paused" and payload["resume_in"] > 0
        assert "quota" in payload["message"].lower()
    finally:
        batch.state = "stopped"  # libere le thread, qui attendrait 10 min


def test_une_erreur_inattendue_ne_bloque_pas_le_balayage(app, monkeypatch):
    def casse(*a, **kw):
        raise ValueError("casse")

    batch = _balayer(app, monkeypatch, casse)
    _attendre(batch, "finished")

    # Chaque collection est signalee, et la seconde a quand meme ete tentee.
    assert [f["error"] for f in batch.failed] == ["casse", "casse"]
    assert app.batch_payload(batch)["state"] == "finished"


def test_absence_d_annonces_est_distinguee_d_une_erreur(app, monkeypatch):
    batch = _balayer(app, monkeypatch, lambda *a, **kw: None)
    _attendre(batch, "finished")

    assert batch.failed and all("annonces" in f["error"] for f in batch.failed)


# --- Un seul balayage a la fois ----------------------------------------------
# Une page rechargee ne voyait plus le balayage en cours et laissait en lancer
# un second : deux instances CSFloat, le double du debit, le quota epuise pour
# une heure.


def test_un_second_lancement_rend_le_balayage_en_cours(app, monkeypatch):
    libere = threading.Event()
    # Bloque le calcul, donc garde le balayage en cours ; None ensuite, comme
    # une collection sans annonce.
    batch = _balayer(app, monkeypatch, lambda *a, **kw: libere.wait(5) and None)
    try:
        assert app.running_batch() is batch
        # Meme une autre rarete : c'est le quota qui est partage, pas la rarete.
        assert app.start_batch("restricted") is batch
        assert len(app.batches) == 1
    finally:
        batch.state = "stopped"
        libere.set()


def test_un_balayage_fini_laisse_lancer_le_suivant(app, monkeypatch):
    premier = _balayer(app, monkeypatch, lambda *a, **kw: None)
    _attendre(premier, "finished")

    assert app.running_batch() is None
    second = app.start_batch("mil-spec")
    assert second is not premier
    # Laisser son thread finir avant que monkeypatch ne restaure les vrais
    # appels reseau sous ses pieds.
    _attendre(second, "finished")


# --- Reprise d'un balayage --------------------------------------------------
# Un balayage lance depuis la page repartait de la premiere collection apres un
# redemarrage du serveur, et refaisait ce qui venait d'etre calcule.


def _plan_journal(collection, sell_market="CSFloat"):
    return {"collection": collection, "cost": 1.0, "net": 1.5, "profit": 0.5,
            "roi": 0.5, "profitability": 1.5, "avg_float": 0.1, "outcomes": [{}],
            "sell_market": sell_market}


def _app_journal(tmp_path, monkeypatch, appels):
    from tradeupfinder.journal import Journal

    j = Journal(tmp_path / "j.db")
    app = App(SkinDatabase.from_dict(RAW_DB), "cle", journal=j)

    def build_plan(db, col, *a, **kw):
        appels.append(col.id)
        return None

    monkeypatch.setattr("tradeupfinder.web.build_plan", build_plan)
    monkeypatch.setattr(app, "load_currency", lambda: None)
    monkeypatch.setattr("tradeupfinder.web.CSFloat", lambda *a, **k: None)
    return app, j


def test_une_collection_recente_est_reprise_sans_recalcul(tmp_path, monkeypatch):
    appels: list[str] = []
    app, j = _app_journal(tmp_path, monkeypatch, appels)
    pid = j.save_plan(_plan_journal("Collection A"), collection_id="col_a",
                      rarity="mil-spec")

    batch = app.start_batch("mil-spec")
    _attendre(batch, "finished")

    assert appels == ["col_b"]  # col_a n'est pas recotee
    assert batch.reused == 1 and batch.total == 2
    # ... mais son plan reste dans les resultats, comme s'il venait d'etre fait.
    assert [d["plan_id"] for d in app.batch_payload(batch)["results"]] == [pid]
    j.close()


def test_un_plan_estime_sur_steam_n_est_pas_repris(tmp_path, monkeypatch):
    """La revente s'estime sur CSFloat : un plan revendu sur Steam compte en
    monnaie Steam, il n'est ni repris ni pris pour deja calcule."""
    appels: list[str] = []
    app, j = _app_journal(tmp_path, monkeypatch, appels)
    j.save_plan(_plan_journal("Collection A", sell_market="Steam"),
                collection_id="col_a", rarity="mil-spec")

    batch = app.start_batch("mil-spec")
    _attendre(batch, "finished")

    assert sorted(appels) == ["col_a", "col_b"]
    assert batch.reused == 0
    assert app.journal.latest_profitable("mil-spec", sell_market="CSFloat") == []
    j.close()


def test_l_application_ne_lance_rien_pendant_un_sweep(tmp_path, monkeypatch,
                                                    verrou_isole):
    """`sweep` est un autre processus : seul le verrou le rend visible."""
    import json as _json
    import os as _os

    from tradeupfinder.web import BalayageExterne

    appels: list[str] = []
    app, j = _app_journal(tmp_path, monkeypatch, appels)
    verrou_isole.write_text(_json.dumps(
        {"pid": _os.getppid(), "qui": "sweep", "depuis": time.time()}))
    with pytest.raises(BalayageExterne):
        app.start_batch("mil-spec")
    assert app.running_batch() is None and appels == []
    j.close()


def test_l_application_rend_le_verrou_en_finissant(tmp_path, monkeypatch,
                                                   verrou_isole):
    appels: list[str] = []
    app, j = _app_journal(tmp_path, monkeypatch, appels)
    batch = app.start_batch("mil-spec")
    _attendre(batch, "finished")
    debut = time.time()
    while verrou_isole.exists() and time.time() - debut < 2:
        time.sleep(0.01)
    assert not verrou_isole.exists()
    j.close()


def test_le_balayage_commence_par_le_jamais_calcule_puis_le_plus_ancien(
        tmp_path, monkeypatch):
    appels: list[str] = []
    app, j = _app_journal(tmp_path, monkeypatch, appels)
    # col_a calculee il y a deux jours : perimee, donc recalculee -- mais
    # APRES col_b, jamais calculee.
    j.save_plan(_plan_journal("Collection A"), collection_id="col_a",
                rarity="mil-spec")
    j._conn.execute("UPDATE plans SET created_at = ?", (time.time() - 2 * 86400,))
    j._conn.commit()

    batch = app.start_batch("mil-spec")
    _attendre(batch, "finished")

    assert appels == ["col_b", "col_a"]
    assert batch.reused == 0
    j.close()


def test_le_balayage_pire_cas_commence_par_les_collections_prometteuses(
        tmp_path, monkeypatch):
    """Jamais calculees toutes deux sous "pire_cas", col_b passe en tete :
    son plan "ev" etait au-dessus du point mort, celui de col_a en dessous."""
    appels: list[str] = []
    app, j = _app_journal(tmp_path, monkeypatch, appels)
    app.objectif = "pire_cas"
    j.save_plan({**_plan_journal("Collection A"), "profitability": 0.7},
                collection_id="col_a", rarity="mil-spec")
    j.save_plan({**_plan_journal("Collection B"), "profitability": 1.1},
                collection_id="col_b", rarity="mil-spec")

    batch = app.start_batch("mil-spec")
    _attendre(batch, "finished")

    assert appels == ["col_b", "col_a"]
    assert batch.reused == 0
    j.close()


# --- Fuite de secret ---------------------------------------------------------


def test_la_cle_api_ne_sort_jamais(app, monkeypatch):
    batch = _balayer(app, monkeypatch, lambda *a, **kw: None)
    _attendre(batch, "finished")

    tout = (json.dumps(app.batch_payload(batch))
            + json.dumps(app.collections("mil-spec")))
    assert "cle-secrete" not in tout
    # Meme partiellement : pas de fragment exploitable.
    assert "secrete" not in tout


def test_la_page_ne_contient_aucun_secret():
    from tradeupfinder.web import PAGE

    assert "CSFLOAT_API_KEY" not in PAGE
    assert "Authorization" not in PAGE


# --- Contrats exposes par l'API ----------------------------------------------


def test_le_contrat_expose_le_reel_et_le_prevu(tmp_path):
    """L'interface doit pouvoir montrer l'ecart, pas seulement le plan."""
    from tradeupfinder.journal import Journal

    j = Journal(tmp_path / "j.db")
    app = App(SkinDatabase.from_dict(RAW_DB), "cle", journal=j)
    plan = {
        "collection": "Collection A", "cost": 10.0, "net": 15.0, "profit": 5.0,
        "roi": 0.5, "avg_float": 0.05,
        "inputs": [{"name": "Arme A (Factory New)", "float": 0.05, "price": 1.0,
                    "url": f"https://csfloat.com/item/z{i}"} for i in range(10)],
        "outcomes": [{"name": "Sortie A (Factory New)", "probability": 1.0,
                      "net": 15.0}],
    }
    cid = j.follow(j.save_plan(plan, collection_id="col_a", rarity="mil-spec"))
    j.mark_purchased(j.contract(cid).items[0].id, price=2.5, float_value=0.30)

    p = app.contract_payload(j.contract(cid))
    assert p["planned_cost"] == 10.0
    assert p["spent"] == 2.5 and p["purchased"] == 1
    # Les DIX entrees, en normalise : 0,30 paye et neuf a 0,05 prevus. La
    # moyenne 0,075 fait passer la sortie de Factory New a Minimal Wear.
    etat = p["float_state"]
    assert etat["avg_normalized"] == pytest.approx(0.075)
    assert etat["drift"] == pytest.approx(0.025)
    assert [o["now"] for o in etat["changed_outcomes"]] == ["Minimal Wear"]
    assert not p["complete"] and p["craftable_at"] is None
    assert p["items"][0]["locked"] is True
    assert p["items"][0]["url"] == "https://csfloat.com/item/z0"
    j.close()


def test_le_payload_de_contrat_ne_fuit_pas_la_cle(tmp_path):
    from tradeupfinder.journal import Journal

    j = Journal(tmp_path / "j.db")
    app = App(SkinDatabase.from_dict(RAW_DB), "cle-ultra-secrete", journal=j)
    plan = {"collection": "A", "cost": 1.0, "net": 2.0, "profit": 1.0, "roi": 1.0,
            "avg_float": 0.05, "inputs": [], "outcomes": []}
    cid = j.follow(j.save_plan(plan, collection_id="col_a", rarity="mil-spec"))
    assert "secrete" not in json.dumps(app.contract_payload(j.contract(cid)))
    j.close()


# --- Rarete affichee ---------------------------------------------------------


def test_le_libelle_de_rarete_est_uniforme():
    """Le journal stocke "mil-spec", un plan frais expose "Mil-Spec Grade".

    Sans conversion, l'historique et les resultats du jour afficheraient deux
    ecritures de la meme chose.
    """
    from tradeupfinder.web import libelle_rarete

    assert libelle_rarete("mil-spec") == "Mil-Spec Grade"
    assert libelle_rarete("industrial") == "Industrial Grade"
    # Une valeur inconnue reste lisible plutot que d'etre masquee : une vieille
    # ligne d'historique doit rester identifiable.
    assert libelle_rarete("rarete-disparue") == "rarete-disparue"
    assert libelle_rarete(None) == ""


# --- Onglet inventaire -------------------------------------------------------


def inventaire_de_test(n=10, nom="Arme A (Factory New)"):
    from tradeupfinder.inventory import OwnedItem

    return [
        OwnedItem(market_hash_name=nom, float_value=0.01 + i * 0.001,
                  asset_id=f"a{i}", tradable=True)
        for i in range(n)
    ]


def test_lapercu_annonce_le_cout_avant_de_lancer(app, monkeypatch):
    """Regle de l'application : le quota se voit AVANT d'etre depense."""
    monkeypatch.setattr(app, "inventaire", lambda **k: inventaire_de_test())
    monkeypatch.setattr(app, "load_currency", lambda: None)

    d = app.inventory_overview("mil-spec")
    assert d["summary"]["objets"] == 10
    assert d["buildable"] and d["buildable"][0]["owned"] == 10
    # 1 nom d'entree distinct + 1 sortie x 5 usures.
    assert d["requests"] == 6


def test_lapercu_chiffre_lecart_quand_il_manque_des_objets(app, monkeypatch):
    """Sans ca, "aucun contrat" est indiscernable d'une panne."""
    monkeypatch.setattr(app, "inventaire", lambda **k: inventaire_de_test(n=4))
    monkeypatch.setattr(app, "load_currency", lambda: None)

    d = app.inventory_overview("mil-spec")
    assert d["buildable"] == []
    assert d["requests"] == 0
    assert d["gaps"][0] == {"collection": "Collection A", "owned": 4}


def test_le_calcul_dinventaire_produit_un_resultat_exploitable(app, monkeypatch):
    from tradeupfinder.pricing.repository import StaticPricer

    prix = {}
    for nom in ("Arme A", "Sortie A"):
        for usure in ("Factory New", "Minimal Wear", "Field-Tested",
                      "Well-Worn", "Battle-Scarred"):
            prix[f"{nom} ({usure})"] = 1.0 if nom == "Arme A" else 40.0

    monkeypatch.setattr(app, "inventaire", lambda **k: inventaire_de_test())
    monkeypatch.setattr(app, "load_currency", lambda: None)
    monkeypatch.setattr("tradeupfinder.web.CSFloat", lambda *a, **k: None)
    monkeypatch.setattr("tradeupfinder.web.CSFloatPricer",
                        lambda *a, **k: StaticPricer(prix))

    job = app.start_inventory("mil-spec")
    for _ in range(100):
        if job.state != "running":
            break
        time.sleep(0.05)

    assert job.state == "done"
    payload = app.inventory_job_payload(job)
    ligne = payload["results"][0]
    assert ligne["collection"] == "Collection A"
    assert ligne["rarity"] == "Mil-Spec Grade"
    assert len(ligne["inputs"]) == 10
    assert ligne["outcomes"]
    # Les entrees sont valorisees a leur prix de REVENTE, jamais a zero.
    assert ligne["opportunity_cost"] > 0
    assert ligne["gain"] == pytest.approx(ligne["net"] - ligne["opportunity_cost"],
                                          abs=0.02)


def test_un_quota_epuise_donne_un_etat_lisible(app, monkeypatch):
    def boum(*a, **k):
        raise RateLimited("429")

    monkeypatch.setattr(app, "inventaire", boum)
    job = app.start_inventory("mil-spec")
    for _ in range(100):
        if job.state != "running":
            break
        time.sleep(0.05)
    assert job.state == "quota"
    assert "quota" in app.inventory_job_payload(job)["message"].lower()


def test_linventaire_nest_pas_relu_a_chaque_clic(app, monkeypatch):
    """Une lecture coute une requete et l'inventaire ne bouge pas entre deux clics."""
    appels = []

    class FakeSource:
        def inventory(self):
            appels.append(1)
            return []

    monkeypatch.setattr("tradeupfinder.web.CSFloat", lambda *a, **k: FakeSource())
    app.inventaire()
    app.inventaire()
    assert len(appels) == 1
    app.inventaire(force=True)  # le bouton "Relire" doit, lui, retaper l'API
    assert len(appels) == 2


def test_le_payload_dinventaire_porte_de_quoi_classer(app, monkeypatch):
    """L'interface reclasse cote client : elle a besoin des grandeurs, pas
    seulement du gain."""
    from tradeupfinder.pricing.repository import StaticPricer

    prix = {}
    for nom in ("Arme A", "Sortie A"):
        for usure in ("Factory New", "Minimal Wear", "Field-Tested",
                      "Well-Worn", "Battle-Scarred"):
            prix[f"{nom} ({usure})"] = 1.0 if nom == "Arme A" else 40.0

    monkeypatch.setattr(app, "inventaire", lambda **k: inventaire_de_test())
    monkeypatch.setattr(app, "load_currency", lambda: None)
    monkeypatch.setattr("tradeupfinder.web.CSFloat", lambda *a, **k: None)
    monkeypatch.setattr("tradeupfinder.web.CSFloatPricer",
                        lambda *a, **k: StaticPricer(prix))

    job = app.start_inventory("mil-spec")
    for _ in range(100):
        if job.state != "running":
            break
        time.sleep(0.05)

    ligne = app.inventory_job_payload(job)["results"][0]
    for champ in ("gain", "roi", "win_probability", "stdev",
                  "outcomes_count", "always_profitable"):
        assert champ in ligne, champ
    assert 0.0 <= ligne["win_probability"] <= 1.0


# --- Ce que le balayage renvoie a la page ------------------------------------


def test_le_balayage_ne_renvoie_que_les_contrats_rentables(app):
    """Regle d'affichage : sous le point mort, ce n'est pas un candidat.

    Le tri se fait cote serveur pour qu'aucune page ne puisse le desactiver.
    Un contrat a 99 % est ecarte comme un contrat a 40 % : il perd de
    l'argent, l'ecart n'est que de degre.
    """
    from tradeupfinder.web import Batch

    b = Batch(id="x", rarity="mil-spec", pending=[], total=4)
    b.done = [
        {"plan_id": "p1", "profitability": 0.40, "profit": -3.0},
        {"plan_id": "p2", "profitability": 1.20, "profit": 2.0},
        {"plan_id": "p3", "profitability": 0.99, "profit": -0.1},
        {"plan_id": "p4", "profitability": 1.05, "profit": 0.5},
    ]
    d = app.batch_payload(b)

    assert [r["plan_id"] for r in d["results"]] == ["p2", "p4"]
    assert d["computed"] == 4 and d["rejected"] == 2


def test_le_balayage_dit_qu_il_a_travaille_meme_sans_resultat(app):
    """Sinon "aucun resultat" est indiscernable d'une panne."""
    from tradeupfinder.web import Batch

    b = Batch(id="y", rarity="mil-spec", pending=[], total=2)
    b.done = [{"plan_id": "p1", "profitability": 0.80, "profit": -1.0}]
    d = app.batch_payload(b)

    assert d["results"] == []
    assert d["computed"] == 1 and d["rejected"] == 1


# --- Devise affichee ---------------------------------------------------------


def test_la_devise_par_defaut_ne_se_fait_pas_passer_pour_celle_du_compte(app):
    """USD est a la fois une reponse possible et la valeur par defaut.

    Tant que le compte n'a pas repondu, la page ne doit pas presenter USD
    comme "la devise de votre compte" : un utilisateur en euros lirait tous
    les montants a cote.
    """
    assert app.currency == "USD"
    assert app.currency_known is False


def test_la_devise_du_compte_est_lue_et_convertit_les_montants(app, monkeypatch):
    class FauxCSFloat:
        def __init__(self, *a, **k):
            pass

        def account_currency(self):
            return "EUR"

        def usd_rate(self, devise):
            assert devise == "EUR"
            return 0.92

    monkeypatch.setattr("tradeupfinder.web.CSFloat", FauxCSFloat)
    app.load_currency()

    assert app.currency == "EUR" and app.currency_known is True
    assert app.conv(10.0) == 9.20


def test_une_devise_illisible_reste_signalee_comme_inconnue(app, monkeypatch):
    """Le confort qu'est la conversion ne doit pas se muer en affirmation."""
    class CSFloatMuet:
        def __init__(self, *a, **k):
            pass

        def account_currency(self):
            raise RuntimeError("API muette")

    monkeypatch.setattr("tradeupfinder.web.CSFloat", CSFloatMuet)
    app.load_currency()

    assert app.currency == "USD" and app.currency_known is False
    assert app.conv(10.0) == 10.0


def test_un_compte_en_dollars_est_une_reponse_pas_un_defaut(app, monkeypatch):
    class CSFloatUSD:
        def __init__(self, *a, **k):
            pass

        def account_currency(self):
            return "USD"

    monkeypatch.setattr("tradeupfinder.web.CSFloat", CSFloatUSD)
    app.load_currency()

    assert app.currency == "USD" and app.currency_known is True


def test_la_base_de_prix_ventes_change_le_verdict(app):
    """La methode des guides appliquee de bout en bout.

    Mesure sur le contrat Bank : achete a la plus basse annonce il ressort a
    81,5 % ; achete au prix reellement negocie, a 100 %. Tout l'ecart vient
    d'une seule entree, vendue 0,09 quand elle etait affichee 0,11.
    """
    from tradeupfinder.fees import steam_net_proceeds
    from tradeupfinder.pricing.base import Quote

    q = Quote(market_hash_name="X", source="steam", lowest_price=0.11,
              median_price=0.09, volume=83, currency="EUR")
    assert q.buy_reference() == 0.11
    assert q.realised_reference() == 0.09

    sorties = [(1.87, 1.88), (0.93, 0.93), (0.28, 0.28)]
    ev = sum(steam_net_proceeds(m) for _, m in sorties) / 3
    assert ev / (0.11 * 10) == pytest.approx(0.815, abs=0.01)
    assert ev / (0.09 * 10) == pytest.approx(1.00, abs=0.01)


def test_un_plan_aux_sorties_non_cotees_nest_pas_enregistre(app, monkeypatch):
    """Une sortie sans prix vaut ZERO dans l'EV, pas "inconnu".

    Mesure du 21 septembre : un balayage lance pendant un refus de Steam a
    enregistre The Bank Collection avec ses trois sorties a 0.00, cout 0.64,
    profit -0.64. Le plan n'etait pas perdant, il n'etait pas CALCULE -- et
    rien dans son apparence ne le disait.
    """
    class FauxResultat:
        unpriced_probability = 1.0
        cost = 0.64
        ev_net = 0.0

    class FauxPlan:
        result = FauxResultat()

    monkeypatch.setattr("tradeupfinder.web.build_plan", lambda *a, **k: FauxPlan())
    monkeypatch.setattr(app, "load_currency", lambda: None)
    monkeypatch.setattr("tradeupfinder.web.CSFloat", lambda *a, **k: None)

    batch = app.start_batch("mil-spec")
    for _ in range(200):
        if batch.state in ("finished", "stopped"):
            break
        time.sleep(0.05)

    assert batch.done == [], "un plan non cote ne doit pas etre retenu"
    assert batch.failed, "il doit etre signale comme echec"
    assert any("non cotee" in f["error"] for f in batch.failed)


def test_un_plan_non_cote_ne_fait_pas_sauter_la_collection_suivante(app, monkeypatch):
    """La file ne doit etre depilee qu'une fois.

    Un `pop` en trop ferait disparaitre la collection SUIVANTE du balayage,
    sans erreur ni trace.
    """
    class FauxResultat:
        unpriced_probability = 1.0
        cost = ev_net = 0.0

    class FauxPlan:
        result = FauxResultat()

    monkeypatch.setattr("tradeupfinder.web.build_plan", lambda *a, **k: FauxPlan())
    monkeypatch.setattr(app, "load_currency", lambda: None)
    monkeypatch.setattr("tradeupfinder.web.CSFloat", lambda *a, **k: None)

    batch = app.start_batch("mil-spec")
    for _ in range(200):
        if batch.state in ("finished", "stopped"):
            break
        time.sleep(0.05)

    # Les DEUX collections doivent avoir ete tentees, pas une seule.
    assert len(batch.failed) == 2, f"file mal depilee : {batch.failed}"


# --- Structure de la page ------------------------------------------------------
# Un onglet dont le panneau manque n'est pas une erreur JavaScript : le clic
# fonctionne, tous les panneaux se ferment, et l'ecran reste vide. Rien ne le
# signale. L'inverse -- un panneau sans onglet -- est du code mort inatteignable.


def test_chaque_onglet_a_son_panneau_et_reciproquement():
    import re

    from tradeupfinder.web import PAGE

    onglets = set(re.findall(r'data-pane="(\w+)"', PAGE))
    panneaux = set(re.findall(r'id="pane-(\w+)"', PAGE))
    assert onglets == panneaux, (
        f"onglets sans panneau : {sorted(onglets - panneaux)} ; "
        f"panneaux sans onglet : {sorted(panneaux - onglets)}"
    )


def test_les_ordres_dachat_vivent_dans_la_carte_pas_dans_un_onglet():
    """Un panier d'annonces ne se repete pas, un ordre d'achat si : les deux
    voies doivent donc se lire au meme endroit, sur le contrat. L'onglet separe
    refaisait tout le calcul et obligeait a comparer de tete."""
    from tradeupfinder.web import PAGE

    assert "pane-ordres" not in PAGE
    assert "/api/orders" not in PAGE
    # Le rendu des ordres est bien dans la carte.
    assert "function detailOrdres(" in PAGE
    # Et il n'y a plus qu'UN tableau de prix, non deux qui se recouvrent.
    assert "function voies(" in PAGE
    assert "function comparatif(" not in PAGE and "function deuxVoies(" not in PAGE


def test_une_grille_suivie_de_contenu_garde_un_espace_en_dessous():
    """Les cartes d'une grille perdent leur marge -- c'est la gouttiere qui les
    espace. Mais la gouttiere n'espace pas la grille de ce qui la SUIT : sans
    marge propre, le dernier contrat suivi colle au bloc d'historique. Rien
    d'autre ne detecte ce genre de defaut, il ne se voit qu'a l'ecran.
    """
    import re

    from tradeupfinder.web import PAGE

    css = re.search(r"<style>(.*?)</style>", PAGE, re.S).group(1)
    assert re.search(r"\.grille>\.card\{[^}]*margin-bottom:0", css), \
        "les cartes d'une grille devraient perdre leur marge"
    assert re.search(r"\.grille[^{]*\{[^}]*margin-bottom:\s*(?!0)", css), \
        "la grille elle-meme doit garder un espace sous elle"


# --- Remplacant d'une entree perdue ------------------------------------------


def _contrat_suivi(tmp_path, devise="EUR"):
    from tradeupfinder.journal import Journal

    journal = Journal(tmp_path / "j.db")
    payload = {
        "collection": "Collection A", "currency": devise,
        "cost": 10.0, "net": 15.0, "profit": 5.0, "roi": 0.5, "avg_float": 0.36,
        "inputs": [{"name": "Arme A (Field-Tested)", "float": 0.36, "price": 1.0,
                    "url": f"https://csfloat.com/item/l{k}"} for k in range(10)],
        "outcomes": [{"name": "Sortie A (Field-Tested)", "probability": 1.0,
                      "net": 15.0}],
    }
    pid = journal.save_plan(payload, collection_id="col_a", rarity="mil-spec")
    cid = journal.follow(pid)
    return journal, journal.contract(cid)


def test_le_remplacant_se_cherche_depuis_le_contrat_suivi(tmp_path, monkeypatch):
    """Les neuf autres entrees du contrat fixent la plage de float ; les prix
    CSFloat sont convertis dans la devise du plan avant d'etre additionnes."""
    from types import SimpleNamespace

    journal, contrat = _contrat_suivi(tmp_path)
    app = App(SkinDatabase.from_dict(RAW_DB), "cle", journal=journal)
    monkeypatch.setattr(app, "load_currency", lambda: None)
    app.currency, app.rate_usd = "EUR", 0.5

    class Faux:
        def __init__(self, *a, **k):
            pass

        def listings(self, name, limit=30):
            if name == "Arme A (Field-Tested)":
                return [SimpleNamespace(price=2.0, float_value=0.30,
                                        listing_id="neuve"),
                        SimpleNamespace(price=0.1, float_value=0.30,
                                        listing_id="l3")]   # deja au contrat
            return []

    monkeypatch.setattr("tradeupfinder.web.CSFloat", Faux)
    perdu = contrat.items[0].id
    r = app.remplacant(perdu)

    (p,) = r["proposals"]
    assert p["listing_id"] == "neuve"
    assert p["price"] == pytest.approx(1.0)          # 2 USD a 0,5
    assert p["cost"] == pytest.approx(10.0)
    assert p["worst_profit"] == pytest.approx(5.0)
    assert journal.contract_of_item(perdu).id == contrat.id


def test_le_remplacant_refuse_deux_devises(tmp_path, monkeypatch):
    journal, contrat = _contrat_suivi(tmp_path, devise="USD")
    app = App(SkinDatabase.from_dict(RAW_DB), "cle", journal=journal)
    monkeypatch.setattr(app, "load_currency", lambda: None)
    app.currency = "EUR"
    monkeypatch.setattr("tradeupfinder.web.CSFloat", lambda *a, **k: None)
    with pytest.raises(ValueError, match="USD"):
        app.remplacant(contrat.items[0].id)
    with pytest.raises(KeyError):
        app.remplacant("inconnu")
