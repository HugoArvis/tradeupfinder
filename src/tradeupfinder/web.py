"""Application web locale : choisir une collection et lancer un plan sans commande.

    python -m tradeupfinder.web

Trois contraintes ont dicte la conception :

1. Un plan prend des MINUTES (30 requetes CSFloat a 10/min). Une requete HTTP
   bloquante donnerait une page figee puis un timeout. Les plans tournent donc
   en taches de fond, l'interface interroge leur avancement.

2. Le quota CSFloat est vite epuise -- c'est arrive plusieurs fois pendant le
   developpement. L'interface rend le cout de chaque plan visible AVANT de le
   lancer, et affiche les 429 comme une attente a respecter, pas une panne.

3. Le serveur detient la cle API. Il n'ecoute donc que sur 127.0.0.1 et ne
   renvoie jamais la cle, meme masquee.

Bibliotheque standard uniquement, comme le reste du projet.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .config import csfloat_api_key
from .db import SkinDatabase
from .inventory import (
    best_tradeups as best_inventory_tradeups,
    buildable_collections,
    closest_gaps as inventory_gaps,
    from_csfloat_rows,
    summary as inventory_summary,
)
from . import verrou
from .journal import Journal, cle_de_reprise
from .models import Rarity
from .plan import CSFloatPricer, Plan, build_plan, plan_payload
from .pricing.csfloat import CSFloat
from .pricing.http import RateLimited
from .remplacement import chercher_remplacant, etat_du_float

log = logging.getLogger(__name__)

RARITES = {
    "consumer": Rarity.CONSUMER,
    "industrial": Rarity.INDUSTRIAL,
    "mil-spec": Rarity.MIL_SPEC,
    "restricted": Rarity.RESTRICTED,
    "classified": Rarity.CLASSIFIED,
}


def libelle_rarete(nom: str | None) -> str:
    """Libelle lisible d'une rarete stockee sous sa forme courte.

    Le journal enregistre "mil-spec", les plans fraichement calcules exposent
    "Mil-Spec Grade" : sans cette conversion, l'historique et les resultats du
    jour afficheraient deux ecritures differentes de la meme chose. Une valeur
    inconnue est rendue telle quelle plutot que masquee -- une vieille ligne
    reste ainsi identifiable.
    """
    rarete = RARITES.get(str(nom or ""))
    return rarete.label if rarete else str(nom or "")


@dataclass
class Batch:
    """Balayage de toutes les collections d'une rarete, une par une.

    Pourquoi une file plutot qu'un gros calcul : couvrir les 88 collections
    Mil-Spec represente plusieurs milliers de requetes CSFloat, soit des heures
    a 10/min -- et le quota tombera bien avant la fin. Une file traite les
    collections dans l'ordre, enregistre chaque plan au journal au fil de l'eau,
    et sait s'interrompre puis reprendre quand le quota revient.

    Consequence : un balayage n'est pas une operation qu'on lance et qu'on
    attend, c'est un travail de fond qui progresse sur des heures.
    """

    id: str
    rarity: str
    pending: list[str]
    done: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    total: int = 0
    state: str = "running"  # running | paused | finished | stopped
    message: str = ""
    started: float = field(default_factory=time.time)
    resume_at: float = 0.0
    #: Collections reprises du journal au lieu d'etre recalculees.
    reused: int = 0

    @property
    def progress(self) -> float:
        traites = len(self.done) + len(self.failed)
        return traites / self.total if self.total else 0.0


@dataclass
class InventoryJob:
    """Calcul des contrats realisables avec l'inventaire, en tache de fond.

    Meme raison qu'un balayage : valoriser les objets possedes demande une requete
    CSFloat par nom de marche, donc des minutes. Une requete HTTP bloquante
    donnerait une page figee.
    """

    id: str
    rarity: str
    state: str = "running"  # running | done | empty | error | quota
    message: str = ""
    results: list[dict] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    started: float = field(default_factory=time.time)

    @property
    def elapsed(self) -> float:
        return time.time() - self.started


# Convention des guides et des calculateurs : 1.0 est le point mort, pas le
# profit. En dessous, le contrat detruit de la valeur.
SEUIL_PROFITABLE = 1.0

#: Une collection calculee depuis moins longtemps n'est pas recalculee par un
#: balayage : son plan est repris du journal. Au-dela, ses annonces ont pu
#: partir -- un plan est perissable.
RECALCUL_APRES = 6 * 3600

#: Marche ou l'application estime la revente des sorties. La strategie achete
#: et revend sur CSFloat pour retirer l'argent : estimer sur Steam comptait en
#: monnaie Steam, et l'ecart entre les deux suffisait a rendre perdant un
#: contrat gagnant (mesure sur l'Arabesque, octobre 2026).
MARCHE_REVENTE = "CSFloat"


class BalayageExterne(Exception):
    """Un balayage lance hors de l'application (`sweep`) tient le verrou."""

    def __init__(self, occupant: dict):
        super().__init__(occupant.get("qui", "?"))
        self.occupant = occupant


def _ligne_resultat(plan_id: str, collection: str, rarity: str, payload: dict) -> dict:
    """Une collection traitee, telle que la liste d'un balayage la montre.

    Partagee par le calcul et par la reprise du journal : un plan repris doit
    se lire exactement comme un plan qu'on vient de calculer.
    """
    return {
        "plan_id": plan_id,
        "collection": collection,
        "rarity": RARITES[rarity].label,
        "cost": payload["cost"],
        "net": payload["net"],
        "profit": payload["profit"],
        "roi": payload["roi"],
        "profitability": payload.get("profitability", 0.0),
        "outcomes": len(payload["outcomes"]),
        "worst_profit": payload.get("worst_profit"),
        "all_profitable": payload.get("all_profitable", False),
        "win_probability": payload.get("win_probability", 0.0),
        "stdev": payload.get("stdev", 0.0),
    }


