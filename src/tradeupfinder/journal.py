"""Journal persistant : plans calcules, contrats suivis, objets achetes.

Repond a un probleme concret de l'execution reelle. Avec plusieurs contrats
menes de front et un verrou d'echange de 7 jours PAR OBJET, il devient vite
impossible de savoir de tete quel skin appartient a quel contrat, ni quand
chacun devient utilisable.

Trois notions distinctes :

  plan     un calcul, fige a un instant. Perissable : les annonces bougent.
  contrat  un plan qu'on a decide de suivre. Vivant : on y rattache des achats.
  objet    un skin reellement achete, avec son prix et son float REELS.

La distinction plan/contrat porte l'essentiel de la valeur. Un plan dit ce
qu'il FAUDRAIT acheter ; un contrat enregistre ce qu'on a VRAIMENT achete. Les
deux divergent des qu'une annonce part et qu'on prend un substitut -- et c'est
precisement cette divergence qui change le float moyen, donc l'usure de sortie,
donc le gain. Le journal recalcule donc toujours a partir du reel.

Stockage separe du cache de prix : celui-ci est jetable et purgeable, le
journal est une donnee utilisateur qu'on ne doit jamais perdre.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "data" / "journal.db"

TRADE_LOCK_SECONDS = 7 * 24 * 3600

STATUTS = ("en_cours", "pret", "realise", "abandonne")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    id              TEXT PRIMARY KEY,
    created_at      REAL NOT NULL,
    collection_id   TEXT NOT NULL,
    collection_name TEXT NOT NULL,
    rarity          TEXT NOT NULL,
    cost            REAL NOT NULL,
    net             REAL NOT NULL,
    profit          REAL NOT NULL,
    roi             REAL NOT NULL,
    avg_float       REAL NOT NULL,
    payload         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plans_date ON plans (created_at DESC);

CREATE TABLE IF NOT EXISTS contracts (
    id         TEXT PRIMARY KEY,
    plan_id    TEXT NOT NULL REFERENCES plans(id),
    created_at REAL NOT NULL,
    status     TEXT NOT NULL DEFAULT 'en_cours',
    notes      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_contracts_date ON contracts (created_at DESC);

CREATE TABLE IF NOT EXISTS items (
    id               TEXT PRIMARY KEY,
    contract_id      TEXT NOT NULL REFERENCES contracts(id) ON DELETE CASCADE,
    market_hash_name TEXT NOT NULL,
    float_value      REAL NOT NULL,
    price            REAL NOT NULL,
    listing_id       TEXT,
    purchased_at     REAL,
    from_plan        INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_items_contract ON items (contract_id);
"""


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    contract_id: str
    market_hash_name: str
    float_value: float
    price: float
    listing_id: str | None
    purchased_at: float | None
    from_plan: bool

    @property
    def purchased(self) -> bool:
        return self.purchased_at is not None

    @property
    def tradable_at(self) -> float | None:
        """Date a laquelle l'objet sort du verrou d'echange."""
        if self.purchased_at is None:
            return None
        return self.purchased_at + TRADE_LOCK_SECONDS

    @property
    def locked(self) -> bool:
        t = self.tradable_at
        return t is not None and t > time.time()


@dataclass(frozen=True, slots=True)
class Contract:
    id: str
    plan_id: str
    created_at: float
    status: str
    notes: str
    items: tuple[Item, ...]
    collection_name: str
    # Rarete d'entree du plan suivi. Deja stockee en base, elle n'etait pas
    # remontee : deux contrats sur la meme collection etaient indiscernables.
    rarity: str
    planned_cost: float
    planned_avg_float: float
    planned_profit: float

    # --- Etat reel, recalcule depuis les achats ---

    @property
    def purchased(self) -> tuple[Item, ...]:
        return tuple(i for i in self.items if i.purchased)

    @property
    def spent(self) -> float:
        return sum(i.price for i in self.purchased)

    @property
    def complete(self) -> bool:
        return len(self.purchased) >= 10

    # La derive du float ne se calcule pas ici : elle exige les ranges des
    # skins pour normaliser, que le journal ne connait pas. Moyenner les
    # floats affiches, comme le faisait `actual_avg_float`, est la regle que
    # CLAUDE.md interdit. Voir `remplacement.etat_du_float`.

    @property
    def craftable_at(self) -> float | None:
        """Date a partir de laquelle le contrat peut etre execute.

        C'est le DERNIER objet achete qui commande : son verrou expire en
        dernier. Acheter etale coute donc des jours d'immobilisation.
        """
        if not self.complete:
            return None
        return max(i.tradable_at for i in self.purchased if i.tradable_at)

    @property
    def craftable(self) -> bool:
        d = self.craftable_at
        return d is not None and d <= time.time()


