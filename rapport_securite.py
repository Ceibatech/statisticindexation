#!/usr/bin/env python3
"""Conseils de sécurité et surveillance des connexions au SAE MULCV — CEIBA Analytics.

    python rapport_securite.py               # envoi du créneau (lun.–ven. 7h, 13h, 17h) : tous + direction
    options :
      --apercu               n'envoie rien : écrit out/securite-*.html (version utilisateurs et version direction)
      --a ADRESSE            envoie les deux versions seulement à ADRESSE (test)
      --forcer               renvoie même si ce créneau est déjà parti, ou avant securite.debut
      --demo                 données simulées
      --maintenant "2026-12-07 07:00"

Collecte en échec : pas d'envoi aux utilisateurs ; alerte technique seule (email.alerte_technique).
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import traceback
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

RACINE = Path(__file__).resolve().parent
sys.path.insert(0, str(RACINE))

from indexation import envoi, indicateurs, securite  # noqa: E402
from indexation.rendu import NIVEAUX, date_longue  # noqa: E402
from indexation.store import Store  # noqa: E402
from rapport_indexation import charger_env  # noqa: E402

log = logging.getLogger("securite")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(RACINE / "config.yaml"))
    ap.add_argument("--apercu", action="store_true")
    ap.add_argument("--a", dest="test_dest")
    ap.add_argument("--forcer", action="store_true")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--maintenant")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    charger_env(RACINE / ".env")
    cfg = yaml.safe_load(open(a.config, encoding="utf-8"))
    s = cfg["securite"]
    tz = ZoneInfo(cfg["projet"]["fuseau_horaire"])
    maintenant = datetime.fromisoformat(a.maintenant) if a.maintenant else datetime.now(tz).replace(tzinfo=None)
    c = cfg["calendrier"]
    cal = indicateurs.Calendrier(c["jours_ouvres"], {datetime.fromisoformat(d).date() for d in c.get("jours_feries", [])},
                                 time.fromisoformat(c["heure_debut"]), time.fromisoformat(c["heure_fin"]))
    essai = a.apercu or a.test_dest
    if not essai and not a.forcer:
        if maintenant.date() < date.fromisoformat(str(s["debut"])):
            log.info("Envois de sécurité à partir du %s : rien avant.", s["debut"])
            return 0
        if not cal.ouvre(maintenant.date()):
            log.info("Jour non ouvré : aucun envoi.")
            return 0
    heures = securite.creneaux(cfg)
    creneau = max([h for h in heures if h <= (maintenant + timedelta(minutes=20)).time()] or [heures[0]])
    store = Store(str(RACINE / cfg["stockage"]["base_sqlite"]))
    cle = f"securite-{maintenant:%Y-%m-%d}-{creneau:%H%M}"
    if store.deja_envoye(cle) and not (a.forcer or essai):
        log.info("Créneau %s déjà envoyé.", cle)
        return 0

    debut = securite.debut_periode(maintenant, cal, cfg)
    try:
        if a.demo:
            hist = securite.demo(debut - timedelta(days=30), maintenant, tz)
        else:
            hist = securite.KeycloakSql(s.get("keycloak_sql")).lire(debut - timedelta(days=30), tz)
    except Exception as e:  # noqa: BLE001
        log.error("Lecture de Keycloak en échec : %s", e)
        if not a.apercu:
            try:
                envoi.envoyer(cfg["email"], "⚠ [Sécurité SAE] Surveillance des connexions non envoyée",
                              f"<pre>{traceback.format_exc()[-2500:]}</pre>", traceback.format_exc()[-2500:], {},
                              f"alerte-{cle}-{maintenant:%H%M%S}", cfg["email"]["alerte_technique"])
            except Exception as e2:  # noqa: BLE001
                log.error("Alerte technique non envoyée : %s", e2)
        return 2
    an = securite.analyser(hist, hist, debut, maintenant, cfg, cal)
    titre_c, texte_c = securite.conseil(maintenant, heures)
    periode = f"depuis le {date_longue(debut.date())} à {debut.hour}h" + (f"{debut:%M}" if debut.minute else "")
    alertes = []
    sans_boite = s.get("comptes_sans_boite", [])

    def carte(niveau, ti, tx, actions):
        col, txt, fond, sym, lab = NIVEAUX[niveau]
        return {"titre": ti, "texte": tx, "actions": actions, "couleur": col, "couleur_txt": txt, "fond": fond,
                "symbole": sym, "etiquette": lab}

    for niveau, ti, tx, actions, _ in an.alertes:
        alertes.append(carte(niveau, ti, tx, actions))
    comptes = [{**l, "horaires": (f"{l['premiere']:%H:%M}–{l['derniere']:%H:%M}" if l["premiere"] else "—")} for l in an.par_compte]
    env = Environment(loader=FileSystemLoader(RACINE / "indexation" / "templates"), autoescape=select_autoescape(["html", "j2"]))
    commun = {"titre": f"Sécurité du SAE — {securite.libelle_creneau(maintenant)}",
              "sous_titre": f"{date_longue(maintenant.date())} · {maintenant:%H:%M}", "conseil_titre": titre_c,
              "conseil_texte": texte_c, "periode": periode, "demo": a.demo, "source": hist.source,
              "genere": f"{maintenant:%d/%m/%Y à %H:%M}", "heures": ", ".join(f"{h.hour}h" for h in heures)}
    tuiles = [{"l": "Connexions", "v": an.connexions}, {"l": "Utilisateurs connectés", "v": an.utilisateurs},
              {"l": "Échecs de connexion", "v": an.echecs, "alerte": an.echecs >= int(s.get("seuil_echecs", 5))},
              {"l": "Alertes", "v": sum(1 for x in an.alertes if x[0] in ("critique", "attention")),
               "alerte": any(x[0] == "critique" for x in an.alertes)}]
    # Version tous : alertes anonymes, sauf pour les comptes sans boîte mail (alias), que les destinataires
    # doivent prévenir eux-mêmes : on les nomme, sans adresse IP, avec les actions à mener.
    anonymes = []
    for niveau, ti, tx, actions, compte in an.alertes:
        if securite.sans_boite_(compte, sans_boite) and niveau in ("critique", "attention"):
            anonymes.append(carte(niveau, ti, "Activité inhabituelle sur ce compte, qui ne reçoit pas les e-mails.", actions))
    # Le journal désactivé est un problème technique (direction seulement), pas une attaque : pas d'alarme pour tous.
    if any(x[0] == "critique" and x[1] != securite.TITRE_JOURNAL_INACTIF and not securite.sans_boite_(x[4], sans_boite)
           for x in an.alertes):
        anonymes.append(carte("attention", "Tentatives de connexion suspectes détectées",
                              "L'équipe technique vérifie.",
                              ["Si vous avez du mal à vous connecter ou recevez une demande inhabituelle, prévenez l'équipe technique.",
                               "Ne communiquez jamais votre mot de passe, même à quelqu'un qui se présente comme du support."]))
    tuiles_tous = [t if t["l"] != "Alertes" else {"l": "Alertes", "v": len(anonymes), "alerte": False} for t in tuiles]
    tpl = env.get_template("securite.html.j2")
    versions = {
        "tous": (tpl.render(**commun, tuiles=tuiles_tous, alertes=anonymes, direction=False, comptes=[], admin=[]),
                 s["destinataires_tous"]),
        "direction": (tpl.render(**commun, tuiles=tuiles, alertes=alertes, direction=True, comptes=comptes, admin=an.admin),
                      s["destinataires_direction"]),
    }
    sujet_base = f"[Sécurité SAE] {maintenant:%d/%m} {maintenant:%Hh} — {titre_c}"
    out = RACINE / cfg["stockage"]["dossier_sortie"]
    out.mkdir(exist_ok=True)
    for nom, (html, dest) in versions.items():
        (out / f"securite-{nom}-{maintenant:%Y-%m-%d-%H%M}.html").write_text(html, encoding="utf-8")
    log.info("Période %s → %s : %s connexions, %s échecs, %s alertes", debut, maintenant, an.connexions, an.echecs, len(an.alertes))
    if a.apercu:
        log.info("Aperçus écrits dans %s", out)
        return 0
    mail = dict(cfg["email"], expediteur=s.get("expediteur", cfg["email"]["expediteur"]), repondre_a=s.get("repondre_a"),
                flux="securite_sae", copie=[])
    for nom, (html, dest) in versions.items():
        if not dest:
            continue
        sujet = sujet_base + (" · détail des connexions" if nom == "direction" else "")
        if nom == "direction" and an.alertes and any(x[0] == "critique" for x in an.alertes):
            sujet = "⚠ " + sujet
        to = [x.strip() for x in a.test_dest.split(",")] if a.test_dest else dest
        if a.demo:
            sujet = "[DÉMO] " + sujet
        lignes_al = "".join(f"\n\n[{al['etiquette']}] {al['titre']} — {al['texte']}" + "".join(f"\n  → {x}" for x in al["actions"])
                            for al in (alertes if nom == "direction" else anonymes))
        texte = f"{commun['titre']}\n\nConseil : {titre_c} — {texte_c}\n\n{an.connexions} connexions, {an.echecs} échecs {periode}.{lignes_al}\n\n—\nConçu et développé par Team Tech · CEIBA Analytics"
        rid = envoi.envoyer(mail, sujet, html, texte, {}, f"{cle}-{nom}" + (f"-{datetime.now():%H%M%S}" if essai or a.forcer else ""),
                            to)
        log.info("Version %s envoyée à %s (Resend %s)", nom, ", ".join(to), rid)
    if not essai:
        store.noter_envoi(cle, "", sujet_base)
    return 0


if __name__ == "__main__":
    sys.exit(main())