class App:
    """Etat partage du serveur : base, cle, taches."""

    def __init__(self, db: SkinDatabase, api_key: str, *, rate: int = 10,
                 journal: Journal | None = None, objectif: str = "ev"):
        self.db = db
        # Panier retenu dans chaque collection par le balayage (voir
        # `plan.OBJECTIFS`). Fixe au lancement du serveur ; le journal ne rend
        # que les plans de cet objectif, sans quoi deux balayages sous deux
        # objectifs se melangeraient a l'affichage comme a la reprise.
        self.objectif = objectif
        self._api_key = api_key  # jamais expose
        self.rate = rate
        self.batches: dict[str, Batch] = {}
        self.inventory_jobs: dict[str, InventoryJob] = {}
        # L'inventaire coute une requete a lire et ne bouge pas entre deux
        # clics : le relire a chaque affichage gaspillerait du quota.
        self._inventaire: list | None = None
        self._inventaire_lu: float = 0.0
        self.journal = journal or Journal()
        self._lock = threading.Lock()
        # L'API CSFloat cote en USD, mais le site affiche -- et facture -- dans
        # la devise du profil. Sans conversion, les montants ne correspondent a
        # rien de ce que l'utilisateur voit ni de ce qu'il paie.
        self.currency = "USD"
        self.rate_usd = 1.0
        self._devise_chargee = False
        # "USD" est a la fois une reponse et une valeur par defaut. Sans ce
        # drapeau, une lecture ratee est indiscernable d'un compte en dollars,
        # et la page affirme une devise qu'elle n'a jamais verifiee.
        self._devise_lue = False
        # Le code evolue, le serveur non : un processus lance avant une
        # correction continue de servir l'ancienne logique. Afficher son heure
        # de demarrage rend ce piege visible au lieu de le laisser deviner.
        self.started_at = time.time()

    def load_currency(self) -> None:
        """Interroge une fois le profil et les taux. Echec = on reste en USD."""
        if self._devise_chargee:
            return
        self._devise_chargee = True
        try:
            source = CSFloat(self._api_key, calls_per_minute=self.rate)
            devise = source.account_currency()
            if devise:
                self._devise_lue = True
                if devise != "USD":
                    self.rate_usd = source.usd_rate(devise)
                    self.currency = devise
        except Exception:  # noqa: BLE001 - la conversion est un confort
            log.warning("Devise du compte indisponible, affichage en USD")

    @property
    def currency_known(self) -> bool:
        """La devise affichee vient-elle du compte, ou du defaut ?"""
        return self._devise_lue

    def conv(self, montant_usd: float) -> float:
        return round(montant_usd * self.rate_usd, 2)

    def collections(self, rarity_name: str) -> list[dict]:
        rarity = RARITES[rarity_name]
        rows = []
        for c in self.db.tradeable_collections(rarity):
            sorties = c.outcomes_for_input_rarity(rarity)
            entrees = c.by_rarity(rarity)
            rows.append(
                {
                    "id": c.id,
                    "name": c.name,
                    "outcomes": len(sorties),
                    "inputs": len(entrees),
                    # Moyenne d'entree maximale gardant la sortie en Factory
                    # New. Haut = presque n'importe quelle entree suffit ; bas
                    # = il faut trier les annonces une par une.
                    "fn_threshold": round(c.factory_new_threshold(rarity), 4),
                    # Cout en requetes CSFloat : une par couple (skin, usure).
                    "requests": sum(len(s.available_wears()) for s in entrees),
                }
            )
        rows.sort(key=lambda r: (r["outcomes"], r["name"]))
        return rows

    # --- Inventaire ---

    def inventaire(self, *, force: bool = False) -> list:
        """Objets possedes, relus au plus une fois par minute.

        Une lecture coute une requete et l'inventaire ne change pas entre deux
        clics de l'interface.
        """
        if not force and self._inventaire is not None:
            if time.time() - self._inventaire_lu < 60:
                return self._inventaire
        source = CSFloat(self._api_key, calls_per_minute=self.rate)
        self._inventaire = from_csfloat_rows(source.inventory())
        self._inventaire_lu = time.time()
        return self._inventaire

    def inventory_overview(self, rarity_name: str, *, force: bool = False) -> dict:
        """Ce que contient l'inventaire et ce qu'un calcul couterait.

        Le cout est annonce AVANT de lancer, comme pour un plan : le quota
        CSFloat se vide vite, et l'utilisateur doit pouvoir renoncer.
        """
        self.load_currency()
        items = self.inventaire(force=force)
        rarity = RARITES[rarity_name]
        constructibles = buildable_collections(self.db, items, rarity)
        return {
            "rarity": rarity.label,
            "currency": self.currency,
            "summary": inventory_summary(self.db, items),
            "buildable": constructibles,
            "requests": sum(c["requests"] for c in constructibles),
            "gaps": [
                {"collection": nom, "owned": n}
                for nom, n in inventory_gaps(self.db, items, rarity)
            ],
            "read_at": self._inventaire_lu,
        }

    def start_inventory(self, rarity_name: str) -> InventoryJob:
        job = InventoryJob(id=uuid.uuid4().hex[:12], rarity=rarity_name)
        with self._lock:
            self.inventory_jobs[job.id] = job
        threading.Thread(
            target=self._run_inventory, args=(job,), daemon=True
        ).start()
        return job

    def _run_inventory(self, job: InventoryJob) -> None:
        try:
            self.load_currency()
            items = self.inventaire()
            rarity = RARITES[job.rarity]
            source = CSFloat(self._api_key, calls_per_minute=self.rate)
            pricer = CSFloatPricer(source)

            plans = best_inventory_tradeups(
                self.db, items, pricer, rarity,
                # On montre aussi les perdants : c'est une information, pas un
                # echec. Savoir que dix skins valent plus vendus que fondus
                # vaut mieux que de ne rien afficher.
                include_losing=True,
            )
            job.results = [self._inventory_dict(p) for p in plans]
            job.gaps = [
                {"collection": nom, "owned": n}
                for nom, n in inventory_gaps(self.db, items, rarity)
            ]
            if not plans:
                job.state = "empty"
                job.message = (
                    f"Aucun contrat realisable en {rarity.label} : il faut dix "
                    f"objets de la meme collection a cette rarete."
                )
            else:
                job.state = "done"
                rentables = sum(1 for p in plans if p.gain > 0)
                job.message = (
                    f"{len(plans)} contrat(s) possible(s), {rentables} rentable(s)."
                )
        except RateLimited:
            job.state = "quota"
            job.message = (
                "Quota CSFloat epuise. Attendez quelques minutes : reessayer "
                "tout de suite ne fait qu'aggraver."
            )
        except Exception as exc:  # noqa: BLE001 - remonte tel quel a l'interface
            job.state = "error"
            job.message = str(exc)
            log.exception("calcul d'inventaire echoue")

    def _inventory_dict(self, plan) -> dict:
        """Serialise un contrat d'inventaire, montants dans la devise du compte."""
        r = plan.result
        return {
            "collection": plan.collection.name,
            "rarity": plan.rarity.label,
            "currency": self.currency,
            # Ce que les dix entrees rapporteraient VENDUES : fondre, c'est y
            # renoncer. Ce n'est pas ce qu'on les a payees.
            "opportunity_cost": self.conv(plan.opportunity_cost),
            "net": self.conv(r.ev_net),
            "gain": self.conv(plan.gain),
            "roi": round(r.roi, 4),
            "profitability": round(r.profitability, 4),
            # Le gain seul est trompeur : un +2 une fois sur trois vaut moins
            # qu'un +0.50 a tous les coups. Le classement a besoin des deux.
            "win_probability": round(r.profit_probability, 4),
            "always_profitable": plan.always_profitable,
            "outcomes_count": r.distinct_outcomes,
            "stdev": self.conv(r.stdev),
            "avg_float": round(r.avg_input_float, 5),
            "decorated": [i.market_hash_name for i in plan.decorated_inputs],
            "listed": [i.market_hash_name for i in plan.listed_inputs],
            "inputs": [
                {
                    "name": o.name,
                    "float": round(o.float_value, 5),
                    "value": self.conv(o.unit_cost),
                }
                for o in plan.options
            ],
            "outcomes": [
                {
                    "name": o.name,
                    "probability": round(o.probability, 4),
                    "float": round(o.float_value, 5),
                    "net": self.conv(o.net_value),
                }
                for o in r.outcomes
            ],
        }

    def inventory_job_payload(self, job: InventoryJob) -> dict:
        return {
            "id": job.id,
            "state": job.state,
            "message": job.message,
            "elapsed": round(job.elapsed),
            "rarity": libelle_rarete(job.rarity),
            "currency": self.currency,
            "results": job.results,
            "gaps": job.gaps,
        }

    # --- Balayage complet ----------------------------------------------------

    def _balayage_en_cours(self) -> Batch | None:
        """A appeler sous `self._lock`."""
        for batch in self.batches.values():
            if batch.state in ("running", "paused"):
                return batch
        return None

    def running_batch(self) -> Batch | None:
        """Le balayage qui tourne encore, en pause de quota comprise.

        Il vit dans un thread du serveur, pas dans la page : recharger la page
        le laisse tourner, et c'est par ici qu'elle le retrouve.
        """
        with self._lock:
            return self._balayage_en_cours()

    def start_batch(self, rarity_name: str) -> Batch:
        """Lance un balayage -- ou rend celui qui tourne deja.

        Deux balayages simultanes ont chacun leur instance CSFloat, donc leur
        limiteur : le debit reel double et le quota saute pour une heure. Une
        page rechargee ne voyait plus le premier et laissait en lancer un
        second ; c'est donc le serveur qui refuse.
        """
        cols = self.collections(rarity_name)
        # Meme ordre que `sweep` : jamais calculees d'abord, puis les plus
        # anciennes. Sans lui, un balayage coupe -- serveur relance, quota --
        # repartait de la premiere collection et refaisait les memes.
        # Seuls les plans estimes sur le meme marche de revente comptent : un
        # plan revendu sur Steam n'est ni repris ni pris pour deja calcule.
        # Meme chose pour un plan choisi sous un autre objectif -- qui sert
        # en revanche a mettre en tete les collections prometteuses.
        vues = self.journal.last_swept(rarity_name, sell_market=MARCHE_REVENTE,
                                       objectif=self.objectif)
        recents = self.journal.recent_plans(rarity_name, RECALCUL_APRES,
                                            sell_market=MARCHE_REVENTE,
                                            objectif=self.objectif)
        potentiel = self.journal.potentiel(rarity_name, sell_market=MARCHE_REVENTE)
        a_faire = sorted((c for c in cols if c["id"] not in recents),
                         key=lambda c: cle_de_reprise(c["id"], vues, potentiel))
        repris = []
        for c in cols:
            if c["id"] in recents:
                plan_id, payload = recents[c["id"]]
                repris.append(_ligne_resultat(plan_id, c["name"], rarity_name, payload))
        with self._lock:
            en_cours = self._balayage_en_cours()
            if en_cours is not None:
                return en_cours
            # Le verrou partage avec `sweep`, que cette application ne voit pas
            # autrement : lance par le planificateur, il peut tourner a
            # l'allumage du portable pendant qu'on ouvre la page.
            tenu = verrou.prendre("application")
            if tenu is not None and tenu.get("pid") == os.getpid():
                # Reste d'un balayage de ce meme processus : il est a nous.
                verrou.liberer()
                tenu = verrou.prendre("application")
            if tenu is not None:
                raise BalayageExterne(tenu)
            batch = Batch(
                id=uuid.uuid4().hex[:12],
                rarity=rarity_name,
                pending=[c["id"] for c in a_faire],
                total=len(cols),
                done=repris,
                reused=len(repris),
            )
            self.batches[batch.id] = batch
        threading.Thread(target=self._run_batch, args=(batch,), daemon=True).start()
        return batch

    def _run_batch(self, batch: Batch) -> None:
        try:
            self._balayer(batch)
        finally:
            verrou.liberer()

    def _balayer(self, batch: Batch) -> None:
        self.load_currency()
        source = CSFloat(self._api_key, calls_per_minute=self.rate)

        while batch.pending and batch.state in ("running", "paused"):
            if batch.state == "paused":
                if time.time() < batch.resume_at:
                    time.sleep(5)
                    continue
                batch.state = "running"
                batch.message = ""

            cid = batch.pending[0]
            col = self.db.collection(cid)
            try:
                # Revente estimee sur CSFloat : on y achete et on y revend,
                # pour retirer l'argent. Steam n'est plus interroge du tout,
                # ce qui supprime aussi ses minutes d'attente quand il refuse.
                plan = build_plan(self.db, col, RARITES[batch.rarity], source,
                                  objectif=self.objectif)
            except RateLimited:
                # On NE retire PAS la collection de la file : le quota reviendra
                # et elle sera retentee. Perdre une collection parce que l'API a
                # dit non serait un trou silencieux dans le balayage.
                batch.state = "paused"
                batch.resume_at = time.time() + 600
                batch.message = (
                    "Quota CSFloat epuise. Reprise automatique dans 10 minutes."
                )
                continue
            except Exception as exc:  # noqa: BLE001
                log.exception("Balayage : %s en echec", col.name)
                batch.pending.pop(0)
                batch.failed.append({"collection": col.name,
                                     "rarity": RARITES[batch.rarity].label,
                                     "error": str(exc)})
                continue

            batch.pending.pop(0)
            if plan is None:
                batch.failed.append(
                    {"collection": col.name,
                     "rarity": RARITES[batch.rarity].label,
                     "error": "pas assez d'annonces"}
                )
                continue

            # Meme garde que `sweep` : une sortie sans prix vaut zero dans
            # l'EV et donne un plan d'apparence normale, entierement faux.
            # `pending` a deja ete depile juste au-dessus : ne pas le refaire,
            # sinon la collection SUIVANTE disparait du balayage en silence.
            if plan.result.unpriced_probability > 0.02:
                batch.failed.append(
                    {"collection": col.name,
                     "rarity": RARITES[batch.rarity].label,
                     "error": "sorties non cotees"}
                )
                continue

            payload = self._plan_dict(plan)
            plan_id = self.journal.save_plan(
                payload, collection_id=cid, rarity=batch.rarity
            )
            batch.done.append(
                _ligne_resultat(plan_id, col.name, batch.rarity, payload)
            )

        if batch.state != "stopped":
            batch.state = "finished"
            batch.message = (
                f"{len(batch.done)} plans calcules, {len(batch.failed)} echecs."
            )

    def batch_payload(self, batch: Batch) -> dict:
        """Ce que la page affiche : les contrats rentables, et eux seuls.

        Le tri se fait ici, pas dans le navigateur. Un contrat sous le point
        mort n'est pas un candidat moins bon, c'est une perte : le presenter
        dans une liste de recommandations, meme dernier, invite a le lire
        comme une option. Rien n'est perdu pour autant -- tous les plans sont
        enregistres au journal, la liste "Plans calcules" de Mes contrats les
        retrouve.
        """
        retenus = [d for d in batch.done
                   if d.get("profitability", 0.0) >= SEUIL_PROFITABLE]
        retenus.sort(key=lambda d: -d["profitability"])
        return {
            "id": batch.id,
            "rarity": batch.rarity,
            "state": batch.state,
            "message": batch.message,
            "total": batch.total,
            "remaining": len(batch.pending),
            "progress": round(batch.progress, 3),
            "elapsed": round(time.time() - batch.started),
            "resume_in": max(0, round(batch.resume_at - time.time())),
            "currency": self.currency,
            "computed": len(batch.done),
            "reused": batch.reused,
            "rejected": len(batch.done) - len(retenus),
            "results": retenus,
            "failed": batch.failed[-10:],
        }

    def _plan_dict(self, plan: Plan) -> dict:
        """Serialise un plan, montants convertis dans la devise du compte.

        Le contenu vit dans `plan.plan_payload` : il y avait deux serialiseurs,
        un ici et un dans `cli.py`, qui divergeaient champ par champ.
        """
        return plan_payload(plan, self.currency, self.conv)

    def remplacant(self, item_id: str) -> dict:
        """Les annonces qui remplacent un objet perdu sans changer les sorties.

        Une requete CSFloat par usure lue (voir `remplacement`). Les prix du
        plan et ceux des annonces doivent compter dans la meme devise : le cout
        du contrat additionne les uns et les autres.
        """
        contrat = self.journal.contract_of_item(item_id)
        if contrat is None:
            raise KeyError(item_id)
        payload = self.journal.plan_payload(contrat.plan_id) or {}
        self.load_currency()
        devise = payload.get("currency", "USD")
        if devise != self.currency:
            raise ValueError(f"le plan compte en {devise} et le compte en "
                             f"{self.currency} : les prix ne s'additionnent pas")
        source = CSFloat(self._api_key, calls_per_minute=self.rate)
        return chercher_remplacant(self.db, payload, contrat.items, item_id,
                                   source, conv=self.conv)

    def contract_payload(self, c) -> dict:
        """Etat d'un contrat : le REEL confronte a ce qui etait prevu.

        La comparaison est le coeur du suivi. Un plan dit ce qu'il fallait
        acheter ; des qu'une annonce part on prend un substitut, et le float
        moyen derive -- ce qui peut changer l'usure de sortie et donc le gain.
        """
        return {
            "id": c.id,
            "plan_id": c.plan_id,
            "currency": self.currency,
            "collection": c.collection_name,
            "rarity": libelle_rarete(c.rarity),
            "created_at": c.created_at,
            "status": c.status,
            "notes": c.notes,
            "planned_cost": round(c.planned_cost, 2),
            "planned_profit": round(c.planned_profit, 2),
            "spent": round(c.spent, 2),
            "purchased": len(c.purchased),
            "complete": c.complete,
            # Moyenne NORMALISEE des dix entrees et paliers de sortie qu'elle
            # donne ; None si le plan ne permet pas le calcul.
            "float_state": etat_du_float(
                self.db, self.journal.plan_payload(c.plan_id) or {}, c.items),
            "craftable_at": c.craftable_at,
            "craftable": c.craftable,
            "items": [
                {
                    "id": i.id,
                    "name": i.market_hash_name,
                    "float": round(i.float_value, 4),
                    "price": round(i.price, 2),
                    "url": (
                        f"https://csfloat.com/item/{i.listing_id}"
                        if i.listing_id else None
                    ),
                    "purchased": i.purchased,
                    "purchased_at": i.purchased_at,
                    "tradable_at": i.tradable_at,
                    "locked": i.locked,
                    "from_plan": i.from_plan,
                }
                for i in c.items
            ],
        }


