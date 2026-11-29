# OpenCode Meter

> **English.** KDE Plasma 6 widget that tracks your **OpenCode Go** quota and helps
> you stay on budget until the reset. The panel pill shows today's budget usage;
> click for the monthly quota, end-of-month projection, per-model and per-project
> breakdown and weekly profile. Install commands below are shell-based and
> language-independent.

Widget KDE Plasma 6 pour suivre ton quota **OpenCode Go** et tenir jusqu'au reset.

La pilule du panneau affiche la part du **budget du jour** déjà consommée. Un clic
ouvre le détail : quota mensuel, projection de fin de mois, répartition par modèle
et par projet, profil hebdomadaire.

![Pilule dans le panneau](docs/panel.png)

![Popup du widget](docs/popup.png)

## Ce que ça fait

- **Pilule** : `64 %` = part du budget du jour utilisée. `100 %` signifie que tu es
  pile dans les temps. Vert jusqu'à 100 %, ambre de 100 à 125 %, rouge au-delà :
  tant que le budget du jour est respecté, rien ne passe en alerte.
- **Quota réel** : interroge l'API OpenCode Go (fenêtres 5 h, semaine, mois) avec
  les vrais pourcentages et les vrais resets.
- **Budget du jour** : le quota restant est réparti sur les jours qui restent, en
  tenant compte de tes habitudes (semaine plus chargée que le week-end). Un
  dépassement n'est pas ponctionné d'un coup : il se rattrape par petites touches
  sur tous les jours restants, et le coût par jour est affiché.
- **Projection** : informative seulement (pourcentage au reset, date de
  saturation). Elle n'allume aucune alerte si le budget du jour est tenu.
- **Où part le quota** : répartition des tokens sur 30 jours, par modèle ou par
  projet (les worktrees T3 sont regroupés avec leur projet).
- **Profil** : consommation moyenne par jour de semaine, nombre de jours actifs,
  écart week-end.
- **Notifications** : une alerte KDE par jour maximum, uniquement si le budget du
  jour est dépassé (ou le quota épuisé).
- **Résumé quotidien** : à 0 h 15, un mail récapitule la journée écoulée (tokens,
  comparaison à tes habitudes, part des modèles gratuits, modèles et projets du
  jour, budget de demain). Il ajoute une **journée de dev** : fils T3 et runs,
  lignes commitées, commits, PR ouvertes et mergées, issues ouvertes et fermées. Il est
  produit par un serveur à partir du `usage.json` et du `dev.json` poussés par le
  PC, donc il arrive même si le PC est éteint.
- **CLI** : `opencode-meter` affiche les mêmes données dans le terminal.

## Prérequis

- KDE Plasma 6 (testé sur 6.8, Wayland)
- Python 3.11 ou plus
- `systemd --user`, `kpackagetool6`, `gdbus` (ou `kdialog`) pour les notifications
- OpenCode configuré avec un compte `opencode-go`
  (clé dans `~/.local/share/opencode/account.json`)

## Notes

- **Dépendance fragile.** Le widget lit l'endpoint non documenté
  `opencode.ai/zen/go/v1/usage` et le schéma de `account.json`. Si OpenCode
  change l'un ou l'autre, le widget casse. Les contributions pour adapter sont
  bienvenues.
- **Données.** Tout reste en local (`~/.cache/opencode-meter`). Aucune donnée
  n'est envoyée ailleurs que vers l'API OpenCode officielle.

## Installation

```bash
git clone https://github.com/MattiaPARRINELLO/opencode-meter.git
cd opencode-meter
./install.sh
```

Le script installe le collecteur dans `~/.local/lib/opencode-meter`, crée la
commande `~/.local/bin/opencode-meter`, active un timer systemd utilisateur
(relevé toutes les 10 minutes) et installe le plasmoid.

Pour finir : clic droit sur le panneau, **Ajouter des widgets**, puis
**OpenCode Meter**.

## Distribution

- **Installation recommandée** : `./install.sh` (collecteur, timer systemd, plasmoid).
- **Archive `.plasmoid`** : `./scripts/package.sh` produit `dist/opencode-meter-<version>.plasmoid`,
  utilisable pour la KDE Store. L'archive embarque les chemins standards
  (`~/.cache/opencode-meter/usage.json`, `~/.local/bin/opencode-meter`).
- **Désinstallation** : `./uninstall.sh`.

## Utilisation

```bash
opencode-meter            # tableau lisible
opencode-meter --json     # JSON complet
opencode-meter --notify   # relevé + notification éventuelle
```

Le widget se rafraîchit seul. Le bouton **Rafraîchir** du popup force un relevé
immédiat.

## Source vérifiée (go/status)

Par défaut, le collecteur interroge `opencode.ai/zen/go/v1/usage` (pourcentages).
Si tu configures les cookies de session Console, il utilise en priorité
`opencode.ai/console/api/go/status`, qui donne les **coûts exacts en microcents**
(utilisé/limite) et calibre le pourcentage avec la vraie valeur.

Configuration (une fois) :

```bash
opencode-meter --setup-cookies
```

Les cookies sont stockés dans `~/.cache/opencode-meter/console_cookies.json`
(mode 0600). Tu peux aussi les fournir via les variables d'environnement
`OPENCODE_CONSOLE_COOKIE` et `OPENCODE_CONSOLE_ORG`.

Sans cookies, le comportement reste celui de l'API usage (pourcentages), identique
aux meters officiels.

## Modèles gratuits