def _du_marche(payload: dict, sell_market: str | None) -> bool:
    """Le plan a-t-il ete valorise sur `sell_market` ? None : tout passe.

    Un plan enregistre avant que le payload ne porte son marche de revente est
    de marche INCONNU : il ne passe aucun filtre plutot que d'etre suppose.
    """
    return sell_market is None or payload.get("sell_market") == sell_market


def _de_l_objectif(payload: dict, objectif: str | None) -> bool:
    """Le plan a-t-il ete choisi sous `objectif` ? None : tout passe.

    Deux objectifs retiennent deux paniers differents dans la meme
    collection : un plan "ev" pris pour deja calcule ferait sauter la
    collection a un balayage "pire_cas", et l'application les montrerait cote
    a cote sans les distinguer. Contrairement au marche de revente, l'absence
    du champ n'est pas une inconnue : tout plan anterieur a l'objectif a ete
    choisi sur le gain espere, c'est-a-dire "ev".
    """
    return objectif is None or payload.get("objectif", "ev") == objectif


def _retenu(payload: dict, sell_market: str | None, objectif: str | None) -> bool:
    return _du_marche(payload, sell_market) and _de_l_objectif(payload, objectif)


# Une collection sans aucun plan connu se range au point mort : inconnu n'est
# pas perdant. Elle passe apres celles qu'un autre objectif a vues rentables,
# avant celles qu'il a vues perdantes.
POTENTIEL_INCONNU = 1.0


def cle_de_reprise(cid: str, vues: dict[str, float],
                   potentiel: dict[str, float]) -> tuple[float, float]:
    """Ordre d'un balayage : jamais calculees d'abord, puis les plus anciennes.

    Parmi les jamais calculees, les plus prometteuses d'abord, selon le
    dernier plan d'un autre objectif (`Journal.potentiel`). Sans ce second
    critere, le premier balayage `pire_cas` a pris les collections dans
    l'ordre de la base : 5 sur 88 par passage, trois semaines avant d'avoir
    vu les 8 que les plans `ev` donnaient au-dessus du point mort.
    """
    return (vues.get(cid, 0.0), -potentiel.get(cid, POTENTIEL_INCONNU))