# --- HTTP --------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    app: App  # injecte par serve()

    def log_message(self, fmt, *args):  # silence les logs par requete
        log.debug(fmt, *args)

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # L'application evolue a chaque redemarrage : une page servie depuis le
        # cache donne l'impression que les corrections n'ont pas pris effet.
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: dict, code: int = 200) -> None:
        self._send(code, json.dumps(payload).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        route = urlparse(self.path)
        params = parse_qs(route.query)

        if route.path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif route.path == "/api/collections":
            rarity = (params.get("rarity") or ["mil-spec"])[0]
            if rarity not in RARITES:
                self._json({"error": "rarete inconnue"}, 400)
                return
            self._json({"collections": self.app.collections(rarity)})
        elif route.path == "/api/status":
            # Deux requetes CSFloat au plus, une fois par processus, et elles
            # ne cotent aucun objet. C'est le prix d'une en-tete qui dit vrai :
            # annoncer USD a un compte en euros fausse toute lecture des
            # montants, et le decalage ne se voit nulle part ailleurs.
            self.app.load_currency()
            en_cours = self.app.running_batch()
            self._json({
                "started_at": self.app.started_at,
                "currency": self.app.currency,
                "currency_known": self.app.currency_known,
                # Pour qu'une page rechargee reprenne le suivi au lieu de
                # croire qu'aucun balayage ne tourne.
                "batch": en_cours.id if en_cours else None,
            })
        elif route.path.startswith("/api/batch/"):
            batch = self.app.batches.get(route.path.rsplit("/", 1)[-1])
            if batch is None:
                self._json({"error": "balayage inconnu"}, 404)
                return
            self._json(self.app.batch_payload(batch))
        elif route.path == "/api/inventory":
            rarity = (params.get("rarity") or ["mil-spec"])[0]
            if rarity not in RARITES:
                self._json({"error": "rarete inconnue"}, 400)
                return
            force = (params.get("force") or ["0"])[0] == "1"
            try:
                self._json(self.app.inventory_overview(rarity, force=force))
            except RateLimited:
                self._json({"error": "Quota CSFloat epuise. Attendez quelques "
                                     "minutes avant de relire l'inventaire."}, 429)
            except Exception as exc:  # noqa: BLE001
                self._json({"error": str(exc)}, 502)
        elif route.path.startswith("/api/inventory-job/"):
            job = self.app.inventory_jobs.get(route.path.rsplit("/", 1)[-1])
            if job is None:
                self._json({"error": "calcul inconnu"}, 404)
                return
            self._json(self.app.inventory_job_payload(job))
        elif route.path == "/api/latest":
            # Ce que la nuit a trouve. Aucune requete, aucune attente : un
            # balayage complet dure plus d'une heure, il n'a pas a etre refait
            # parce qu'on ouvre la page. Mil-Spec par defaut : c'est la rarete
            # que balayage_nuit.cmd calcule.
            rarity = (params.get("rarity") or ["mil-spec"])[0]
            if rarity not in RARITES:
                self._json({"error": "rarete inconnue"}, 400)
                return
            self._json({
                "plans": self.app.journal.latest_profitable(
                    rarity, sell_market=MARCHE_REVENTE,
                    objectif=self.app.objectif),
                "currency": self.app.currency,
            })
        elif route.path == "/api/history":
            plans = self.app.journal.plans(limit=40)
            for ligne in plans:
                ligne["rarity"] = libelle_rarete(ligne.get("rarity"))
            self._json({"plans": plans})
        elif route.path.startswith("/api/plan/"):
            payload = self.app.journal.plan_payload(route.path.rsplit("/", 1)[-1])
            if payload is None:
                self._json({"error": "plan inconnu"}, 404)
                return
            # Les plans enregistres avant la conversion de devise sont en USD.
            # Mieux vaut le dire que laisser croire qu'ils sont dans la devise
            # du compte.
            payload.setdefault("currency", "USD")
            self._json({"plan": payload})
        elif route.path == "/api/contracts":
            actifs = (params.get("all") or ["0"])[0] != "1"
            self._json({
                "contracts": [
                    self.app.contract_payload(c)
                    for c in self.app.journal.contracts(include_done=not actifs)
                ]
            })
        else:
            self._send(404, b"introuvable", "text/plain; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        chemin = urlparse(self.path).path
        taille = int(self.headers.get("Content-Length") or 0)
        try:
            corps = json.loads(self.rfile.read(taille) or b"{}")
        except json.JSONDecodeError:
            self._json({"error": "corps illisible"}, 400)
            return

        j = self.app.journal
        if chemin == "/api/inventory":
            rarity = corps.get("rarity", "mil-spec")
            if rarity not in RARITES:
                self._json({"error": "rarete inconnue"}, 400)
                return
            job = self.app.start_inventory(rarity)
            self._json({"id": job.id})
            return

        if chemin == "/api/batch":
            rarity = corps.get("rarity", "mil-spec")
            if rarity not in RARITES:
                self._json({"error": "rarete inconnue"}, 400)
                return
            avant = self.app.running_batch()
            try:
                batch = self.app.start_batch(rarity)
            except BalayageExterne as exc:
                self._json({"error": (
                    f"Un balayage tourne deja hors de l'application "
                    f"({exc.occupant.get('qui', '?')}, pid "
                    f"{exc.occupant.get('pid', '?')}) : un second doublerait "
                    f"le debit CSFloat. Ses plans s'afficheront ici a mesure "
                    f"qu'il les enregistre -- rechargez la page.")}, 409)
                return
            self._json({
                "batch": batch.id,
                "total": batch.total,
                # Aucun second balayage n'a ete lance : la page le dit, au lieu
                # de laisser croire que sa demande a ete prise.
                "already_running": avant is not None and avant.id == batch.id,
                "rarity": batch.rarity,
            })
            return
        if chemin == "/api/batch/stop":
            batch = self.app.batches.get(corps.get("batch", ""))
            if batch is None:
                self._json({"error": "balayage inconnu"}, 404)
                return
            batch.state = "stopped"
            batch.message = "Interrompu."
            self._json({"ok": True})
            return
        if chemin == "/api/follow":
            try:
                self._json({"contract": j.follow(corps.get("plan", ""))})
            except KeyError:
                self._json({"error": "plan inconnu"}, 404)
            return
        if chemin == "/api/item":
            item = corps.get("item")
            if not item:
                self._json({"error": "objet manquant"}, 400)
                return
            if corps.get("action") == "remplacant":
                try:
                    self._json(self.app.remplacant(item))
                except KeyError:
                    self._json({"error": "objet inconnu"}, 404)
                except RateLimited:
                    self._json({"error": "quota CSFloat epuise, reessayez plus "
                                         "tard"}, 429)
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)
                return
            if corps.get("action") == "annuler":
                j.unmark_purchased(item)
            elif corps.get("action") == "remplacer":
                j.replace_item(
                    item, name=corps.get("name", ""),
                    float_value=float(corps.get("float", 0)),
                    price=float(corps.get("price", 0)),
                    listing_id=corps.get("listing_id") or None,
                )
            else:
                j.mark_purchased(
                    item,
                    price=float(corps["price"]) if corps.get("price") else None,
                    float_value=float(corps["float"]) if corps.get("float") else None,
                )
            self._json({"ok": True})
            return
        if chemin == "/api/contract":
            cid = corps.get("contract", "")
            if corps.get("delete"):
                j.delete_contract(cid)
            else:
                if corps.get("status"):
                    j.set_status(cid, corps["status"])
                if corps.get("notes") is not None:
                    j.set_notes(cid, corps["notes"])
            self._json({"ok": True})
            return
        self._send(404, b"introuvable", "text/plain; charset=utf-8")


def serve(*, host: str = "127.0.0.1", port: int = 8765, rate: int = 10,
          open_browser: bool = True, db_path: str | None = None,
          objectif: str = "ev") -> None:
    """Demarre l'application locale."""
    key = csfloat_api_key()
    if not key:
        raise SystemExit(
            "Cle API CSFloat absente. Renseigne CSFLOAT_API_KEY dans .env."
        )

    handler = type("BoundHandler", (Handler,),
                   {"app": App(SkinDatabase.load(db_path), key, rate=rate,
                                objectif=objectif)})
    # 127.0.0.1 et pas 0.0.0.0 : le serveur detient une cle API, il n'a rien a
    # faire sur le reseau local.
    serveur = ThreadingHTTPServer((host, port), handler)
    url = f"http://{host}:{port}/"
    print(f"Application sur {url}   (Ctrl+C pour arreter)")
    if open_browser:
        webbrowser.open(url)
    try:
        serveur.serve_forever()
    except KeyboardInterrupt:
        print("\nArret.")
    finally:
        serveur.server_close()


PAGE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TradeUpFinder</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1b1f24;--muted:#5b6673;--line:#e2e6eb;
--pos:#0f7a3d;--neg:#b3261e;--warn:#8a5a00;--warn-bg:#fff6e0;--accent:#1a56b0;
--band:#edf2fa;}
@media(prefers-color-scheme:dark){:root{--bg:#14171b;--card:#1c2126;--ink:#e8ecf1;
--muted:#9aa5b1;--line:#2b3239;--pos:#4ec27e;--neg:#ff6b5e;--warn:#f0b400;
--warn-bg:#2e2609;--accent:#6ba5ff;--band:#1a2230;}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
/* --- Mise en page : menu lateral + contenu --- */
/* Les onglets passent dans une colonne fixe a gauche : ils restent visibles
   quel que soit le defilement, et l'en-tete ne mange plus de hauteur. */
.app{display:grid;grid-template-columns:232px minmax(0,1fr);min-height:100vh}
.side{position:sticky;top:0;height:100vh;display:flex;flex-direction:column;
padding:22px 14px 18px;background:var(--card);border-right:1px solid var(--line)}
.marque{display:flex;align-items:center;gap:9px;font-size:18px;font-weight:750;
padding:0 10px 22px;letter-spacing:-.01em}
.marque svg{width:22px;height:22px;color:var(--accent)}
.side .tabs{display:flex;flex-direction:column;gap:2px}
.side .tab{display:flex;align-items:center;gap:10px;padding:8px 10px;
border-radius:8px;font-weight:550;color:var(--muted);cursor:pointer}
.side .tab:hover,.side .tab.on{background:var(--bg);color:var(--ink)}
.tab svg{width:17px;height:17px;flex:none}
.compte{margin-left:auto;min-width:22px;padding:0 6px;border:1px solid var(--line);
border-radius:10px;font-size:12px;text-align:center;color:var(--muted)}
.compte:empty{display:none}
.side-pied{margin-top:auto;padding:14px 10px 0;border-top:1px solid var(--line);
font-size:12px;color:var(--muted);line-height:1.7}
.side-pied b{color:var(--ink)}
.main{padding:0 28px 60px}
/* Le bandeau teinte porte la barre d'outils ET les chiffres de l'onglet : ce
   qu'on regarde en premier, avant le detail des cartes. */
.bandeau{background:var(--band);margin:0 -28px 22px;padding:18px 28px 26px;
border-bottom:1px solid var(--line)}
.barre{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.barre h1{flex:1;margin:0}
.barre label{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:14px}
.stats{display:grid;gap:28px;align-items:end;
grid-template-columns:minmax(240px,1.5fr) minmax(200px,1fr) repeat(2,minmax(140px,.8fr))}
.stats .titre{font-weight:600;margin-bottom:10px}
.graphe{display:flex;align-items:flex-end;gap:10px;height:104px;
border-bottom:1px solid var(--line)}
.graphe .col-b{flex:1;max-width:26px;display:flex;flex-direction:column;
justify-content:flex-end;height:100%;text-align:center}
.graphe i{display:block;border-radius:3px 3px 0 0;background:var(--accent)}
/* Hachure : le tirage peut faire perdre. Barre pleine : toutes les sorties
   sont rentables. La difference se lit sans legende a cote de chaque barre. */
.graphe i.hach{background:repeating-linear-gradient(135deg,var(--accent) 0 1.5px,
transparent 1.5px 5px);border:1px solid var(--accent);border-bottom:0}
.graphe-lab{display:flex;gap:10px;margin-top:5px}
.graphe-lab span{flex:1;max-width:26px;font-size:11px;color:var(--muted);
text-align:center;overflow:hidden;white-space:nowrap}
.cadran{text-align:center}
/* Le chiffre se pose dans le creux de l'arc, le libelle SOUS l'arc : dans le
   creux, un libelle long touche les graduations des extremites. */
.cadran .arc{position:relative;max-width:230px;margin:0 auto}
.cadran svg{width:100%;display:block}
.cadran .val{position:absolute;left:0;right:0;bottom:2px;font-size:28px;
font-weight:600;line-height:1}
.cadran .lab{font-size:13px;color:var(--muted);margin-top:8px}
.stat .val{font-size:34px;font-weight:600;letter-spacing:-.02em;line-height:1.1;
font-variant-numeric:tabular-nums}
.stat .lab{display:flex;align-items:flex-end;gap:18px;
margin-top:26px;font-size:13px;color:var(--muted)}
.stat a{color:var(--ink);text-decoration:none;font-size:18px}
.vide{color:var(--muted);font-size:13px;align-self:center}
/* --- Calendrier des deblocages (onglet Mes contrats) --- */
.stats.agenda{grid-template-columns:minmax(340px,2.2fr) repeat(3,minmax(140px,.8fr))}
.calendrier{display:grid;grid-template-columns:repeat(8,minmax(0,1fr));gap:6px}
.jour{display:flex;flex-direction:column;align-items:center;gap:4px;min-height:96px;
padding:6px 4px 8px;background:var(--card);border:1px solid var(--line);
border-radius:8px;text-align:center}
.jour.auj{border-color:var(--accent)}
.jour-nom{font-size:11px;color:var(--muted);text-transform:uppercase}
.jour-num{font-size:16px;font-weight:650}
.deblo{display:block;width:100%;padding:1px 3px;border-radius:4px;font-size:11px;
background:var(--accent);color:var(--card);cursor:pointer;overflow:hidden;
white-space:nowrap;text-overflow:ellipsis}
/* --- Colonnes de suivi des contrats --- */
.kanban{display:grid;gap:18px;align-items:start;margin-bottom:22px;
grid-template-columns:repeat(auto-fit,minmax(250px,1fr))}
.kanban>.card{grid-column:1/-1}
.colonne{display:flex;flex-direction:column;gap:12px;min-width:0}
.colonne-tete{display:flex;justify-content:space-between;align-items:center}
.colonne-tete h2{font-size:19px;font-weight:600;margin:0}
.nb{padding:1px 9px;border:1px solid var(--line);border-radius:6px;font-size:13px;
background:var(--card)}
.mini{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:14px 16px}
.mini h3{font-size:15px;margin:0 0 6px}
.mini .muted{font-size:13px}
.mini details{margin-top:10px}
/* La carte foncee de la maquette : reservee au contrat qui demande d'AGIR. */
.mini.fort{background:var(--ink);color:var(--card);border-color:var(--ink)}
.mini.fort .muted,.mini.fort th{color:var(--card);opacity:.72}
.mini.fort summary{color:var(--card)}
.mini.fort .puce{border-color:rgba(127,127,127,.45)}
.mini[data-ouvrir]{cursor:pointer;transition:border-color .15s,box-shadow .15s}
.mini[data-ouvrir]:hover,.mini[data-ouvrir]:focus-visible{border-color:var(--accent);
box-shadow:0 3px 14px rgba(0,0,0,.10);outline:none}
/* --- Modale d'un contrat --- */
dialog.modale{width:min(940px,calc(100vw - 32px));max-height:calc(100vh - 48px);
padding:0;border:1px solid var(--line);border-radius:14px;background:var(--card);
color:var(--ink);box-shadow:0 20px 60px rgba(0,0,0,.3)}
dialog.modale::backdrop{background:rgba(12,16,24,.5)}
.modale-corps{padding:22px 24px 8px}
.modale-corps h2{font-size:20px;margin:0 0 4px}
/* Les actions restent a portee quand la liste des objets defile. */
.modale-pied{position:sticky;bottom:0;display:flex;justify-content:space-between;
align-items:center;gap:12px;flex-wrap:wrap;padding:14px 24px;
background:var(--bg);border-top:1px solid var(--line)}
.colonne-vide{border:1px dashed var(--line);border-radius:12px;padding:14px 16px;
color:var(--muted);font-size:13px}
.puces{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:12px}
.puce{display:inline-flex;align-items:center;gap:5px;padding:2px 8px;font-size:12px;
border:1px solid var(--line);border-radius:6px;white-space:nowrap}
.puce svg{width:13px;height:13px}
@media(max-width:860px){
.app{grid-template-columns:1fr}
.side{position:static;height:auto;flex-direction:row;flex-wrap:wrap;
align-items:center;gap:8px;padding:12px 16px;border-right:0;
border-bottom:1px solid var(--line)}
.marque{padding:0 10px 0 0}
.side .tabs{flex-direction:row;flex-wrap:wrap}
.side-pied{display:none}
.main{padding:0 16px 40px}
.bandeau{margin:0 -16px 18px;padding:16px}
.stats,.stats.agenda{grid-template-columns:1fr 1fr}
.stats.agenda>div:first-child{grid-column:1/-1}
}
/* Les TABLEAUX gagnent a s'etaler, la PROSE non : une ligne de 2000 px ne
   se lit plus, l'oeil perd le debut de la ligne suivante. D'ou une mesure
   limitee sur les paragraphes seulement. */
p.muted,.warn{max-width:88ch}
/* Les cartes se mettent cote a cote des que la largeur le permet, au lieu de
   laisser la moitie de l'ecran vide sous une colonne unique.
   Le seuil de 640 px n'est pas esthetique, il est mesure : il donne DEUX
   colonnes des 1300 px de fenetre, la ou 720 px en laissait une seule jusqu'a
   1536 px -- soit une carte de 1384 px pour quatre tuiles de chiffres, etiree
   pour rien. En dessous de 640 px le tableau "comment acheter" passe en
   defilement horizontal, et un prix hors de l'ecran ne se lit pas.
   `align-items:start` evite qu'une carte courte s'etire a la hauteur de sa
   voisine. */
.grille{display:grid;gap:14px;align-items:start;
grid-template-columns:repeat(auto-fill,minmax(640px,1fr))}
.grille>.card{margin-bottom:0}
/* La gouttiere de la grille espace les cartes ENTRE elles, pas la grille de ce
   qui la suit. Comme les cartes y perdent leur marge, le dernier contrat suivi
   collait au bloc d'historique juste en dessous. `:not(:empty)` evite un espace
   fantome quand il n'y a aucun contrat a afficher. */
.grille:not(:empty){margin-bottom:14px}
/* Un message d'en-tete n'est pas une carte : il tient la LIGNE entiere. Sans
   cela il occupe une cellule et decale toutes les cartes d'un cran. */
.grille>p,.grille>.plein{grid-column:1/-1;margin:0}
h1{font-size:22px;margin:0 0 4px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:18px;margin-bottom:14px}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
select,input{padding:7px 10px;border:1px solid var(--line);border-radius:7px;
background:var(--card);color:var(--ink);font:inherit}
button{padding:7px 14px;border:0;border-radius:7px;background:var(--accent);
color:#fff;font:inherit;font-weight:600;cursor:pointer}
button:disabled{opacity:.5;cursor:not-allowed}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);
white-space:nowrap}
/* Une cellule de PROSE doit revenir a la ligne. Sans ca, le `nowrap` ci-dessus
   la force sur une seule ligne et pousse tout le tableau en defilement
   horizontal -- un prix hors de l'ecran ne se lit pas. */
td.libre{white-space:normal;min-width:20ch}
th{font-size:12px;color:var(--muted)}
td.num,th.num{text-align:right}
.pane{display:none}.pane.on{display:block}
button.ghost{background:transparent;color:var(--accent);border:1px solid var(--line)}
button.sm{padding:3px 10px;font-size:13px}
button.retour{margin-bottom:14px;background:var(--card)}
button.danger{color:var(--neg)}
button.neutre{color:var(--ink);background:var(--card)}
tr.done td{opacity:.55}
.bar{height:5px;background:var(--line);border-radius:3px;overflow:hidden;margin-top:6px}
.bar>i{display:block;height:100%;background:var(--accent)}
.tag{display:inline-block;padding:1px 7px;border-radius:20px;font-size:12px;
background:var(--warn-bg);color:var(--warn);font-weight:600}
/* Une bonne nouvelle ne merite pas un bandeau : un bandeau se lit comme une
   alerte, et trois bandeaux d'affilee ne se lisent plus du tout. Le detail
   passe en `title`, disponible sans occuper la page. */
.tag.ok{background:transparent;color:var(--pos);border:1px solid var(--pos)}
.tag[title]{cursor:help}
.marques{margin-top:6px;display:flex;gap:6px;flex-wrap:wrap}
.marques:empty{display:none}
.pos{color:var(--pos)}.neg{color:var(--neg)}
.warn{background:var(--warn-bg);border-left:3px solid var(--warn);padding:10px 12px;
border-radius:0 7px 7px 0;margin-bottom:10px;font-size:14px}
a.buy{display:inline-block;padding:3px 11px;border-radius:6px;background:var(--accent);
color:#fff;text-decoration:none;font-size:13px;font-weight:600}
.muted{color:var(--muted);font-size:13px}
#banniere{position:fixed;top:0;left:0;right:0;z-index:99;padding:12px 16px;
background:var(--accent);color:#fff;font-weight:600;display:none;
box-shadow:0 2px 10px rgba(0,0,0,.25)}
#banniere.on{display:block}
#banniere.err{background:var(--neg)}
#banniere .spin{border-color:rgba(255,255,255,.4);border-top-color:#fff}
/* --- Profitabilite : la seule metrique affichee --- */
/* 100 % est le point mort, pas le profit. La page ne montre que ce qui est
   au-dessus, donc la couleur n'a plus a departager : elle confirme. */
.prof{font-weight:700;color:var(--pos)}
.gros{font-size:30px;line-height:1.1}
.jauge{height:4px;background:var(--line);border-radius:2px;overflow:hidden;
margin-top:6px}
.jauge i{display:block;height:100%;background:var(--pos)}
.tete{display:flex;justify-content:space-between;align-items:flex-start;
gap:16px;flex-wrap:wrap;margin-bottom:10px}
.tete h2{font-size:17px;margin:0 0 2px}
/* Les chiffres qui decident, en tuiles plutot qu'en ligne de texte. Le libelle
   et la valeur sont deja deux noeuds freres dans le rendu : `flex-direction`
   suffit a les empiler, sans toucher au HTML. */
.chiffres{display:grid;gap:10px;margin:14px 0;
grid-template-columns:repeat(auto-fit,minmax(140px,1fr))}
.chiffres>span{display:flex;flex-direction:column;gap:1px;padding:9px 12px;
background:var(--bg);border:1px solid var(--line);border-radius:8px;
color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.03em}
.chiffres b{color:var(--ink);font-variant-numeric:tabular-nums;font-size:20px;
font-weight:650;text-transform:none;letter-spacing:0}
.warn.ok{border-left-color:var(--pos)}
.etape{font-weight:650;margin:18px 0 4px;padding-top:14px;
border-top:1px solid var(--line)}
details{margin-top:12px}
summary{cursor:pointer;color:var(--accent);font-size:13px}
.spin{display:inline-block;width:13px;height:13px;border:2px solid var(--line);
border-top-color:var(--accent);border-radius:50%;animation:s .8s linear infinite;
vertical-align:-2px;margin-right:7px}
@keyframes s{to{transform:rotate(360deg)}}
</style></head><body><div id="banniere"></div><div class="app">

<aside class="side">
  <div class="marque">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
      stroke-linecap="round" stroke-linejoin="round"><path d="M4 17l6-6 4 4 6-8"/>
      <path d="M15 7h5v5"/></svg>
    TradeUpFinder
  </div>
  <nav class="tabs">
    <div class="tab on" data-pane="calcul">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18h18"/>
        <path d="M7 15l4-4 3 3 5-6"/></svg>
      Calculer <span class="compte" id="nb-calcul"></span></div>
    <div class="tab" data-pane="inventaire">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="7" width="18"
        height="13" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
      Mon inventaire</div>
    <div class="tab" data-pane="contrats">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="5"
        height="16" rx="1.5"/><rect x="10" y="4" width="5" height="11" rx="1.5"/>
        <rect x="17" y="4" width="4" height="7" rx="1.5"/></svg>
      Mes contrats <span class="compte" id="nb-contrats"></span></div>
  </nav>
  <div class="side-pied">Application locale<br>
    montants en <b id="devise">…</b> <span id="devise-note"></span><br>
    serveur démarré <b id="demarrage">…</b></div>
</aside>

<main class="main">

<div class="pane on" id="pane-calcul">
  <section class="bandeau">
    <div class="barre">
      <h1>Contrats rentables</h1>
      <label>Rareté d’entrée
        <select id="rarity">
          <option value="consumer">Consumer</option>
          <option value="industrial">Industrial</option>
          <option value="mil-spec" selected>Mil-Spec</option>
          <option value="restricted">Restricted</option>
          <option value="classified">Classified</option>
        </select>
      </label>
      <button id="chercher">Relancer maintenant (plus d’1 h)</button>
    </div>
    <div class="stats" id="stats-calcul"></div>
  </section>
  <p class="muted">Le modèle cote chaque collection de la rareté choisie et
  ne garde que les contrats <b>rentables</b> : ceux dont la revente attendue
  dépasse ce que les dix entrées coûtent. Les autres ne sont pas affichés —
  il n’y a rien à en faire. <span id="cout-balayage">…</span></p>
  <div id="avancement"></div>
  <div id="resultats" class="grille"></div>
</div>

<div class="pane" id="pane-inventaire">
  <section class="bandeau">
    <div class="barre" style="margin-bottom:0">
      <h1>Mon inventaire</h1>
      <label>Rareté d’entrée
        <select id="inv-rarity">
          <option value="consumer">Consumer</option>
          <option value="industrial">Industrial</option>
          <option value="mil-spec" selected>Mil-Spec</option>
          <option value="restricted">Restricted</option>
          <option value="classified">Classified</option>
        </select>
      </label>
      <label>Classer par
        <select id="inv-rank">
          <option value="risk_adjusted" selected>gain régulier (défaut)</option>
          <option value="safety">probabilité de gagner</option>
          <option value="ev">gain le plus élevé</option>
          <option value="roi">rendement</option>
        </select>
      </label>
      <button class="ghost sm" id="inv-relire">Relire l'inventaire</button>
    </div>
  </section>
  <div class="card">
    <p class="muted">Contrats réalisables avec les skins que vous possédez déjà.
    Les entrées sont valorisées à ce qu’elles rapporteraient <b>revendues</b> :
    fondre un skin, c’est renoncer à le vendre. Le prix que vous l’avez payé
    n’entre pas dans le calcul &mdash; il est déjà dépensé quoi que vous
    décidiez.</p>
    <div id="inv-bilan" class="muted">chargement&hellip;</div>
    <div class="row" style="border-top:1px solid var(--line);padding-top:12px;
      margin:12px 0 0">
      <button id="inv-calculer" disabled>Calculer</button>
      <span class="muted" id="inv-cout"></span>
    </div>
  </div>
  <div id="inv-sortie" class="grille"></div>
</div>

<div class="pane" id="pane-contrats">
  <section class="bandeau">
    <div class="barre">
      <h1>Mes contrats</h1>
      <label><input type="checkbox" id="tous"> afficher aussi les terminés</label>
      <button class="ghost sm" id="rafraichir">Rafraîchir</button>
    </div>
    <div class="stats agenda" id="stats-contrats"></div>
  </section>
  <div id="contrats" class="kanban"></div>
  <div class="card">
    <div class="etape">Plans calculés</div>
    <p class="muted">Tout plan calculé est conservé : il a coûté des requêtes.
    &laquo;&nbsp;Suivre&nbsp;&raquo; en fait un contrat auquel rattacher vos
    achats réels.</p>
    <div class="scroll"><table>
      <thead><tr><th>Date</th><th>Collection</th><th class="num">Coût</th>
        <th class="num">Profit</th><th class="num">Rendement</th>
        <th class="num">Suivis</th><th></th></tr></thead>
      <tbody id="histo"></tbody>
    </table></div>
  </div>
</div>

<dialog id="modale" class="modale" aria-label="Détail du contrat"></dialog>

</main>
</div>

<script>
const $ = s => document.querySelector(s);
// --- Profitabilite ----------------------------------------------------------
// Convention des guides et des calculateurs : 1.0 est le POINT MORT, pas le
// profit. Un contrat annonce "a 40 %" rend 40 centimes par euro engage, il en
// detruit 60. La page ne montre rien en dessous de 100 % : ce qui detruit de
// la valeur n'est pas un candidat, et le ranger parmi des candidats invite a
// le lire comme tel.

// Le point mort, cote client. La constante Python du meme nom ne traverse
// pas : elle sert au filtrage cote serveur, celle-ci a l'affichage.
const SEUIL_PROFITABLE = 1.0;

function profTexte(p) { return Math.round((p || 0) * 100) + '%'; }

// Jauge bornee a 200 % : au-dela l'echelle ecraserait tout le reste.
function jauge(p) {
  const pct = Math.min(100, ((p || 0) / 2) * 100);
  return '<div class="jauge"><i style="width:' + pct + '%"></i></div>';
}

// --- Bandeau de chiffres ----------------------------------------------------
// Un histogramme, un cadran, deux grands chiffres : ce qu'on lit avant d'entrer
// dans le detail des cartes. Chaque zone se rend a part, avec des donnees deja
// en memoire -- le bandeau ne coute aucune requete.

function nomCourt(nom) {
  return String(nom || '').replace(/^The /, '').replace(/ Collection$/, '');
}

// `barres` : [{valeur (0 a 1), plein, lab, titre}].
function graphe(titre, barres) {
  if (!barres.length) {
    return `<div><div class="titre">${titre}</div>
      <div class="vide">rien à afficher pour l’instant</div></div>`;
  }
  const hauteur = v => Math.max(4, Math.round(Math.min(1, v) * 100));
  return `<div><div class="titre">${titre}</div>
    <div class="graphe">${barres.map(b => `<div class="col-b" title="${b.titre}">
      <i class="${b.plein ? '' : 'hach'}" style="height:${hauteur(b.valeur)}%"></i>
      </div>`).join('')}</div>
    <div class="graphe-lab">${barres.map(b =>
      `<span>${b.lab}</span>`).join('')}</div></div>`;
}

// Demi-cercle de graduations, `part` entre 0 et 1.
function cadran(part, valeur, lab) {
  const n = 40;
  const actifs = Math.round(Math.min(1, Math.max(0, part || 0)) * n);
  let traits = '';
  for (let i = 0; i < n; i++) {
    const a = Math.PI - i * Math.PI / (n - 1);
    const c = Math.cos(a), s = Math.sin(a);
    traits += `<line x1="${(100 + 74 * c).toFixed(1)}" y1="${(100 - 74 * s).toFixed(1)}"
      x2="${(100 + 94 * c).toFixed(1)}" y2="${(100 - 94 * s).toFixed(1)}"
      style="stroke:var(${i < actifs ? '--accent' : '--line'})"
      stroke-width="2.4" stroke-linecap="round"/>`;
  }
  return `<div class="cadran"><div class="arc">
    <svg viewBox="0 0 200 104">${traits}</svg><div class="val">${valeur}</div>
    </div><div class="lab">${lab}</div></div>`;
}

function chiffre(valeur, lab, cible) {
  return `<div class="stat"><div class="val">${valeur}</div>
    <div class="lab"><span>${lab}</span>${cible
      ? `<a href="${cible}" title="voir le détail">→</a>` : ''}</div></div>`;
}

// `plans` : lignes de /api/latest ou d'un balayage, qui portent les memes
// champs et arrivent deja triees par profitabilite decroissante.
// `avancement` n'est renseigne que pendant un balayage : le cadran montre
// alors la progression plutot que le meilleur contrat.
function statsCalcul(plans, avancement) {
  const top = plans.slice(0, 10);
  const max = Math.max(1.5, ...top.map(p => p.profitability || 0));
  const barres = top.map(p => ({
    valeur: ((p.profitability || 0) - 1) / (max - 1),
    plein: !!p.all_profitable,
    lab: nomCourt(p.collection).slice(0, 4),
    titre: nomCourt(p.collection) + ' : ' + profTexte(p.profitability) +
      (p.all_profitable ? ', toutes les sorties rentables'
        : ', le tirage peut faire perdre'),
  }));
  const meilleur = plans[0];
  const enCours = avancement !== null && avancement !== undefined;
  const cad = enCours
    ? cadran(avancement, Math.round(avancement * 100) + '%', 'balayage en cours')
    : meilleur
      ? cadran(meilleur.win_probability,
          Math.round((meilleur.win_probability || 0) * 100) + '%',
          'chances de gagner, meilleur contrat')
      : cadran(0, '—', 'aucun contrat rentable');
  const gain = plans.length ? Math.max(...plans.map(p => p.profit || 0)) : null;
  return graphe('Profitabilité au-dessus du point mort', barres) + cad +
    chiffre(plans.length, 'contrats<br>rentables', '#resultats') +
    chiffre(gain === null ? '—' : '+' + gain.toFixed(2),
      'meilleur gain<br>par contrat', null);
}

// Pas d'histogramme ici : celui des entrees achetees repetait les "x/10" des
// vignettes. Ce que la page ne montrait nulle part d'un coup d'oeil, c'est
// QUAND revenir -- le verrou de 7 jours fixe le jour ou chaque contrat complet
// devient executable, et ces dates etaient eparpillees dans les vignettes.
function calendrier(l) {
  const debut = new Date();
  debut.setHours(0, 0, 0, 0);
  const jour = 24 * 3600 * 1000;
  const jours = Array.from({length: 8}, () => []);
  l.filter(c => colonneDe(c) === 'verrou' && c.craftable_at).forEach(c => {
    const i = Math.floor((c.craftable_at * 1000 - debut.getTime()) / jour);
    jours[Math.min(7, Math.max(0, i))].push(c);
  });
  const total = jours.reduce((n, j) => n + j.length, 0);
  const cases = jours.map((j, i) => {
    const d = new Date(debut.getTime() + i * jour);
    const nom = i === 0 ? 'auj.'
      : d.toLocaleDateString('fr-FR', {weekday: 'short'});
    return `<div class="jour${i === 0 ? ' auj' : ''}">
      <div class="jour-nom">${nom}</div><div class="jour-num">${d.getDate()}</div>
      ${j.map(c => `<span class="deblo" data-ouvrir="${c.id}"
        title="${nomCourt(c.collection)} : exécutable le ${dt(c.craftable_at)}"
        >${nomCourt(c.collection)}</span>`).join('')}</div>`;
  }).join('');
  return `<div><div class="titre">Exécutables dans les 7 prochains jours</div>
    <div class="calendrier">${cases}</div>
    ${total ? '' : '<div class="vide" style="margin-top:8px">aucun contrat en '
      + 'attente de son verrou</div>'}</div>`;
}

function statsContrats(l) {
  const actifs = l.filter(c => colonneDe(c) !== 'fini');
  const depense = actifs.reduce((s, c) => s + c.spent, 0);
  const prevu = actifs.reduce((s, c) => s + c.planned_cost, 0);
  const gain = actifs.reduce((s, c) => s + (c.planned_profit || 0), 0);
  const prets = actifs.filter(c => c.craftable).length;
  return calendrier(l) +
    chiffre(prets, 'exécutables<br>maintenant', '#contrats') +
    chiffre((gain >= 0 ? '+' : '') + gain.toFixed(2),
      'gain prévu des<br>contrats en cours', null) +
    chiffre(depense.toFixed(2), 'dépensés sur ' + prevu.toFixed(2) +
      '<br>prévus', null);
}

function banniere(texte, erreur) {
  const b = $('#banniere');
  b.className = 'on' + (erreur ? ' err' : '');
  b.innerHTML = (erreur ? '' : '<span class="spin"></span>') + texte;
}
function cacherBanniere() { $('#banniere').className = ''; }

// Sans ca, une erreur JavaScript laisse la page muette : l'utilisateur clique
// et rien ne se passe, sans le moindre indice.
window.addEventListener('error', e =>
  banniere('Erreur dans la page : ' + e.message, true));
window.addEventListener('unhandledrejection', e =>
  banniere('Erreur : ' + (e.reason && e.reason.message || e.reason), true));

let collections = [];

async function charger() {
  const rep = await fetch('/api/collections?rarity=' + $('#rarity').value)
    .then(x => x.json());
  collections = rep.collections || [];
  const req = collections.reduce((n, c) => n + c.requests, 0);
  const h = req / 10 / 60;
  $('#cout-balayage').textContent = collections.length
    ? `${collections.length} collections à coter, ~${req} requêtes CSFloat, ` +
      `soit ~${h < 1 ? Math.round(h * 60) + ' min' : h.toFixed(1) + ' h'}. ` +
      `Le quota interrompra peut-être la recherche : elle reprend toute seule.`
    : 'aucune collection dans cette rareté.';
}

// --- La carte d'un contrat --------------------------------------------------
// Un seul rendu pour tout : resultat d'une recherche ou plan repris de
// l'historique disent la meme chose, il n'y a aucune raison de les mettre en
// forme deux fois.

function carte(p, planId, archive) {
  const alertes = [];

  if (archive) alertes.push(`<div class="warn"><b>Plan archivé.</b> Valeurs
    figées au calcul : les annonces ont pu partir. Relancez avant d’acheter.</div>`);

  if (p.fragile) {
    alertes.push(`<div class="warn"><b>Contrat fragile.</b> Il ne tient qu’en
      arrivant premier : dès que quelques annonces sont prises il passe sous le
      point mort. Les annonces retenues sont les moins chères, donc les
      premières achetées par quiconque fait le même calcul.</div>`);
  }
  if ((p.illiquid_outcomes || []).length) {
    alertes.push(`<div class="warn"><b>Revente lente :</b>
      ${p.illiquid_outcomes.map(o => `${o.name} (${o.per_day} vente/jour)`).join(', ')}.
      Une sortie qui se vend rarement oblige à baisser son prix pour partir :
      autour de 18 % de décote, le gain disparaît.</div>`);
  }
  if ((p.rising_outcomes || []).length) {
    alertes.push(`<div class="warn"><b>Prix gonflé :</b>
      ${p.rising_outcomes.map(o => `${o.name} (+${Math.round(o.rise * 100)} % sur 3 jours)`).join(', ')}.
      Après une hausse de plus de 15 %, le prix a perdu 7 % en médiane dix jours
      plus tard — le temps d’un contrat.</div>`);
  }
  if (p.low_win_chance) {
    alertes.push(`<div class="warn"><b>Moins de 30 % de chances de gain.</b>
      Le gain moyen repose sur une issue rare : une série d'échecs est
      probable avant de la tirer. Ne le faire que répété, et avec une mise
      que vous acceptez de perdre.</div>`);
  }
  if (!p.all_profitable && p.worst_profit !== null &&
      p.worst_profit !== undefined) {
    alertes.push(`<div class="warn"><b>Le tirage peut vous faire perdre :</b>
      de <span class="neg">${p.worst_profit.toFixed(2)}</span> à
      <span class="pos">+${(p.best_profit || 0).toFixed(2)}</span> selon la
      sortie.</div>`);
  }

  // Les bonnes nouvelles ne prennent plus un bandeau : un bandeau se lit comme
  // une alerte, et trois bandeaux d'affilee ne se lisent plus du tout.
  const marques = [];
  if (p.all_profitable) {
    marques.push(`<span class="tag ok" title="Quel que soit le skin obtenu vous
      gagnez, entre +${(p.worst_profit || 0).toFixed(2)} et
      +${(p.best_profit || 0).toFixed(2)}. Seule une chute des prix peut vous
      faire perdre, pas le tirage.">toutes les sorties rentables</span>`);
  }
  if (p.valued_on_sales) {
    marques.push(`<span class="tag" title="${p.valued_on_sales} sortie(s) se
      sont vendues récemment moins cher que leur annonce la moins chère :
      elles sont valorisées au prix de ces ventes.">valorisé sur les ventes</span>`);
  }
  if (p.replis) {
    marques.push(`<span class="tag" title="${p.replis} sortie(s) sans prix
      Steam, valorisées sur CSFloat qui rend 17 à 37 % de moins. Le gain réel
      sera supérieur à l’affiché, jamais inférieur de ce fait.">estimation
      prudente</span>`);
  }

  return `<div class="card">
    <div class="tete">
      <div>
        <h2>${p.collection} <span class="tag">${p.rarity}</span></h2>
        <div class="muted">10 entrées ${p.rarity} → 1 sortie
          ${p.rarity_target}</div>
        <div class="marques">${marques.join(' ')}</div>
      </div>
      <div style="text-align:right">
        <div class="gros prof">${profTexte(p.profitability)}</div>
        ${jauge(p.profitability)}
        <div class="muted">100 % = point mort</div>
      </div>
    </div>
    <div class="chiffres">
      <span>coût <b>${p.cost.toFixed(2)}</b></span>
      <span>revente nette <b>${p.net.toFixed(2)}</b></span>
      <span>gain <b class="pos">+${p.profit.toFixed(2)}</b></span>
      <span>chances de gagner
        <b>${((p.win_probability || 0) * 100).toFixed(0)}%</b></span>
      ${p.withdrawable_profit !== null && p.withdrawable_profit !== undefined
        ? `<span title="Après ${((p.withdraw_fee || 0) * 100).toFixed(1)} % de
          frais de retrait CSFloat, mise réinvestie. En retirant tout :
          ${(p.withdrawable_all_out || 0).toFixed(2)}.">retirable
          <b>${p.withdrawable_profit >= 0 ? '+' : ''}${p.withdrawable_profit.toFixed(2)}</b></span>`
        : ''}
      ${p.repetitions ? `<span title="Nombre de contrats pour que l'avantage
        se distingue du hasard (95 %). Un seul contrat reste un tirage.">à
        répéter <b>~${p.repetitions}×</b></span>` : ''}
    </div>
    ${voies(p)}
    ${alertes.join('')}
    ${detailAnnonces(p)}
    ${detailPaniersSuivants(p)}
    ${detailOrdres(p)}
    ${detailOrdreCsfloat(p)}
    <details>
      <summary>Ce que le contrat peut sortir
        (${p.outcomes.length} issue${p.outcomes.length > 1 ? 's' : ''})</summary>
      <div class="scroll"><table>
        <thead><tr><th>Skin</th><th class="num">Probabilité</th>
          <th class="num">Float</th><th class="num">Revente nette</th></tr></thead>
        <tbody>${p.outcomes.map(o => `<tr><td>${o.name}</td>
          <td class="num">${(o.probability * 100).toFixed(1)}%</td>
          <td class="num">${o.float.toFixed(4)}</td>
          <td class="num">${o.net.toFixed(2)}</td></tr>`).join('')}</tbody>
      </table></div>
    </details>
    <div class="row" style="margin:12px 0 0">
      <button class="sm" data-follow="${planId}">Suivre ce contrat</button>
    </div>
  </div>`;
}

// Les DEUX voies d'approvisionnement dans UN tableau. Il y en avait deux qui se
// recouvraient : `comparatif` (CSFloat / sans arriver premier / Steam) et
// `deuxVoies` (CSFloat / ordre Steam). Quatre lignes de prix a lire pour une
// seule question -- ou acheter, et ce que ca coute.
//
// Ce qui tranche n'est pas le prix mais le FLOAT : un ordre d'achat porte sur
// une usure, pas sur une qualite. Si les sorties changent de palier quand le
// float est subi, la voie Steam est simplement fermee.
function voies(p) {
  const achat = p.buy_market || 'CSFloat';
  const revente = p.sell_market || 'Steam';
  const lignes = [];

  lignes.push(`<tr><td><b>${achat}</b>, ces 10 annonces</td>
    <td class="num">${p.cost.toFixed(2)}</td>
    <td class="num prof">${profTexte(p.profitability)}</td>
    <td class="muted libre">float choisi, disponible tout de suite ·
      <b>verrou 7 jours</b> · ${(p.next_baskets || []).length
        ? `<b>${p.next_baskets.length} panier(s) de plus</b> faisables
           maintenant, détail ci-dessous`
        : 'aucun autre panier rentable dans les annonces lues'}</td></tr>`);

  // Achat et revente sur le meme marche : les voies Steam (ordre, prix
  // affiche) ne servent pas la strategie, et leurs prix ne sont plus cotes.
  // Reste l'ordre CSFloat, dont le prix utile se deduit de l'EV seule.
  if (revente === achat) {
    const plafond = p.net / 10;
    lignes.push(`<tr><td><b>Ordre d’achat ${achat}</b>, filtre de float</td>
      <td class="num">${p.net.toFixed(2)}</td>
      <td class="num">point mort</td>
      <td class="muted libre">au plus <b>${plafond.toFixed(2)}</b> par entrée,
        au-delà le contrat ne rapporte plus · ${p.csfloat_order
          ? 'réglages du filtre ci-dessous' : 'filtre de float à régler pour '
            + 'garder la sortie au même palier'} · répétable, 10 exemplaires en
        ≈ 3,5 jours sur un filtre large (test réel, octobre 2026)</td></tr>`);
  } else if (p.float_subi_ok === false) {
    lignes.push(`<tr><td><b>Ordre d’achat ${revente}</b></td>
      <td class="num neg">impossible</td><td class="num">—</td>
      <td class="muted libre">le float est subi et les sorties changeraient de
        palier : ce contrat exige de choisir les floats</td></tr>`);
  } else if (p.order_budget === null || p.order_budget === undefined) {
    lignes.push(`<tr><td><b>Ordre d’achat ${revente}</b></td>
      <td class="num">—</td><td class="num">—</td>
      <td class="muted libre">prix ${revente} indisponible</td></tr>`);
  } else {
    lignes.push(`<tr><td><b>Ordre d’achat ${revente}</b>
      ${p.order_discount === null || p.order_discount === undefined ? ''
        : `à −${Math.round(p.order_discount * 100)} %`}</td>
      <td class="num">${p.order_budget.toFixed(2)}</td>
      <td class="num prof">visé</td>
      <td class="muted libre">float <b>subi</b> · sans verrou ·
        <b>rarement servi</b> : un ordre à −32 % est resté 14 jours sans
        exécution (test réel, octobre 2026), Steam ne sert qu’à quelques
        centimes sous la plus basse annonce</td></tr>`);
  }

  // Le meme panier "au prix affiche" du marche de revente n'a de sens que si
  // ce marche differe de celui d'achat.
  if (revente !== achat && (p.cost_alt === null || p.cost_alt === undefined)) {
    lignes.push(`<tr><td>${revente} au prix affiché</td>
      <td class="num">—</td><td class="num">—</td>
      <td class="muted libre">un prix manquait</td></tr>`);
  } else if (revente !== achat) {
    const ecart = (p.cost_alt - p.cost) / p.cost;
    const profAlt = p.profitability_alt || 0;
    const tient = profAlt >= SEUIL_PROFITABLE;
    lignes.push(`<tr><td>${revente} au prix affiché</td>
      <td class="num">${p.cost_alt.toFixed(2)}
        <span class="muted">${ecart >= 0 ? '+' : ''}${Math.round(ecart * 100)} %</span></td>
      <td class="num ${tient ? 'prof' : 'neg'}">${profTexte(profAlt)}</td>
      <td class="muted libre">${tient ? 'sans verrou, mais float subi'
        : 'sous le point mort — l’écart entre les deux marchés EST la marge'}</td>
      </tr>`);
  }

  return `<div class="etape">Comment acheter les 10 entrées</div>
    <div class="scroll"><table>
      <thead><tr><th>voie</th><th class="num">coût des 10</th>
        <th class="num">profitabilité</th><th>ce que ça implique</th></tr></thead>
      <tbody>${lignes.join('')}</tbody>
    </table></div>`;
}

// Les annonces precises. Repliees : ce sont dix lignes qui n'ont d'interet
// qu'au moment d'acheter, et elles repoussaient tout le reste hors de l'ecran.
function detailAnnonces(p) {
  const achat = p.buy_market || 'CSFloat';
  return `<details>
    <summary>Acheter maintenant sur ${achat} — les 10 annonces
      (${p.cost.toFixed(2)})</summary>
    <p class="muted">${(p.sell_market || 'Steam') === achat ? ''
      : `Prix ${achat}, pas ${p.sell_market || 'Steam'}. `}Ces
    annonces sont <b>uniques et périssables</b> : n’en remplacez aucune par un
    exemplaire moins cher, le float de chacune décide de l’usure en sortie.
    Achetez les dix d’un coup — le verrou de 7 jours part à la réception de
    chaque objet.</p>
    <div class="scroll"><table>
      <thead><tr><th>Objet</th><th class="num">Float</th>
        <th class="num">Prix</th><th></th></tr></thead>
      <tbody>${p.inputs.map(i => `<tr>
        <td>${i.name}</td>
        <td class="num">${i.float.toFixed(4)}</td>
        <td class="num">${i.price.toFixed(2)}</td>
        <td>${i.url ? `<a class="buy" href="${i.url}" target="_blank">Acheter</a>`
          : '<span class="muted">annonce non identifiée</span>'}</td></tr>`).join('')}
      </tbody>
    </table></div>
    ${boutonOnglets(p.inputs.map(i => i.url))}
    <p class="muted">Float moyen ${p.avg_float.toFixed(4)} sur
    ${p.listings_examined} annonces examinées.</p>
  </details>`;
}

// Les paniers n. 2, 3... composes avec les annonces que le n. 1 laisse, sous
// la meme contrainte de float. Les acheter le meme jour fait tomber tous les
// verrous de 7 jours ensemble : plusieurs contrats pour un seul cycle.
function detailPaniersSuivants(p) {
  const paniers = p.next_baskets || [];
  if (!paniers.length) return '';
  const achat = p.buy_market || 'CSFloat';
  const lignes = paniers.map((b, i) => `<details>
    <summary>Panier n° ${i + 2} — ${b.cost.toFixed(2)} ·
      ${profTexte(b.profitability)}</summary>
    <div class="scroll"><table>
      <thead><tr><th>Objet</th><th class="num">Float</th>
        <th class="num">Prix</th><th></th></tr></thead>
      <tbody>${b.inputs.map(x => `<tr>
        <td>${x.name}</td>
        <td class="num">${x.float.toFixed(4)}</td>
        <td class="num">${x.price.toFixed(2)}</td>
        <td>${x.url ? `<a class="buy" href="${x.url}" target="_blank">Acheter</a>`
          : '<span class="muted">annonce non identifiée</span>'}</td></tr>`).join('')}
      </tbody>
    </table></div>
    ${boutonOnglets(b.inputs.map(x => x.url))}
  </details>`).join('');
  return `<div class="etape">Répéter maintenant : ${paniers.length} panier(s) de
      plus sur ${achat}</div>
    <p class="muted">Composés avec les annonces que le panier n° 1 laisse, sous
    la même contrainte de float : mêmes sorties, autre coût. Achetés le même
    jour, leurs verrous de 7 jours tombent ensemble. Les annonces lues sont
    limitées par objet : le carnet peut en contenir plus, jamais moins.</p>
    ${lignes}`;
}

// L'API CSFloat n'a pas de panier : on ouvre chaque annonce dans un onglet, et
// il reste a confirmer l'achat sur chacune. Rien n'est achete sans un clic.
function boutonOnglets(urls) {
  const liens = urls.filter(Boolean);
  if (liens.length < 2) return '';
  return `<button class="sm" data-onglets="${liens.join(' ')}">Ouvrir les
    ${liens.length} annonces</button>`;
}

// Un navigateur n'autorise qu'une fenetre par clic tant que la page n'a pas
// ses pop-up debloquees : on compte les refus pour le dire, sans quoi seule la
// premiere annonce s'ouvrirait en silence. Pas de 'noopener' dans
// window.open : il fait renvoyer null meme quand l'onglet s'ouvre.
function ouvrirOnglets(urls) {
  let bloques = 0;
  for (const u of urls) {
    const w = window.open(u, '_blank');
    if (w) w.opener = null; else bloques++;
  }
  return bloques;
}

// Les ordres a placer, objet par objet. C'etait un ONGLET separe qui refaisait
// tout le calcul : un panier d'annonces ne se repete pas, un ordre si, donc les
// deux voies doivent se lire au meme endroit -- sur le contrat.
function detailOrdres(p) {
  if (!p.order_lines || !p.order_lines.length) return '';
  // Si le float subi ferait changer les sorties de palier, cette voie est
  // fermee -- et le tableau ci-dessus le dit. Proposer quand meme les prix
  // d'ordre contredirait la ligne juste au-dessus.
  if (p.float_subi_ok === false) return '';
  const revente = p.sell_market || 'Steam';
  // `order_floor` vient du serveur ; le 0.03 de repli ne sert qu'aux plans
  // enregistres avant que le payload ne le porte.
  const bloques = p.order_lines.filter(l => l.below_floor).length;
  return `<details>
    <summary>Placer des ordres sur ${revente} — les 10 prix
      (${(p.order_budget || 0).toFixed(2)})</summary>
    <p class="muted">Le <b>float sera tiré au hasard</b> dans le palier : un
    ordre porte sur une usure, pas sur une qualité. C’est le prix qu’on choisit.
    En échange, l’ordre se pose une fois, se remplit seul, et les objets sont
    échangeables tout de suite.</p>
    <div class="scroll"><table>
      <thead><tr><th>Objet</th><th class="num">Qté</th>
        <th class="num">Prix ${revente}</th><th class="num">Ordre à placer</th>
        </tr></thead>
      <tbody>${p.order_lines.map(l => `<tr>
        <td>${l.name}${l.below_floor
          ? ' <span class="tag">sous le plancher</span>' : ''}</td>
        <td class="num">${l.quantity}</td>
        <td class="num">${l.market_price.toFixed(2)}</td>
        <td class="num prof">${l.order_price.toFixed(2)}</td></tr>`).join('')}
      </tbody>
    </table></div>
    ${bloques ? `<p class="muted"><b>${bloques} ligne(s) sous le plancher de
      ${(p.order_floor ?? 0.03).toFixed(2).replace('.', ',')} de ${revente}</b> : aucun rabais ne peut les sauver, l’ordre ne
      serait jamais servi.</p>` : ''}
  </details>`;
}

// Les reglages d'un ordre CSFloat, prets a recopier. Le plafond de float de
// chaque skin a ete calcule a la main pour le premier test ; un plafond
// normalise commun garde la sortie au palier quelle que soit l'entree recue.
function detailOrdreCsfloat(p) {
  const o = p.csfloat_order;
  if (!o || !(o.skins || []).length) return '';
  return `<details>
    <summary>Poser un ordre sur CSFloat — ${o.skins.length} skin(s), au plus
      ${o.max_price.toFixed(2)} l’unité</summary>
    <p class="muted">Onglet <b>Advanced</b>, une règle par skin, reliées en
    <b>OU</b> : tous donnent la même chance à chaque sortie, et un filtre large
    se remplit plus vite — 10/10 en 84 h sur un filtre large, cinq fois plus
    lent sur un filtre étroit (test réel, octobre 2026). Un float plus bas que
    le plafond ne gêne jamais.</p>
    <div class="scroll"><table>
      <thead><tr><th>Skin</th><th class="num">Float min</th>
        <th class="num">Float max</th><th>Usures couvertes</th></tr></thead>
      <tbody>${o.skins.map(s => `<tr><td>${s.name}</td>
        <td class="num">${s.float_min.toFixed(4)}</td>
        <td class="num prof">${s.float_max.toFixed(4)}</td>
        <td>${s.wears.join(', ')}</td></tr>`).join('')}</tbody>
    </table></div>
    <p class="muted">Prix maximal <b>${o.max_price.toFixed(2)}</b> par entrée
    pour viser +${Math.round(o.target_roi * 100)} %,
    <b>${o.breakeven_price.toFixed(2)}</b> au point mort. Après une vente annulée
    par le vendeur, vérifier la quantité restante : CSFloat la décompte quand
    même.</p>
  </details>`;
}

// --- Ce que la nuit a trouve ------------------------------------------------
// Un balayage complet dure plus d'une heure. Le refaire parce qu'on ouvre la
// page ferait attendre devant un travail deja fait : on lit donc d'abord le
// journal, et le bouton ne sert qu'a rafraichir volontairement.

function ageTexte(ts) {
  const h = (Date.now() / 1000 - ts) / 3600;
  if (h < 1) return Math.round(h * 60) + ' min';
  if (h < 48) return Math.round(h) + ' h';
  return Math.round(h / 24) + ' j';
}

async function dernierBalayage() {
  // Pendant un balayage, c'est lui qu'on affiche : montrer la nuit derniere
  // serait aussitot recouvert par le sondage, ou le recouvrirait.
  resultatsDessines = null;
  if (sondageBatch) {
    if (dernierBatch) await dessinerBatch(dernierBatch);
    return;
  }
  const r = $('#rarity').value;
  const d = await fetch('/api/latest?rarity=' + r).then(x => x.json());
  if (d.error) return;
  // Au chargement, le suivi d'un balayage en cours a pu demarrer pendant
  // cette requete : sa liste ne doit pas etre ecrasee par celle de la nuit.
  if (sondageBatch) return;
  const plans = d.plans || [];
  $('#stats-calcul').innerHTML = statsCalcul(plans, null);
  $('#nb-calcul').textContent = plans.length || '';

  if (!plans.length) {
    $('#avancement').innerHTML = `<div class="card">
      <b>Rien de rentable au dernier balayage.</b>
      <p class="muted">Le balayage de nuit n’a retenu aucun contrat au-dessus
      du point mort dans cette rareté, ou n’a pas encore tourné. Lancer une
      recherche maintenant prend plus d’une heure — mieux vaut la laisser se
      faire cette nuit.</p></div>`;
    return;
  }

  // Le detail d'achat vient du journal, pas d'un nouveau calcul.
  const plansComplets = await Promise.all(plans.map(p => chargerPlan(p.plan_id)));
  if (sondageBatch) return;
  const age =Math.min(...plans.map(p => Date.now() / 1000 - p.created_at));

  $('#avancement').innerHTML = `<div class="card">
    <b>${plans.length} contrat(s) rentable(s) au dernier balayage</b>
    <p class="muted">Calculé il y a ${ageTexte(Date.now() / 1000 - age)} ·
    montants en ${d.currency} · sur annonces réelles.
    ${age > 24 * 3600 ? '<b>Prix de plus de 24 h : recotez avant d’acheter.</b>'
      : 'Prix récents.'}</p></div>`;
  $('#resultats').innerHTML = plans
    .map((p, i) => carte(plansComplets[i], p.plan_id, age > 24 * 3600)).join('');
}

// --- La recherche -----------------------------------------------------------

let sondageBatch = null, dernierBatch = null;
// Le sondage d'un balayage tourne toutes les 5 s et redessinait la zone des
// resultats a chaque fois : un plan ouvert par "Voir le plan" disparaissait,
// et un detail deplie se refermait. `vuePlan` lui interdit d'y toucher tant
// qu'un plan est affiche ; `resultatsDessines` evite de redessiner une liste
// qui n'a pas change.
let vuePlan = false, resultatsDessines = null;

// Les <details> deplies de chaque plan, pour les rouvrir apres un redessin.
function detailsOuverts() {
  const ouverts = {};
  document.querySelectorAll('#resultats [data-plan-id]').forEach(el => {
    ouverts[el.dataset.planId] = [...el.querySelectorAll('details')].map(d => d.open);
  });
  return ouverts;
}
function restaurerDetails(ouverts) {
  document.querySelectorAll('#resultats [data-plan-id]').forEach(el => {
    const etats = ouverts[el.dataset.planId] || [];
    el.querySelectorAll('details').forEach((d, i) => { if (etats[i]) d.open = true; });
  });
}

// La vue d'un plan s'ouvre depuis la liste des contrats, dans un AUTRE onglet :
// sans retour explicite, revenir a la liste demandait de retrouver l'onglet et
// la ligne a la main. On memorise donc ou l'on etait.
let positionListe = 0;
let chargementContrats = Promise.resolve();

function boutonRetour() {
  return `<button class="ghost retour" data-retour="1">← Retour à mes
    contrats</button>`;
}
// Un plan enregistre ne change plus : le relire a chaque sondage serait du
// trafic pur.
const plansCharges = {};

async function chargerPlan(id) {
  if (!plansCharges[id]) {
    const r = await fetch('/api/plan/' + id).then(x => x.json());
    if (r.error) throw new Error(r.error);
    plansCharges[id] = r.plan;
  }
  return plansCharges[id];
}

$('#chercher').addEventListener('click', async () => {
  const req = collections.reduce((n, c) => n + c.requests, 0);
  // Les sauts de ligne sont ecrits en clair : un antislash dans ce fichier
  // serait interprete par Python avant d'atteindre le navigateur.
  const avert = `Coter ${collections.length} collections ?

Environ ${req} requêtes CSFloat, soit un long moment. Laissez le terminal
ouvert : la recherche reprend toute seule si le quota s’épuise, et la page
peut être rechargée sans l’arrêter.`;
  if (!confirm(avert)) return;

  $('#chercher').disabled = true;
  vuePlan = false;
  resultatsDessines = null;
  $('#resultats').innerHTML = '';
  const r = await fetch('/api/batch', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rarity: $('#rarity').value})}).then(x => x.json());
  if (r.error) { banniere(r.error, true); $('#chercher').disabled = false; return; }
  // Le serveur n'en lance jamais deux : il rend celui qui tourne deja.
  if (r.already_running) {
    alert(`Un balayage ${r.rarity} tourne déjà : aucun second n’a été lancé, ` +
      `deux en même temps épuiseraient le quota CSFloat. Le suivi reprend sur ` +
      `celui en cours.`);
  }
  suivre(r.batch);
});