Les modèles suffixés `-free` (beam-free, hungerg-free, …) ne coûtent rien et ne
comptent pas dans le quota OpenCode Go. Le collecteur les exclut de tous les
calculs de consommation (tokens, modèles, projets, budget du jour) et calcule à
part leur part dans tes tokens.

## Résumé quotidien par mail

`collector/report.py` lit `usage.json` et rend un récapitulatif de la veille en
texte et en HTML : tokens facturés, comparaison à ta moyenne 7 jours et à ton jour
de semaine type, part des modèles gratuits, quota du mois, modèles et projets du
jour, heures de pointe, budget d'aujourd'hui et de demain.

Pour l'envoyer depuis un serveur (donc même PC éteint) :

1. autoriser le PC à pousser `usage.json` en SSH sans mot de passe vers le serveur ;
2. créer `~/.config/opencode-meter/config.json` :

```json
{"push": {"host": "mon-serveur", "path": "opencode-meter/usage.json"}}
```

3. déposer `report.py` sur le serveur et planifier l'envoi :

```bash
python3 report.py --send --to moi@example.com --from moi@example.com
# crontab : 15 0 * * * /usr/bin/python3 ~/opencode-meter/report.py --send
```

Aperçu local sans envoyer :

```bash
python3 collector/report.py --text            # version texte
python3 collector/report.py --out apercu.html # version HTML
python3 collector/report.py --date 2026-11-28 # un jour précis
```

### Journée de dev

Le bloc « Ta journée de dev » mélange trois sources :

| Donnée | Source | Où |
|---|---|---|
| fils T3, runs, projets, titres | `~/.t3/userdata/statev2.sqlite` | PC |
| commits, lignes +/- et fichiers | `git log --all --numstat` sur les dépôts de `dev.roots` | PC |
| PR, issues, reviews | API GitHub | serveur (token) |

Les lignes ignorent lockfiles, bundles, `vendor/`, `dist/` et autres fichiers
générés, sinon un seul commit de dépendances fausse tout le total. Les dépôts
scannés sont configurables :

```json
{"dev": {"roots": ["~/Documents/dev"], "exclude": ["forks", "archives"]}}
```

Les stats GitHub sont mises en cache par jour dans `github-cache/` et se
désactivent avec `--no-github`. Le token (fine-grained, lecture seule sur
Metadata, Issues et Pull requests) est lu dans `~/opencode-meter/github_token`
ou `GITHUB_TOKEN`. Sans token, le mail garde les sessions et les lignes.

Le script n'utilise que la bibliothèque standard et reste compatible Python 3.9
(celle de la plupart des serveurs). Si `usage.json` est plus ancien que la fin de
la journée (PC éteint avant minuit), le mail le signale et affiche les données
partielles.

## Comment le calcul fonctionne

| Grandeur | Formule |
|---|---|
| rythme observé | écart de pourcentage entre deux relevés de la fenêtre courante (si au moins 6 h d'historique) |
| rythme moyen | pourcentage consommé divisé par les jours écoulés |
| rythme soutenable | pourcentage restant divisé par les jours restants |
| profil hebdomadaire | moyenne de tokens par jour de semaine sur 28 jours, normalisée (1 = journée moyenne) |
| projection pondérée | pourcentage consommé divisé par les jours pondérés écoulés, multiplié par les jours pondérés restants |
| budget du jour | pourcentage restant divisé par les jours pondérés restants, multiplié par le facteur du jour |
| consommation du jour | tokens OpenCode Go du jour multipliés par le ratio pourcentage/tokens de la fenêtre |
| ratio du jour | consommation du jour divisée par le budget du jour |

Le début de chaque fenêtre est déduit du reset : moins 5 h pour la fenêtre 5 h,
moins 7 jours pour la semaine, moins un mois calendaire pour le mois. Sous 5 h
restantes, le rythme soutenable n'est pas affiché (il tend vers l'infini).

Quand 14 jours de données locales existent, la projection n'est plus linéaire :
chaque jour restant est pondéré par ton profil (un samedi creux compte moins qu'un
mardi chargé). Le champ `projection_source` passe alors à `habitudes`.

## Données et vie privée

Tout reste en local :

```
~/.cache/opencode-meter/usage.json       état lu par le widget
~/.cache/opencode-meter/history.sqlite   relevés, pour la courbe
~/.local/share/opencode/opencode.db      lu en lecture seule (tokens)
```

La clé API est lue depuis `account.json` (ou `OPENCODE_GO_API_KEY` si définie).
Elle n'est jamais écrite dans un log ni recopiée dans `usage.json`.

Seule requête réseau : un `GET https://opencode.ai/zen/go/v1/usage` toutes les
10 minutes, avec la clé en en-tête Authorization. Si les cookies Console sont
configurés, un `GET https://opencode.ai/console/api/go/status` est aussi fait
pour calibrer avec les coûts exacts.

## Limites connues

- L'API de quota ne fournit pas d'historique : la courbe se remplit à partir du
  premier relevé (affichée après 3 jours de données).
- Le quota est exprimé en pourcentage, pas en tokens. Les tokens locaux servent
  d'indicateur d'activité et de base aux projections, pas de conversion exacte.
- L'endpoint `opencode.ai/zen/go/v1/usage` n'est pas documenté publiquement. S'il
  change, le widget affiche l'erreur et conserve les dernières données connues.

## Désinstallation

```bash
./uninstall.sh
```

Les données restent dans `~/.cache/opencode-meter`. Supprime le dossier pour tout
effacer.

## Licence

MIT, voir [LICENSE](LICENSE).

## Crédits

Code écrit par un assistant IA (OpenCode, DeepSeek V4.1 Flash), testé et validé sur
la machine de l'auteur.