class Journal:
    """Acces au journal. Sans dependance : SQLite de la bibliotheque standard."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else DEFAULT_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # --- Plans ---------------------------------------------------------------

    def save_plan(self, payload: dict, *, collection_id: str, rarity: str) -> str:
        """Enregistre un plan calcule. Renvoie son identifiant."""
        pid = uuid.uuid4().hex[:12]
        self._conn.execute(
            """INSERT INTO plans (id, created_at, collection_id, collection_name,
                                  rarity, cost, net, profit, roi, avg_float, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                pid, time.time(), collection_id, payload.get("collection", ""),
                rarity, payload.get("cost", 0.0), payload.get("net", 0.0),
                payload.get("profit", 0.0), payload.get("roi", 0.0),
                payload.get("avg_float", 0.0), json.dumps(payload),
            ),
        )
        self._conn.commit()
        return pid

    def plans(self, limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            """SELECT p.*, (SELECT COUNT(*) FROM contracts c WHERE c.plan_id = p.id)
                      AS suivis
               FROM plans p ORDER BY created_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "created_at": r["created_at"],
                "collection": r["collection_name"],
                "collection_id": r["collection_id"],
                "rarity": r["rarity"],
                "cost": r["cost"],
                "net": r["net"],
                "profit": r["profit"],
                "roi": r["roi"],
                "followed": r["suivis"],
            }
            for r in rows
        ]

    def latest_profitable(
        self, rarity: str, *, seuil: float = 1.0, max_age: float = 36 * 3600,
        sell_market: str | None = None, objectif: str | None = None,
    ) -> list[dict]:
        """Derniers plans RENTABLES d'une rarete, un par collection.

        Sert l'ouverture de la page : un balayage complet dure plus d'une
        heure et se fait donc la nuit. Sans cette lecture, l'interface
        n'afficherait rien avant d'avoir tout recalcule -- et l'utilisateur
        attendrait devant un ecran vide un travail deja fait.

        On ne garde que la cotation la PLUS RECENTE par collection : les
        anciennes sont des etats du marche revolus, pas des candidats
        concurrents.

        `sell_market` ne garde que les plans valorises sur ce marche : un plan
        estime sur Steam compte en monnaie Steam, il ne se lit pas a cote d'un
        plan estime en argent retirable. `objectif` de meme : seuls les plans
        choisis sous cet objectif (voir `_de_l_objectif`).
        """
        rows = self._conn.execute(
            """SELECT * FROM plans WHERE rarity = ? AND created_at >= ?
               ORDER BY created_at DESC""",
            (rarity, time.time() - max_age),
        ).fetchall()

        vus: set[str] = set()
        sortie: list[dict] = []
        for r in rows:
            if r["collection_id"] in vus:
                continue
            payload = json.loads(r["payload"])
            if not _retenu(payload, sell_market, objectif):
                continue
            vus.add(r["collection_id"])
            # `profitability` manque aux plans enregistres avant son
            # introduction : on la recalcule plutot que d'ecarter la ligne.
            prof = payload.get("profitability")
            if prof is None:
                prof = (r["net"] / r["cost"]) if r["cost"] else 0.0
            if prof < seuil:
                continue
            sortie.append({
                "plan_id": r["id"], "created_at": r["created_at"],
                "collection": r["collection_name"],
                "collection_id": r["collection_id"],
                "profitability": round(prof, 4),
                "cost": r["cost"], "net": r["net"], "profit": r["profit"],
                "win_probability": payload.get("win_probability", 0.0),
                "all_profitable": payload.get("all_profitable", False),
            })
        sortie.sort(key=lambda d: -d["profitability"])
        return sortie

    def last_swept(self, rarity: str, *, sell_market: str | None = None,
                   objectif: str | None = None) -> dict[str, float]:
        """Quand chaque collection a-t-elle ete calculee pour la derniere fois ?

        Sert a REPRENDRE un balayage la ou il s'est arrete. Sans cet ordre, un
        balayage coupe par le quota ou par la limite de duree repart de la
        premiere collection la nuit suivante -- et refait eternellement les
        memes, sans jamais atteindre les autres.

        Avec `sell_market`, une collection seulement estimee sur un autre
        marche compte comme jamais calculee : son plan ne sert pas. Meme chose
        avec `objectif` pour une collection calculee sous un autre objectif.
        """
        if sell_market is None and objectif is None:
            rows = self._conn.execute(
                """SELECT collection_id, MAX(created_at) AS dernier FROM plans
                   WHERE rarity = ? GROUP BY collection_id""",
                (rarity,),
            ).fetchall()
            return {r["collection_id"]: r["dernier"] for r in rows}
        sortie: dict[str, float] = {}
        for r in self._conn.execute(
            "SELECT collection_id, created_at, payload FROM plans WHERE rarity = ?",
            (rarity,),
        ):
            if _retenu(json.loads(r["payload"]), sell_market, objectif):
                cid = r["collection_id"]
                sortie[cid] = max(sortie.get(cid, 0.0), r["created_at"])
        return sortie

    def potentiel(self, rarity: str, *, sell_market: str | None = None) -> dict[str, float]:
        """Derniere profitabilite connue de chaque collection, TOUT objectif confondu.

        Sert a ordonner un balayage parmi les collections jamais calculees
        sous son objectif : le plan d'un autre objectif ne se reprend pas,
        mais il dit ou chercher. Sur un meme panier, la pire sortie vaut au
        plus l'esperance : la profitabilite d'un plan `ev` borne donc celle
        d'un plan `pire_cas`, aux variations de prix pres. Seul le marche de
        revente filtre -- un plan revendu ailleurs n'a pas la meme valeur.
        Les melanges (`a+b`) ne sont pas des collections et restent dehors.
        """
        sortie: dict[str, tuple[float, float]] = {}
        for r in self._conn.execute(
            "SELECT collection_id, created_at, payload FROM plans WHERE rarity = ?",
            (rarity,),
        ):
            payload = json.loads(r["payload"])
            p = payload.get("profitability")
            if p is None or "+" in r["collection_id"]:
                continue
            if not _du_marche(payload, sell_market):
                continue
            avant = sortie.get(r["collection_id"])
            if avant is None or r["created_at"] > avant[0]:
                sortie[r["collection_id"]] = (r["created_at"], float(p))
        return {cid: p for cid, (_, p) in sortie.items()}

    def recent_plans(
        self, rarity: str, max_age: float, *, sell_market: str | None = None,
        objectif: str | None = None,
    ) -> dict[str, tuple[str, dict]]:
        """Le dernier plan de chaque collection calculee depuis `max_age` s.

        Renvoie {collection_id: (plan_id, payload)}. Sert a un balayage de
        sauter ce qui vient d'etre calcule SANS le faire disparaitre de ses
        resultats : recalculer une collection vue il y a une heure ne coute que
        du quota, et l'omettre de la liste ferait croire qu'elle a perdu.
        """
        rows = self._conn.execute(
            """SELECT id, collection_id, payload FROM plans
               WHERE rarity = ? AND created_at >= ?
               ORDER BY created_at DESC""",
            (rarity, time.time() - max_age),
        ).fetchall()
        sortie: dict[str, tuple[str, dict]] = {}
        for r in rows:
            if r["collection_id"] in sortie:
                continue
            payload = json.loads(r["payload"])
            if _retenu(payload, sell_market, objectif):
                sortie[r["collection_id"]] = (r["id"], payload)
        return sortie

    def plan_payload(self, plan_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT payload FROM plans WHERE id = ?", (plan_id,)
        ).fetchone()
        return json.loads(row["payload"]) if row else None

    # --- Contrats ------------------------------------------------------------

    def follow(self, plan_id: str) -> str:
        """Cree un contrat a partir d'un plan, avec ses 10 objets a acheter."""
        payload = self.plan_payload(plan_id)
        if payload is None:
            raise KeyError(f"plan inconnu : {plan_id}")

        cid = uuid.uuid4().hex[:12]
        self._conn.execute(
            "INSERT INTO contracts (id, plan_id, created_at) VALUES (?, ?, ?)",
            (cid, plan_id, time.time()),
        )
        for entree in payload.get("inputs", []):
            self._conn.execute(
                """INSERT INTO items (id, contract_id, market_hash_name,
                                      float_value, price, listing_id, from_plan)
                   VALUES (?, ?, ?, ?, ?, ?, 1)""",
                (
                    uuid.uuid4().hex[:12], cid, entree["name"],
                    entree["float"], entree["price"], entree.get("url", "").rsplit("/", 1)[-1]
                    if entree.get("url") else None,
                ),
            )
        self._conn.commit()
        return cid

    def mark_purchased(
        self, item_id: str, *, price: float | None = None,
        float_value: float | None = None, at: float | None = None,
    ) -> None:
        """Marque un objet comme achete, avec son prix et float REELS.

        Prix et float peuvent differer du plan : c'est le cas des qu'on prend
        un substitut. On enregistre ce qui a ete paye, pas ce qui etait prevu.
        """
        champs, valeurs = ["purchased_at = ?"], [at if at is not None else time.time()]
        if price is not None:
            champs.append("price = ?")
            valeurs.append(price)
        if float_value is not None:
            champs.append("float_value = ?")
            valeurs.append(float_value)
        valeurs.append(item_id)
        self._conn.execute(
            f"UPDATE items SET {', '.join(champs)} WHERE id = ?", valeurs
        )
        self._conn.commit()

    def unmark_purchased(self, item_id: str) -> None:
        self._conn.execute(
            "UPDATE items SET purchased_at = NULL WHERE id = ?", (item_id,)
        )
        self._conn.commit()

    def replace_item(
        self, item_id: str, *, name: str, float_value: float, price: float,
        listing_id: str | None = None,
    ) -> None:
        """Remplace un objet du plan par un substitut reellement achete."""
        self._conn.execute(
            """UPDATE items SET market_hash_name = ?, float_value = ?, price = ?,
                                listing_id = ?, from_plan = 0, purchased_at = ?
               WHERE id = ?""",
            (name, float_value, price, listing_id, time.time(), item_id),
        )
        self._conn.commit()

    def set_status(self, contract_id: str, status: str) -> None:
        if status not in STATUTS:
            raise ValueError(f"statut inconnu : {status} (connus : {STATUTS})")
        self._conn.execute(
            "UPDATE contracts SET status = ? WHERE id = ?", (status, contract_id)
        )
        self._conn.commit()

    def set_notes(self, contract_id: str, notes: str) -> None:
        self._conn.execute(
            "UPDATE contracts SET notes = ? WHERE id = ?", (notes, contract_id)
        )
        self._conn.commit()

    def delete_contract(self, contract_id: str) -> None:
        self._conn.execute("DELETE FROM items WHERE contract_id = ?", (contract_id,))
        self._conn.execute("DELETE FROM contracts WHERE id = ?", (contract_id,))
        self._conn.commit()

    def fill_stats(self, contract_id: str) -> dict | None:
        """Debit de remplissage d'un contrat, et delai projete.

        Le debit se calcule du PREMIER au DERNIER achat, jamais depuis la
        creation du contrat : un contrat suivi une semaine avant d'avoir pose
        l'ordre donnerait un debit divise par deux, et ferait renoncer a une
        strategie qui marche.

        Deux achats sont le minimum pour un debit -- avec un seul point il n'y
        a pas d'intervalle. On renvoie alors `rate` a None plutot que zero :
        "inconnu" et "rien ne rentre" appellent des reactions opposees.
        """
        c = self.contract(contract_id)
        if c is None:
            return None

        dates = sorted(i.purchased_at for i in c.items if i.purchased)
        total = len(c.items)
        achetes = len(dates)
        restants = total - achetes

        debit = None
        if achetes >= 2:
            ecoule = dates[-1] - dates[0]
            if ecoule > 0:
                # `achetes - 1` intervalles pour `achetes` points.
                debit = (achetes - 1) / (ecoule / 86400.0)

        jours_restants = None
        if debit and restants:
            jours_restants = restants / debit

        return {
            "contract_id": c.id,
            "collection": c.collection_name,
            "total": total,
            "achetes": achetes,
            "restants": restants,
            "premier_achat": dates[0] if dates else None,
            "dernier_achat": dates[-1] if dates else None,
            "jours_ecoules": ((dates[-1] - dates[0]) / 86400.0
                              if achetes >= 2 else None),
            "debit_par_jour": debit,
            "jours_restants": jours_restants,
            # Le seuil mesure le 28 septembre 2026 : au-dela, le verrou de
            # 7 jours de CSFloat coute moins cher que l'attente.
            "steam_gagne": (jours_restants is not None
                            and jours_restants < 3.7),
        }

    def contract(self, contract_id: str) -> Contract | None:
        row = self._conn.execute(
            """SELECT c.*, p.collection_name, p.rarity, p.cost, p.avg_float, p.profit
               FROM contracts c JOIN plans p ON p.id = c.plan_id
               WHERE c.id = ?""",
            (contract_id,),
        ).fetchone()
        if row is None:
            return None
        return self._build_contract(row)

    def contract_of_item(self, item_id: str) -> Contract | None:
        """Le contrat auquel appartient un objet, ou None."""
        row = self._conn.execute(
            "SELECT contract_id FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        return None if row is None else self.contract(row["contract_id"])

    def contracts(self, *, include_done: bool = True) -> list[Contract]:
        sql = """SELECT c.*, p.collection_name, p.rarity, p.cost, p.avg_float, p.profit
                 FROM contracts c JOIN plans p ON p.id = c.plan_id"""
        if not include_done:
            sql += " WHERE c.status NOT IN ('realise', 'abandonne')"
        sql += " ORDER BY c.created_at DESC"
        return [self._build_contract(r) for r in self._conn.execute(sql).fetchall()]

    def _build_contract(self, row: sqlite3.Row) -> Contract:
        items = tuple(
            Item(
                id=r["id"], contract_id=r["contract_id"],
                market_hash_name=r["market_hash_name"],
                float_value=r["float_value"], price=r["price"],
                listing_id=r["listing_id"], purchased_at=r["purchased_at"],
                from_plan=bool(r["from_plan"]),
            )
            for r in self._conn.execute(
                "SELECT * FROM items WHERE contract_id = ? ORDER BY rowid",
                (row["id"],),
            ).fetchall()
        )
        return Contract(
            id=row["id"], plan_id=row["plan_id"], created_at=row["created_at"],
            status=row["status"], notes=row["notes"], items=items,
            collection_name=row["collection_name"], rarity=row["rarity"],
            planned_cost=row["cost"],
            planned_avg_float=row["avg_float"], planned_profit=row["profit"],
        )

    # --- Divers --------------------------------------------------------------

    def stats(self) -> dict[str, int]:
        c = self._conn.execute
        return {
            "plans": c("SELECT COUNT(*) FROM plans").fetchone()[0],
            "contrats": c("SELECT COUNT(*) FROM contracts").fetchone()[0],
            "objets_achetes": c(
                "SELECT COUNT(*) FROM items WHERE purchased_at IS NOT NULL"
            ).fetchone()[0],
        }

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Journal":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
