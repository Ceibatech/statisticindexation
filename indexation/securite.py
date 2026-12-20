"""Surveillance des connexions au SAE et conseils de sécurité.

Source : journal des événements de Keycloak (realm du SAE), lu en lecture seule dans sa base PostgreSQL
(tables event_entity, admin_event_entity, user_entity). Les événements ne sont enregistrés que si le
realm a « Save events » activé (Realm settings › Events) : sinon le rapport le signale.

Deux versions :
  - tous les utilisateurs : conseil du créneau + résumé anonyme (nombre de connexions, échecs, alertes) ;
  - direction : détail par compte, adresses IP, connexions hors horaires, actions d'administration.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .sources import _docker

log = logging.getLogger(__name__)

# Conseils, tirés à tour de rôle (un par envoi). Courts, concrets, adaptés au SAE.
CONSEILS = [
    ("Verrouillez votre poste", "Dès que vous quittez votre bureau, même 2 minutes : touche Windows + L. Une session ouverte "
     "donne accès à toutes les archives auxquelles vous avez droit."),
    ("Un compte, une personne", "Ne prêtez jamais votre identifiant ni votre mot de passe, même à un collègue. Chaque action "
     "dans le SAE est enregistrée à votre nom."),
    ("Mot de passe solide", "Au moins 12 caractères, une phrase facile à retenir pour vous seul (ex. trois mots sans lien + "
     "un chiffre). Jamais le même que pour votre messagerie personnelle."),
    ("Méfiez-vous des faux messages", "Le SAE ne vous demandera jamais votre mot de passe par e-mail, WhatsApp ou téléphone. "
     "En cas de doute, ne cliquez pas et prévenez l'équipe technique."),
    ("Vérifiez l'adresse avant de vous connecter", "Saisissez votre mot de passe uniquement sur la page de connexion habituelle "
     "du SAE (cadenas affiché dans le navigateur). Une page qui ressemble mais dont l'adresse diffère est une arnaque."),
    ("Déconnectez-vous en fin de journée", "Utilisez « Déconnexion » avant de partir, surtout sur un poste partagé. Fermer "
     "l'onglet ne suffit pas toujours."),
    ("Pas de copie hors du SAE", "Ne téléchargez pas les pièces d'archives sur une clé USB, un téléphone ou une messagerie "
     "personnelle. Les documents fonciers contiennent des données personnelles."),
    ("Signalez tout ce qui vous paraît anormal", "Connexion que vous n'avez pas faite, pièce modifiée sans raison, message "
     "étrange : prévenez l'équipe technique tout de suite, même si vous n'êtes pas sûr."),
    ("Mises à jour du poste", "Acceptez les mises à jour de Windows et du navigateur : elles corrigent des failles exploitées "
     "pour voler des mots de passe."),
    ("Wi-Fi public : prudence", "Évitez de vous connecter au SAE depuis un Wi-Fi public (café, hôtel) sans le VPN de "
     "l'organisation."),
    ("Changez votre mot de passe provisoire", "Si l'équipe technique vous a donné un mot de passe, changez-le à la première "
     "connexion et ne le notez pas sur papier près de votre poste."),
    ("Accès au juste nécessaire", "Si vous avez accès à un dossier ou une direction qui ne vous concerne plus, signalez-le : "
     "on retire les droits inutiles."),
]

TYPES_CONNEXION = {"LOGIN", "CODE_TO_TOKEN"}
TITRE_JOURNAL_INACTIF = "Journal des connexions désactivé"   # alerte technique : ne concerne pas les utilisateurs
TYPES_ECHEC = {"LOGIN_ERROR", "CODE_TO_TOKEN_ERROR"}
LIBELLES_ERREURS = {
    "invalid_user_credentials": "mot de passe incorrect", "user_not_found": "compte inconnu",
    "user_temporarily_disabled": "compte bloqué temporairement", "user_disabled": "compte désactivé",
    "expired_code": "session expirée", "invalid_code": "code invalide", "cookie_not_found": "session absente",
}


@dataclass
class Evenement:
    le: datetime
    type: str
    compte: str
    ip: str
    client: str
    erreur: str


@dataclass
class Journal:
    evenements: list = field(default_factory=list)
    admin: list = field(default_factory=list)          # (le, operation, ressource, auteur)
    noms: dict = field(default_factory=dict)            # compte -> "Prénom NOM"
    actif: bool = True                                  # « Save events » activé ?
    source: str = ""


# ---------------------------------------------------------------------------
#  Lecture de la base Keycloak
# ---------------------------------------------------------------------------
def trouver_base_keycloak(pref: str | None = None) -> tuple[str, str, str]:
    noms = [pref] if pref else [l.split()[0] for l in _docker("ps", "--format", "{{.Names}} {{.Image}}").decode().splitlines()
                                if re.search(r"postgres", l, re.I)]
    for c in noms:
        try:
            u = _docker("exec", c, "printenv", "POSTGRES_USER").decode().strip() or "postgres"
        except RuntimeError:
            u = "postgres"
        try:
            bases = _docker("exec", c, "psql", "-U", u, "-d", "postgres", "-Atc",
                            "SELECT datname FROM pg_database WHERE NOT datistemplate").decode().split()
        except RuntimeError:
            continue
        for d in bases:
            try:
                if _docker("exec", c, "psql", "-U", u, "-d", d, "-Atc",
                           "SELECT to_regclass('event_entity') IS NOT NULL").decode().strip() == "t":
                    return c, u, d
            except RuntimeError:
                continue
    raise RuntimeError("Base Keycloak (table event_entity) introuvable dans les conteneurs PostgreSQL du serveur")


class KeycloakSql:
    def __init__(self, c: dict):
        c = c or {}
        if c.get("conteneur") and c.get("base"):
            self.ctn, self.user, self.base = c["conteneur"], c.get("utilisateur") or "keycloak", c["base"]
        else:
            self.ctn, self.user, self.base = trouver_base_keycloak(c.get("conteneur") or None)
        self.realm = c.get("realm", "mulcv")

    def sql(self, q: str) -> list[list[str]]:
        out = _docker("exec", "-i", "-e", "PGOPTIONS=-c default_transaction_read_only=on", self.ctn, "psql", "-U", self.user,
                      "-d", self.base, "-v", "ON_ERROR_STOP=1", "-At", "-F", "\t", entree=q.encode())
        return [l.split("\t") for l in out.decode().splitlines() if l]

    def lire(self, depuis: datetime, tz: ZoneInfo) -> Journal:
        realm = re.sub(r"[^A-Za-z0-9_-]", "", self.realm)
        ms = int(depuis.replace(tzinfo=tz).timestamp() * 1000)
        j = Journal(source=f"Keycloak, realm {realm} (lecture seule)")
        rid = self.sql(f"SELECT id FROM realm WHERE name = '{realm}'")
        if not rid:
            raise RuntimeError(f"Realm Keycloak « {realm} » introuvable")
        rid = rid[0][0]
        ev = self.sql(f"""SELECT e.event_time, e.type, COALESCE(u.username, e.details_json::json->>'username', ''),
                COALESCE(e.ip_address, ''), COALESCE(e.client_id, ''), COALESCE(e.error, '')
            FROM event_entity e LEFT JOIN user_entity u ON u.id = e.user_id
            WHERE e.realm_id = '{rid}' AND e.event_time >= {ms} ORDER BY e.event_time""")
        for t, ty, compte, ip, client, err in ev:
            j.evenements.append(Evenement(datetime.fromtimestamp(int(t) / 1000, tz).replace(tzinfo=None), ty,
                                          (compte or "").lower(), ip, client, err))
        try:
            for t, op, res, auteur in self.sql(f"""SELECT a.admin_event_time, a.operation_type,
                    COALESCE(a.resource_type, '') || ' ' || COALESCE(a.resource_path, ''), COALESCE(u.username, a.auth_user_id, '')
                FROM admin_event_entity a LEFT JOIN user_entity u ON u.id = a.auth_user_id
                WHERE a.realm_id = '{rid}' AND a.admin_event_time >= {ms} ORDER BY a.admin_event_time"""):
                j.admin.append((datetime.fromtimestamp(int(t) / 1000, tz).replace(tzinfo=None), op, res.strip(), auteur))
        except RuntimeError as e:
            log.info("Événements d'administration illisibles : %s", str(e)[:150])
        for u, prenom, nom in self.sql(f"""SELECT username, COALESCE(first_name, ''), COALESCE(last_name, '')
                FROM user_entity WHERE realm_id = '{rid}'"""):
            j.noms[u.lower()] = f"{prenom} {nom}".strip() or u
        cfg = self.sql(f"SELECT COALESCE(events_enabled, false) FROM realm WHERE id = '{rid}'")
        j.actif = bool(cfg) and cfg[0][0] == "t"
        return j


# ---------------------------------------------------------------------------
#  Créneaux et période
# ---------------------------------------------------------------------------
def creneaux(cfg: dict) -> list[time]:
    return sorted(time.fromisoformat(h) for h in cfg["securite"]["heures"])


def debut_periode(maintenant: datetime, cal, cfg: dict) -> datetime:
    """Créneau d'envoi précédent (le lundi 7h part du vendredi 17h)."""
    hs = creneaux(cfg)
    j = maintenant.date()
    avant = [h for h in hs if datetime.combine(j, h) < maintenant - timedelta(minutes=30)]
    if avant:
        return datetime.combine(j, avant[-1])
    prec = cal.precedents(j, 1)
    return datetime.combine(prec[0] if prec else j - timedelta(days=1), hs[-1])