// Un seul point d'entree pour suivre un balayage : apres un lancement, ou au
// chargement de la page quand le serveur en a un en cours -- il vit dans le
// serveur, recharger la page ne l'arrete pas.
function suivre(id) {
  clearInterval(sondageBatch);
  $('#chercher').disabled = true;
  sondageBatch = setInterval(() => suivreBatch(id), 5000);
  suivreBatch(id);
}
function arreterSuivi() {
  clearInterval(sondageBatch);
  sondageBatch = null;
  $('#chercher').disabled = false;
}

async function suivreBatch(id) {
  const b = await fetch('/api/batch/' + id).then(x => x.json());
  if (b.error) { arreterSuivi(); return; }

  const fini = b.state === 'finished' || b.state === 'stopped';
  if (fini) {
    arreterSuivi();
    cacherBanniere();
  } else {
    banniere(`Recherche ${Math.round(b.progress * 100)}% — ` +
      `${b.results.length} rentable(s) trouvé(s), ${b.remaining} collections ` +
      `restantes` + (b.state === 'paused'
        ? ` — quota épuisé, reprise dans ${b.resume_in}s` : ''));
  }
  dernierBatch = b;
  await dessinerBatch(b);
}

async function dessinerBatch(b) {
  const pct = Math.round(b.progress * 100);
  const fini = b.state === 'finished' || b.state === 'stopped';
  $('#stats-calcul').innerHTML = statsCalcul(b.results, fini ? null : b.progress);
  $('#nb-calcul').textContent = b.results.length || '';
  if (vuePlan) return;

  $('#avancement').innerHTML = `<div class="card">
    <div class="row" style="justify-content:space-between;margin:0">
      <b>${fini ? 'Recherche terminée' : 'Recherche en cours'} —
        ${b.computed} collections cotées sur ${b.total}</b>
      ${fini ? '' : `<button class="ghost sm" data-stop="${b.id}">Arrêter</button>`}
    </div>
    <div class="bar"><i style="width:${pct}%"></i></div>
    <p class="muted">${b.results.length} rentable(s), ${b.rejected} écarté(s)
      sous le point mort, ${b.failed.length} sans assez d’annonces &middot;
      ${Math.round(b.elapsed / 60)} min écoulées &middot; montants en
      ${b.currency}</p>
    ${b.reused ? `<p class="muted">${b.reused} collection(s) calculée(s) il y
      a moins de 6 h, reprises telles quelles au lieu d’être recotées.</p>` : ''}
  </div>`;

  const cle = b.results.map(x => x.plan_id).join(',') + (fini ? '|fini' : '');
  if (cle === resultatsDessines) return;
  resultatsDessines = cle;

  if (!b.results.length) {
    $('#resultats').innerHTML = fini
      ? `<div class="card"><b>Aucun trade-up rentable dans cette rareté.</b>
         <p class="muted">${b.computed} collections cotées, aucune ne rend plus
         qu’elle ne coûte aux prix du moment. Ce n’est pas une panne, c’est le
         résultat. Essayez une autre rareté, ou relancez plus tard — les prix
         bougent, la réponse aussi.</p></div>`
      : '';
    return;
  }

  // Les plans arrivent au fil de l'eau : on charge le detail de chacun avant
  // d'afficher, pour qu'une carte ne s'ouvre jamais sans sa liste d'achat.
  const plans = await Promise.all(b.results.map(x => chargerPlan(x.plan_id)));
  // Un plan a pu etre ouvert pendant le chargement.
  if (vuePlan) { resultatsDessines = null; return; }
  const ouverts = detailsOuverts();
  $('#resultats').innerHTML = b.results
    .map((x, i) => `<div data-plan-id="${x.plan_id}">` +
      carte(plans[i], x.plan_id, false) + '</div>').join('');
  restaurerDetails(ouverts);
}