def libelle_creneau(maintenant: datetime) -> str:
    return "point du matin" if maintenant.hour < 11 else "point de mi-journée" if maintenant.hour < 15 else "point de fin de journée"


# ---------------------------------------------------------------------------
#  Analyse
# ---------------------------------------------------------------------------
@dataclass
class Analyse:
    debut: datetime
    fin: datetime
    connexions: int
    utilisateurs: int
    echecs: int
    comptes_echecs: int
    par_compte: list            # dicts détaillés (direction)
    alertes: list               # (niveau, titre, texte, actions, compte)
    admin: list
    hors_horaires: list
    nouvelles_ip: list
    actif: bool
    services: int


def sans_boite_(compte: str | None, liste) -> bool:
    """Compte sans boîte mail (alias) ? Compare l'identifiant complet ou la partie avant @."""
    if not compte:
        return False
    c = compte.lower()
    return any(c == x.lower() or c.split("@")[0] == x.lower().split("@")[0] for x in liste)


def analyser(j: Journal, historique: Journal, debut: datetime, fin: datetime, cfg: dict, cal) -> Analyse:
    s = cfg["securite"]
    service = re.compile(s.get("comptes_techniques", r"^service-account-"))
    ev = [e for e in j.evenements if debut <= e.le < fin]
    humains = [e for e in ev if e.compte and not service.search(e.compte)]
    services = sum(1 for e in ev if e.compte and service.search(e.compte) and e.type in TYPES_CONNEXION)
    ok = [e for e in humains if e.type == "LOGIN"]
    ko = [e for e in ev if e.type in TYPES_ECHEC and not service.search(e.compte or "")]
    # IP connues sur les 30 jours précédant la période
    connues = defaultdict(set)
    for e in historique.evenements:
        if e.le < debut and e.type == "LOGIN" and e.ip:
            connues[e.compte].add(e.ip)
    h0, h1 = time.fromisoformat(s.get("heure_debut", "07:00")), time.fromisoformat(s.get("heure_fin", "19:00"))

    def hors(e):
        return not cal.ouvre(e.le.date()) or not (h0 <= e.le.time() <= h1)

    par = defaultdict(lambda: {"ok": 0, "ko": 0, "ips": set(), "premiere": None, "derniere": None, "erreurs": Counter(),
                               "hors": 0, "nouvelles_ip": set()})
    for e in ok:
        p = par[e.compte]
        p["ok"] += 1
        p["ips"].add(e.ip)
        p["premiere"] = p["premiere"] or e.le
        p["derniere"] = e.le
        p["hors"] += hors(e)
        if connues.get(e.compte) and e.ip and e.ip not in connues[e.compte]:
            p["nouvelles_ip"].add(e.ip)
    for e in ko:
        p = par[e.compte or "(inconnu)"]
        p["ko"] += 1
        p["ips"].add(e.ip)
        p["erreurs"][LIBELLES_ERREURS.get(e.erreur, e.erreur or "erreur")] += 1
    lignes = []
    for c, p in sorted(par.items(), key=lambda x: (-x[1]["ko"], -x[1]["ok"], x[0])):
        lignes.append({"compte": c, "nom": j.noms.get(c, ""), "ok": p["ok"], "ko": p["ko"], "ips": sorted(i for i in p["ips"] if i),
                       "premiere": p["premiere"], "derniere": p["derniere"], "hors": p["hors"],
                       "nouvelles_ip": sorted(p["nouvelles_ip"]), "erreurs": dict(p["erreurs"])})

    alertes = []
    seuil = int(s.get("seuil_echecs", 5))
    sans_boite = set(s.get("comptes_sans_boite", []))

    def qui(c):
        return j.noms.get(c) or c

    def prevenir(c):
        """Actions de premier contact : direct si le compte n'a pas de boîte mail."""
        if sans_boite_(c, sans_boite):
            return [f"Ce compte n'a pas de boîte mail : prévenir {qui(c)} directement (téléphone ou sur place) "
                    "et lui demander si c'était bien elle/lui."]
        if c == "admin":
            return ["Compte partagé : identifier qui l'utilise (équipe technique, administrateur)."]
        return [f"Demander à {qui(c)} si c'était bien elle/lui."]

    if not j.actif:
        alertes.append(("critique", TITRE_JOURNAL_INACTIF,
                        "Keycloak n'enregistre pas les connexions. Sans ce journal, aucune connexion suspecte ne peut être détectée.",
                        ["Administrateur : Keycloak › realm mulcv › Realm settings › Events › activer Save events "
                         "(User events, 90 jours) et Admin events."], None))
    for l in lignes:
        c = l["compte"]
        if l["ko"] >= seuil:
            alertes.append(("critique", f"{l['ko']} échecs de connexion sur le compte de {qui(c)}",
                            f"Depuis {', '.join(l['ips'][:3]) or 'adresse inconnue'} "
                            f"({', '.join(f'{k} : {v}' for k, v in l['erreurs'].items())}). Possible tentative de deviner le mot de passe.",
                            prevenir(c) + ["Si ce n'est pas confirmé : faire réinitialiser le mot de passe par l'administrateur Keycloak "
                                           "(Users › Credentials › Reset password, Temporary = On) et fermer les sessions (Sessions › Sign out).",
                                           "Si les échecs continuent : désactiver le compte le temps de vérifier et bloquer l'adresse au pare-feu."],
                            c))
        if l["nouvelles_ip"]:
            alertes.append(("attention", f"Nouvelle adresse pour le compte de {qui(c)}",
                            f"Connexion depuis {', '.join(l['nouvelles_ip'])}, jamais vue pour ce compte sur 30 jours.",
                            prevenir(c) + ["Si ce n'est pas confirmé : faire fermer les sessions et réinitialiser le mot de passe par l'administrateur Keycloak."], c))
        if l["hors"]:
            alertes.append(("info", f"Connexion hors horaires : {qui(c)}",
                            f"{l['hors']} connexion(s) en dehors de {h0:%H:%M}-{h1:%H:%M} ou un jour non ouvré.",
                            prevenir(c), c))
        if c in ("admin",) and l["ok"]:
            alertes.append(("attention", "Compte admin utilisé", f"{l['ok']} connexion(s) avec le compte partagé « admin ».",
                            ["Identifier qui l'a utilisé et lui faire utiliser son compte nominatif.",
                             "Changer le mot de passe du compte admin s'il a été partagé."], c))
    par_ip = Counter(e.ip for e in ko if e.ip)
    for ip, n in par_ip.items():
        comptes = {e.compte for e in ko if e.ip == ip}
        if n >= seuil and len(comptes) >= 3:
            alertes.append(("critique", f"Une adresse essaie plusieurs comptes : {ip}",
                            f"{n} échecs sur {len(comptes)} comptes différents.",
                            [f"Administrateur : bloquer {ip} au pare-feu.",
                             "Vérifier qu'aucun des comptes visés ne s'est connecté avec succès depuis cette adresse."], None))
    admin = [a for a in j.admin if debut <= a[0] < fin]
    for le, op, res, auteur in admin:
        if re.search(r"reset-password|credentials|role-mappings|DELETE", f"{op} {res}", re.I):
            alertes.append(("info", "Action d'administration", f"{le:%d/%m %H:%M} — {auteur} : {op} {res}",
                            ["Vérifier que cette action était prévue."], None))
    ordre = {"critique": 0, "attention": 1, "info": 2}
    alertes.sort(key=lambda a: ordre[a[0]])
    return Analyse(debut, fin, len(ok), len({e.compte for e in ok}), len(ko), len({e.compte for e in ko}), lignes, alertes,
                   admin, [l for l in lignes if l["hors"]], [l for l in lignes if l["nouvelles_ip"]], j.actif, services)