document.addEventListener('click', async e => {
  const st = e.target.closest('[data-stop]');
  if (st) {
    await fetch('/api/batch/stop', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({batch: st.dataset.stop})});
    suivreBatch(st.dataset.stop);
  }
});

document.querySelectorAll('.tab').forEach(t => t.onclick = () => {
  document.querySelectorAll('.tab').forEach(x => x.classList.toggle('on', x === t));
  document.querySelectorAll('.pane').forEach(p =>
    p.classList.toggle('on', p.id === 'pane-' + t.dataset.pane));
  // Les plans calcules et les contrats suivis sont deux vues du meme objet
  // et partagent desormais un onglet : un seul clic charge les deux.
  if (t.dataset.pane === 'contrats') {
    chargementContrats = Promise.all([contrats(), histo()]);
  }
  if (t.dataset.pane === 'inventaire') invApercu(false);
});

// --- Classement partage -----------------------------------------------------
// Les memes criteres que `scan --rank`, appliques cote client : reclasser une
// liste deja calculee ne doit rien recouter en requetes CSFloat.
//
// Chaque critere renvoie un tableau compare terme a terme, ce qui exprime
// "probabilite d'abord, gain ensuite" sans nombre magique. Tous se departagent
// par le gain : a egalite, mieux vaut gagner plus.

const CRITERES = {
  risk_adjusted: p => [p.gain / Math.max(p.stdev || 0.01, 0.01), p.gain],
  ev: p => [p.gain, p.win],
  roi: p => [p.roi, p.gain],
  safety: p => [p.win, p.gain],
};

function trier(liste, critere, lire) {
  const cle = CRITERES[critere] || CRITERES.risk_adjusted;
  return liste.slice().sort((a, b) => {
    const x = cle(lire(a)), y = cle(lire(b));
    for (let i = 0; i < x.length; i++) {
      if (y[i] !== x[i]) return y[i] - x[i];
    }
    return 0;
  });
}

const dt = ts => new Date(ts * 1000).toLocaleString('fr-FR',
  {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});

async function histo() {
  const d = await fetch('/api/history').then(x => x.json());
  const l = d.plans || [];
  $('#histo').innerHTML = l.length ? l.map(p => `<tr>
    <td>${dt(p.created_at)}</td>
    <td>${p.collection}${p.rarity ? ` <span class="tag">${p.rarity}</span>` : ''}</td>
    <td class="num">${p.cost.toFixed(2)}</td>
    <td class="num ${p.profit >= 0 ? 'pos' : 'neg'}">${p.profit >= 0 ? '+' : ''}${p.profit.toFixed(2)}</td>
    <td class="num">${(p.roi * 100).toFixed(1)}%</td>
    <td class="num">${p.followed || '-'}</td>
    <td><button class="ghost sm" data-voir="${p.id}">Voir</button>
        <button class="sm" data-follow="${p.id}">Suivre</button></td></tr>`).join('')
    : '<tr><td colspan="7" class="muted">aucun plan calculé pour le moment</td></tr>';
}