def conseil(maintenant: datetime, heures: list[time]) -> tuple[str, str]:
    """Un conseil différent à chaque envoi, dans un ordre fixe."""
    i = maintenant.date().toordinal() * len(heures) + sum(1 for h in heures if h <= maintenant.time())
    return CONSEILS[i % len(CONSEILS)]


# ---------------------------------------------------------------------------
#  Démonstration
# ---------------------------------------------------------------------------
def demo(debut_hist: datetime, fin: datetime, tz) -> Journal:
    import random
    rng = random.Random(7)
    comptes = ["marlene.konan@ceiba-analytics.com", "basile@ceiba-analytics.com", "grace@ceiba-analytics.com",
               "dac@ceiba-analytics.com", "dao01@ceiba-analytics.com"]
    j = Journal(source="DONNÉES DE DÉMONSTRATION", noms={c: c.split("@")[0].replace(".", " ").title() for c in comptes})
    t = debut_hist
    while t < fin:
        if t.weekday() < 5 and 7 <= t.hour < 18 and rng.random() < .25:
            c = rng.choice(comptes)
            j.evenements.append(Evenement(t + timedelta(minutes=rng.randint(0, 59)), "LOGIN", c, f"102.209.222.{comptes.index(c) + 10}", "share", ""))
            if rng.random() < .1:
                j.evenements.append(Evenement(t, "LOGIN_ERROR", c, f"102.209.222.{comptes.index(c) + 10}", "share", "invalid_user_credentials"))
        t += timedelta(hours=1)
    for k in range(7):
        j.evenements.append(Evenement(fin - timedelta(minutes=40 - k), "LOGIN_ERROR", "admin", "185.220.101.4", "share",
                                      "invalid_user_credentials"))
    j.evenements.append(Evenement(fin - timedelta(hours=2), "LOGIN", "grace@ceiba-analytics.com", "41.207.13.88", "share", ""))
    j.evenements.append(Evenement(fin - timedelta(minutes=5), "LOGIN", "service-account-ceiba-ai-agent", "172.18.0.2", "ceiba-ai-agent", ""))
    j.evenements.sort(key=lambda e: e.le)
    return j