// --- Contrats suivis, en colonnes -------------------------------------------
// Un contrat avance de gauche a droite : on achete, on attend la fin du verrou
// de 7 jours, on execute. La colonne dit ou il en est sans lire la carte.

const COLONNES = [
  ['afaire', 'À acheter'], ['achat', 'Achats en cours'],
  ['verrou', 'Verrou 7 jours'], ['pret', 'Exécutables'], ['fini', 'Terminés'],
];

function colonneDe(c) {
  if (c.status === 'realise' || c.status === 'abandonne') return 'fini';
  if (c.craftable) return 'pret';
  if (c.complete) return 'verrou';
  return c.purchased > 0 ? 'achat' : 'afaire';
}

const ICONE_DATE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
  'stroke-width="2"><rect x="3" y="5" width="18" height="16" rx="2"/>' +
  '<path d="M3 10h18M8 3v4M16 3v4"/></svg>';
const ICONE_PANIER = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
  'stroke-width="2"><path d="M3 4h2l2.5 11h11L21 8H6.5"/>' +
  '<circle cx="9" cy="19" r="1.5"/><circle cx="18" cy="19" r="1.5"/></svg>';

async function contrats() {
  const tous = $('#tous').checked;
  const d = await fetch('/api/contracts' + (tous ? '?all=1' : ''))
    .then(x => x.json());
  const l = d.contracts || [];
  contratsCharges = l;
  $('#stats-contrats').innerHTML = statsContrats(l);
  $('#nb-contrats').textContent = l.filter(c => colonneDe(c) !== 'fini').length || '';
  if (!l.length) {
    $('#contrats').innerHTML = '<div class="card muted">Aucun contrat suivi. ' +
      'Cliquez Suivre sur un plan calculé, plus bas.</div>';
    return;
  }
  $('#contrats').innerHTML = COLONNES
    .filter(([cle]) => cle !== 'fini' || tous)
    .map(([cle, titre]) => {
      const ici = l.filter(c => colonneDe(c) === cle);
      return `<div class="colonne">
        <div class="colonne-tete"><h2>${titre}</h2>
          <span class="nb">${ici.length}</span></div>
        ${ici.length ? ici.map(carteContrat).join('')
          : '<div class="colonne-vide">aucun contrat</div>'}</div>`;
    }).join('');
}

// La vignette resume, la modale detaille. La liste des objets et les actions
// vivaient dans un <details> de la vignette : dix lignes de tableau dans une
// colonne de 250 px, qui defilaient de cote.

let contratsCharges = [];
let contratOuvert = null;

function quandContrat(c) {
  if (colonneDe(c) === 'fini') return c.status === 'realise' ? 'réalisé' : 'abandonné';
  if (c.craftable) return 'exécutable maintenant';
  if (c.craftable_at) return 'exécutable le ' + dt(c.craftable_at);
  return 'créé le ' + dt(c.created_at);
}

// Le float d'un contrat suivi se juge sur les paliers de SORTIE, a partir de
// la moyenne NORMALISEE des dix entrees, calculee par le serveur. La version
// precedente comparait la moyenne des floats affiches des seuls objets achetes
// a celle des dix du plan : la regle meme qui a fait rater le contrat Bank.
function deriveContrat(c) {
  const f = c.float_state;
  if (!f) return '';
  const changees = f.changed_outcomes || [];
  if (changees.length) {
    return '<div class="warn"><b>Une sortie change de palier :</b> ' +
      changees.map(o => o.name + ' passerait en ' + o.now).join(', ') +
      '. Le gain prévu ne tient plus ; cherchez un remplaçant pour les ' +
      'entrées encore à acheter.</div>';
  }
  if (Math.abs(f.drift) < 1e-5) return '';
  return '<div class="' + (f.tight ? 'warn' : 'muted') + '">Moyenne normalisée ' +
    'des 10 : <b>' + f.avg_normalized.toFixed(4) + '</b> (prévu ' +
    f.planned_avg_normalized.toFixed(4) + ', écart ' + (f.drift >= 0 ? '+' : '') +
    f.drift.toFixed(4) + ') · marge avant une frontière ' + f.tolerance.toFixed(4) +
    (f.tight ? ' &mdash; la moindre entrée plus haute ou plus basse fera ' +
      'changer une sortie de palier.' : ', les sorties gardent leur palier.') +
    '</div>';
}

function carteContrat(c) {
  const gain = c.planned_profit || 0;
  return `<div class="mini${colonneDe(c) === 'pret' ? ' fort' : ''}"
      data-ouvrir="${c.id}" role="button" tabindex="0"
      title="Ouvrir le contrat">
    <h3>${c.collection}</h3>
    <div class="muted">${c.rarity ? c.rarity + ' · ' : ''}dépensé
      ${c.spent.toFixed(2)} sur ${c.planned_cost.toFixed(2)} prévus · gain prévu
      ${gain >= 0 ? '+' : ''}${gain.toFixed(2)}</div>
    ${deriveContrat(c)}
    <div class="puces">
      <span class="puce">${ICONE_DATE}${quandContrat(c)}</span>
      <span class="puce" title="entrées achetées">${ICONE_PANIER}${c.purchased}/10</span>
    </div></div>`;
}

function detailContrat(c) {
  const col = colonneDe(c);
  const lignes = c.items.map(i => {
    const verrou = i.purchased
      ? (i.locked ? 'jusqu&rsquo;au ' + dt(i.tradable_at) : 'libre')
      : '<span class="muted">non acheté</span>';
    const actions = i.purchased
      ? '<button class="ghost sm" data-item="' + i.id + '" data-act="annuler">Annuler l’achat</button>'
      : (i.url ? '<a class="buy" href="' + i.url + '" target="_blank">Acheter</a> ' : '') +
        '<button class="sm" data-item="' + i.id + '" data-act="acheter">Acheté</button> ' +
        '<button class="ghost sm" data-remp="' + i.id + '" title="Annonce partie ou ' +
        'vendeur qui annule : chercher une annonce qui garde chaque sortie à son ' +
        'palier">Remplaçant</button>';
    return '<tr class="' + (i.purchased ? 'done' : '') + '"><td>' + i.name +
      (i.from_plan ? '' : ' <span class="tag">substitut</span>') +
      '</td><td class="num">' + i.float.toFixed(4) +
      '</td><td class="num">' + i.price.toFixed(2) +
      '</td><td>' + verrou + '</td><td>' + actions + '</td></tr>';
  }).join('');

  const gain = c.planned_profit || 0;
  const titre = COLONNES.find(([cle]) => cle === col)[1];
  // Un contrat termine n'a plus a etre marque realise ou abandonne.
  const statuts = col === 'fini' ? '' : `
      <button class="ghost" data-ct="${c.id}" data-status="realise">Marquer réalisé</button>
      <button class="ghost" data-ct="${c.id}" data-status="abandonne">Abandonner</button>`;
  return `<div class="modale-corps">
    <div class="tete">
      <div>
        <h2>${c.collection} ${c.rarity ? `<span class="tag">${c.rarity}</span>` : ''}</h2>
        <div class="muted">${titre} · ${quandContrat(c)} · créé le ${dt(c.created_at)}</div>
      </div>
    </div>
    <div class="chiffres">
      <span>dépensé <b>${c.spent.toFixed(2)}</b></span>
      <span>coût prévu <b>${c.planned_cost.toFixed(2)}</b></span>
      <span>gain prévu <b class="${gain >= 0 ? 'pos' : 'neg'}">${gain >= 0 ? '+' : ''}${gain.toFixed(2)}</b></span>
      <span>entrées achetées <b>${c.purchased}/10</b></span>
    </div>
    <div class="bar"><i style="width:${Math.min(100, c.purchased * 10)}%"></i></div>
    ${deriveContrat(c)}
    <div class="etape">Les 10 entrées</div>
    <div class="scroll"><table><thead><tr><th>Objet</th>
      <th class="num">Float</th><th class="num">Prix</th><th>Verrou</th><th></th>
      </tr></thead><tbody>${lignes}</tbody></table></div>
    <div id="remplacants"></div>
    ${boutonOnglets(c.items.filter(i => !i.purchased).map(i => i.url))}
  </div>
  <div class="modale-pied">
    <div class="row" style="margin:0">
      ${statuts}
      ${c.plan_id ? `<button class="ghost" data-voir="${c.plan_id}">Voir le plan</button>` : ''}
      <button class="ghost danger" data-ct="${c.id}" data-del="1">Supprimer</button>
    </div>
    <button class="ghost neutre" data-fermer="1" autofocus>Annuler</button>
  </div>`;
}

// Les annonces qui remplacent une entree perdue. Les neuf autres floats sont
// fixes : un substitut choisi a l'oeil peut faire changer une sortie de
// palier et rendre perdant un contrat sur. Le serveur ne propose que celles
// qui gardent chaque sortie a son palier, la moins chere d'abord.
function attr(texte) {
  return String(texte).replace(/&/g, '&amp;').replace(/"/g, '&quot;');
}

function propositionsRemplacant(r, itemId) {
  const plage = r.normalized_range;
  const entete = `<div class="etape">Remplaçant de ${r.item}</div>
    ${plage ? `<p class="muted">Float normalisé admis : ${plage[0].toFixed(3)}
    à ${plage[1].toFixed(3)} · ${r.requests} requête(s) CSFloat.</p>` : ''}`;
  if (!(r.proposals || []).length) {
    return entete + `<p class="neg">Aucune annonce ne convient :
      ${r.reason || 'rien dans la plage admise'}.</p>`;
  }
  const lignes = r.proposals.map(p => `<tr>
    <td>${p.name}</td>
    <td class="num">${p.float.toFixed(4)}</td>
    <td class="num">${p.price.toFixed(2)}
      <span class="muted">${p.price_change >= 0 ? '+' : ''}${p.price_change.toFixed(2)}</span></td>
    <td class="num">${p.cost.toFixed(2)}</td>
    <td class="num ${p.all_profitable ? 'pos' : 'neg'}">${p.worst_profit >= 0 ? '+' : ''}${p.worst_profit.toFixed(2)}</td>
    <td class="num">${p.tolerance.toFixed(4)}</td>
    <td>${p.url ? `<a class="buy" href="${p.url}" target="_blank">Acheter</a> ` : ''}
      <button class="sm" data-item="${itemId}" data-act="remplacer"
        data-name="${attr(p.name)}" data-float="${p.float}" data-price="${p.price}"
        data-listing="${attr(p.listing_id || '')}">Achetée</button></td></tr>`).join('');
  return entete + `<div class="scroll"><table><thead><tr><th>Annonce</th>
      <th class="num">Float</th><th class="num">Prix</th>
      <th class="num">Coût des 10</th><th class="num">Pire cas</th>
      <th class="num" title="Marge de la moyenne normalisée avant une frontière :
ce que les entrées encore à acheter peuvent dériver">Tolérance</th><th></th>
    </tr></thead><tbody>${lignes}</tbody></table></div>
    <p class="muted">Achetez l’annonce sur CSFloat, puis cliquez « Achetée » :
    elle prend la place de l’entrée perdue dans le contrat.</p>`;
}

function ouvrirContrat(id) {
  const c = contratsCharges.find(x => x.id === id);
  if (!c) return;
  contratOuvert = id;
  $('#modale').innerHTML = detailContrat(c);
  if (!$('#modale').open) $('#modale').showModal();
}

function fermerModale() {
  contratOuvert = null;
  if ($('#modale').open) $('#modale').close();
}

// Apres une action, la modale reste ouverte sur le contrat a jour -- sauf s'il
// a quitte la liste (supprime, ou termine alors que les termines sont caches).
function rafraichirModale() {
  if (!contratOuvert) return;
  if (contratsCharges.some(x => x.id === contratOuvert)) ouvrirContrat(contratOuvert);
  else fermerModale();
}

document.addEventListener('click', async e => {
  const v = e.target.closest('[data-voir]');
  if (v) {
    const r = await fetch('/api/plan/' + v.dataset.voir).then(x => x.json());
    if (r.error) { banniere(r.error, true); return; }
    fermerModale();
    positionListe = window.scrollY;
    document.querySelector('.tab[data-pane="calcul"]').click();
    vuePlan = true;
    $('#avancement').innerHTML = boutonRetour();
    $('#resultats').innerHTML = carte(r.plan, v.dataset.voir, true);
    // Le bouton est AU-DESSUS de la carte : viser la carte le cacherait.
    $('#avancement').scrollIntoView({behavior: 'smooth', block: 'start'});
    return;
  }
  if (e.target.closest('[data-retour]')) {
    // La vue d'un plan avait pris la place des resultats du jour : on les
    // remet, sans quoi l'onglet Calculer resterait fige sur ce plan.
    vuePlan = false;
    resultatsDessines = null;
    $('#avancement').innerHTML = '';
    $('#resultats').innerHTML = '';
    dernierBalayage();
    document.querySelector('.tab[data-pane="contrats"]').click();
    // La liste se recharge : restaurer la position avant qu'elle soit
    // redessinee retomberait sur une page trop courte.
    await chargementContrats;
    window.scrollTo(0, positionListe);
    return;
  }
  const f = e.target.closest('[data-follow]');
  if (f) {
    await fetch('/api/follow', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({plan: f.dataset.follow})});
    document.querySelector('.tab[data-pane="contrats"]').click();
    return;
  }
  const rp = e.target.closest('[data-remp]');
  if (rp) {
    banniere('Recherche d’un remplaçant : une requête CSFloat par usure lue, '
      + 'jusqu’à une minute.');
    const r = await fetch('/api/item', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({item: rp.dataset.remp, action: 'remplacant'})})
      .then(x => x.json());
    cacherBanniere();
    if (r.error) { banniere(r.error, true); return; }
    const zone = $('#remplacants');
    if (zone) {
      zone.innerHTML = propositionsRemplacant(r, rp.dataset.remp);
      zone.scrollIntoView({behavior: 'smooth', block: 'nearest'});
    }
    return;
  }
  const it = e.target.closest('[data-item]');
  if (it) {
    const corps = {item: it.dataset.item, action: it.dataset.act};
    if (it.dataset.act === 'remplacer') {
      corps.name = it.dataset.name;
      corps.float = it.dataset.float;
      corps.price = it.dataset.price;
      corps.listing_id = it.dataset.listing;
    }
    if (it.dataset.act === 'acheter') {
      const p = prompt('Prix réellement payé (vide = prix du plan)');
      if (p) corps.price = p;
      const fl = prompt('Float réel (vide = float du plan)');
      if (fl) corps.float = fl;
    }
    await fetch('/api/item', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(corps)});
    await contrats();
    rafraichirModale();
    return;
  }
  const ct = e.target.closest('[data-ct]');
  if (ct) {
    const corps = {contract: ct.dataset.ct};
    if (ct.dataset.del) {
      if (!confirm('Supprimer ce contrat et ses objets ?')) return;
      corps.delete = true;
    } else { corps.status = ct.dataset.status; }
    await fetch('/api/contract', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(corps)});
    await contrats();
    rafraichirModale();
    return;
  }
  const og = e.target.closest('[data-onglets]');
  if (og) {
    const bloques = ouvrirOnglets(og.dataset.onglets.split(' '));
    if (bloques) {
      banniere(bloques + ' annonce(s) bloquée(s) par le navigateur : autorisez les '
        + 'fenêtres pop-up pour cette page, puis recliquez.', true);
      setTimeout(cacherBanniere, 10000);
    }
    return;
  }
  const ouvrir = e.target.closest('[data-ouvrir]');
  if (ouvrir) { ouvrirContrat(ouvrir.dataset.ouvrir); return; }
  // Annuler, ou un clic sur le fond : l'evenement vise alors le <dialog>
  // lui-meme, pas son contenu.
  if (e.target.closest('[data-fermer]') || e.target === $('#modale')) {
    fermerModale();
  }
});

// Echap ferme le <dialog> sans passer par fermerModale() : sans cela, la
// prochaine action rouvrirait un contrat qu'on a quitte.
$('#modale').addEventListener('close', () => { contratOuvert = null; });

// Une vignette se prend au clavier comme a la souris.
document.addEventListener('keydown', e => {
  const ouvrir = e.target.closest && e.target.closest('[data-ouvrir]');
  if (ouvrir && (e.key === 'Enter' || e.key === ' ')) {
    e.preventDefault();
    ouvrirContrat(ouvrir.dataset.ouvrir);
  }
});

fetch('/api/status').then(x => x.json()).then(d => {
  if (d.batch) suivre(d.batch);
  $('#demarrage').textContent =
    new Date(d.started_at * 1000).toLocaleTimeString('fr-FR',
      {hour: '2-digit', minute: '2-digit'});
  if (d.currency) $('#devise').textContent = d.currency;
  // Une lecture ratee laisse "USD" par defaut : le dire, plutot que de le
  // presenter comme la devise du compte.
  $('#devise-note').textContent = d.currency_known
    ? '(devise de votre compte CSFloat)'
    : '(devise du compte illisible — aucune conversion appliquée)';
}).catch(() => {});

// --- Mon inventaire ---------------------------------------------------------

let invSondage = null;

async function invApercu(force) {
  const r = $('#inv-rarity').value;
  $('#inv-bilan').innerHTML = '<span class="spin"></span>lecture de l’inventaire…';
  $('#inv-calculer').disabled = true;
  $('#inv-cout').textContent = '';
  try {
    const d = await fetch('/api/inventory?rarity=' + r + (force ? '&force=1' : ''))
      .then(x => x.json());
    if (d.error) {
      $('#inv-bilan').innerHTML = '<span class="neg">' + d.error + '</span>';
      return;
    }
    const s = d.summary;
    const bloque = [];
    if (s.sans_float) bloque.push(s.sans_float + ' sans float');
    if (s.verrouilles) bloque.push(s.verrouilles + ' verrouillés (7 jours)');
    if (s.souvenirs) bloque.push(s.souvenirs + ' Souvenir (interdits)');
    if (s.en_vente) bloque.push(s.en_vente + ' en vente');

    let html = '<b>' + s.objets + ' objets</b>, ' + s.utilisables +
      ' utilisables en contrat' +
      (bloque.length ? ' <span class="muted">— ' + bloque.join(', ') + '</span>' : '');

    if (d.buildable.length) {
      html += '<div style="margin-top:8px">' + d.buildable.map(c =>
        '<span class="tag">' + c.name + ' — ' + c.owned + ' objets</span>'
      ).join(' ') + '</div>';
      $('#inv-calculer').disabled = false;
      $('#inv-cout').textContent = d.requests + ' requêtes CSFloat, soit ~' +
        Math.ceil(d.requests / 10) + ' min';
    } else {
      html += '<div style="margin-top:8px" class="muted">Aucun contrat possible en ' +
        d.rarity + ' : il faut <b>dix</b> objets de la même collection.' +
        (d.gaps.length ? ' Le plus proche : ' + d.gaps.map(g =>
          g.collection + ' (' + g.owned + '/10)').join(', ') : '') + '</div>';
    }
    $('#inv-bilan').innerHTML = html;
  } catch (e) {
    $('#inv-bilan').innerHTML = '<span class="neg">' + e + '</span>';
  }
}

function invLigne(p) {
  const signe = p.gain >= 0 ? 'pos' : 'neg';
  const alertes = [];
  if (p.gain <= 0) alertes.push(
    '<div class="warn">Ces dix skins valent <b>plus vendus que fondus</b>. ' +
    'Le contrat détruirait ' + Math.abs(p.gain).toFixed(2) + ' ' + p.currency + '.</div>');
  if (p.decorated.length) alertes.push(
    '<div class="warn">' + p.decorated.length + ' objet(s) portent des stickers ' +
    "ou une breloque : le contrat les détruit, et leur valeur n’est pas comptée " +
    'ici. — ' + p.decorated.join(', ') + '</div>');
  if (p.listed.length) alertes.push(
    '<div class="warn">' + p.listed.length + ' objet(s) sont actuellement ' +
    '<b>en vente</b> sur CSFloat : il faudra retirer les annonces.</div>');

  return '<div class="card">' +
    '<div class="row" style="justify-content:space-between">' +
      '<b>' + p.collection + ' <span class="tag">' + p.rarity + '</span></b>' +
      '<span class="' + signe + '" style="font-size:18px">' +
        (p.gain >= 0 ? '+' : '') + p.gain.toFixed(2) + ' ' + p.currency +
        ' (' + (p.roi * 100).toFixed(1) + '%)</span>' +
    '</div>' +
    '<p class="muted">Valeur des dix entrées si vendues : ' +
      p.opportunity_cost.toFixed(2) + ' &middot; revente nette espérée : ' +
      p.net.toFixed(2) + ' &middot; float moyen ' + p.avg_float.toFixed(4) +
      ' <span class="muted">(exact, aucun tirage)</span></p>' +
    // Le gain seul ne dit pas a quelle frequence on l'obtient.
    '<p class="muted"><b>' + Math.round(p.win_probability * 100) +
      '%</b> de chances d’y gagner &middot; ' + p.outcomes_count +
      ' sorties possibles' + (p.always_profitable
        ? ' &middot; <span class="pos"><b>toutes rentables</b> : le tirage ne ' +
          'peut pas vous faire perdre</span>' : '') + '</p>' +
    alertes.join('') +
    '<div class="scroll"><table>' +
      '<thead><tr><th>À fondre</th><th class="num">Float</th>' +
      '<th class="num">Valeur si vendu</th></tr></thead><tbody>' +
      p.inputs.map(i => '<tr><td>' + i.name + '</td><td class="num">' +
        i.float.toFixed(4) + '</td><td class="num">' + i.value.toFixed(2) +
        '</td></tr>').join('') +
    '</tbody></table></div>' +
    '<div class="scroll"><table>' +
      '<thead><tr><th>Sortie possible</th><th class="num">Probabilité</th>' +
      '<th class="num">Float</th><th class="num">Revente nette</th></tr></thead><tbody>' +
      p.outcomes.map(o => '<tr><td>' + o.name + '</td><td class="num">' +
        (o.probability * 100).toFixed(1) + '%</td><td class="num">' +
        o.float.toFixed(4) + '</td><td class="num">' + o.net.toFixed(2) +
        '</td></tr>').join('') +
    '</tbody></table></div></div>';
}

async function invSuivre(id) {
  const d = await fetch('/api/inventory-job/' + id).then(x => x.json());
  if (d.state === 'running') {
    banniere("Valorisation de l’inventaire… " + d.elapsed + "s");
    return;
  }
  clearInterval(invSondage);
  invSondage = null;
  cacherBanniere();
  $('#inv-calculer').disabled = false;

  if (d.state === 'quota' || d.state === 'error') {
    banniere(d.message, true);
    $('#inv-sortie').innerHTML = '<div class="card neg">' + d.message + '</div>';
    return;
  }
  if (!d.results.length) {
    $('#inv-sortie').innerHTML = '<div class="card muted">' + d.message +
      (d.gaps.length ? '<br>Le plus proche du compte : ' + d.gaps.map(g =>
        g.collection + ' (' + g.owned + '/10)').join(', ') : '') + '</div>';
    return;
  }
  invDernier = d;
  invDessiner();
}

// Reclasser ne relance aucun calcul : les contrats sont deja connus, seul
// leur ordre change.
let invDernier = null;

function invDessiner() {
  const d = invDernier;
  if (!d || !d.results.length) return;
  const tries = trier(d.results, $('#inv-rank').value,
    p => ({gain: p.gain, roi: p.roi, win: p.win_probability, stdev: p.stdev}));
  $('#inv-sortie').innerHTML = '<p class="muted">' + d.message + '</p>' +
    tries.map(invLigne).join('');
}

$('#inv-rank').addEventListener('change', invDessiner);
$('#inv-rarity').addEventListener('change', () => invApercu(false));
$('#inv-relire').addEventListener('click', () => invApercu(true));
$('#inv-calculer').addEventListener('click', async () => {
  $('#inv-calculer').disabled = true;
  $('#inv-sortie').innerHTML = '';
  banniere("Valorisation de l’inventaire…");
  const d = await fetch('/api/inventory', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({rarity: $('#inv-rarity').value}),
  }).then(x => x.json());
  if (d.error) { banniere(d.error, true); $('#inv-calculer').disabled = false; return; }
  invSondage = setInterval(() => invSuivre(d.id), 2000);
  invSuivre(d.id);
});

$('#tous').addEventListener('change', contrats);
$('#rafraichir').addEventListener('click', contrats);
$('#rarity').addEventListener('change', () => {
  charger();
  dernierBalayage();
});
charger();
dernierBalayage();
// Lecture locale du journal, sans requete CSFloat : elle remplit le compteur
// du menu avant meme qu'on ouvre l'onglet.
contrats();
</script></body></html>
"""


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="tradeupfinder.web", description=__doc__)
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--rate", type=int, default=10,
                   help="requetes CSFloat par minute")
    p.add_argument("--no-open", action="store_true")
    p.add_argument("--db", default=None)
    p.add_argument("--objectif", default="ev", choices=("ev", "pire-cas"),
                   help="panier retenu par le balayage dans chaque collection : "
                        "ev (defaut) ou pire-cas, le meilleur rendement de la "
                        "pire sortie")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    serve(port=args.port, rate=args.rate, open_browser=not args.no_open,
          db_path=args.db, objectif=args.objectif.replace("-", "_"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
