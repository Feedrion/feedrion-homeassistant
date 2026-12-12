# Revue indépendante Home Assistant du 12 décembre 2026

Base d1c7f54dccbbc80d2f552dd9c1fcbf5a6601c029. Propositions à valider séparément. Aucune modification du composant. Lecture directe des sources, des règles CLAUDE.md et des contrats de l’API. Aucun rapport antérieur utilisé. Les décisions produit restent applicables, en particulier le masquage, les droits Premium, les clés personnelles et la rotation immédiate. Chemins Python relatifs à custom_components/feedrion.

## Priorités et critères de correction

### HA-01 · P1 conditionnel · Confidentialité des diagnostics

stocks.py L60–76, 126–136 → coordinator.py L217–220 → sensor.py L290. Le texte brut d’une erreur réseau ou d’un message fournisseur peut atteindre un attribut de capteur. Le test montre la propagation d’une valeur fictive à QuoteError. Aucune fuite réelle constatée. Utiliser une liste fermée de codes locaux, traduire côté interface, exclure corps, URL, clés et exception d’origine des journaux diffusés. Vérifier les attributs et l’historique sur erreur simulée. Dans config_flow.py L207–235, ne pas préremplir une clé pour un autre fournisseur. Exiger une nouvelle saisie lors du changement de fournisseur et supprimer la clé si désactivé. Préserver la clé à fournisseur inchangé par une action explicite.

### HA-02 · P2 · Rotation superflue

api.py L170–175, 209–229. Deux requêtes partent avec le même jeton. Si la seconde réponse 401 arrive après la première rotation, stale est lu trop tard. Le test compte deux rotations. Capturer la génération avant chaque envoi, la comparer sous verrou, réutiliser la session sauvée par le premier appel et ne rejouer chaque requête qu’une fois. Maintenir __init__.py L82–87 et 113–117, persistance immédiate sans rechargement. Contrôler aussi le refus définitif avec démarrage de la réauthentification.

### HA-03 · P1 · Déclenchement en double

coordinator.py L135–167 et __init__.py L103–105. Deux polls qui lisent le même curseur publient deux fois le même événement. Un cycle peut dépasser les 60 s du minuteur avec renouvellement et nouvel envoi, chaque requête pouvant durer 30 s. Ignorer le tick si une lecture est en cours, libérer la garde dans finally, annuler ou invalider l’appel lors du déchargement. Valider la page avant de publier, conserver le premier appel sans rattrapage. Ne pas dédupliquer par seul ID d’article, plusieurs alertes distinctes sont possibles. Le test reproduit le chevauchement en mémoire, sans mesurer sa fréquence réelle.

### HA-04 · P2 · Réponse vide ou mal formée

api.py L176–177, 199–205 et coordinator.py L83–122. Un succès illisible devient None, puis state.get échoue hors contrat. Vérifier dictionnaire, liste et champs requis pour chaque lecture, lever FeedrionConnectionError avec motif constant, garder 204 pour les écritures prévues. Préserver le traitement de 401, 402 et du seul 404 optionnel des alertes. Vérifier qu’aucune réponse invalide ne remplace la dernière donnée valide par un état frais.

### HA-05 · P2 · Cours obsolètes et nombres non finis

stocks.py L39–57, coordinator.py L201–221 et sensor.py L263–330. Rejeter NaN et les infinis avec math.isfinite, borner la conversion de timestamp et convertir les erreurs de forme en QuoteError locale. Éliminer les cotations et erreurs des IDs retirés avant toute sortie du cycle. Rendre indisponible une entité retirée comme weather.py L89. Distinguer une liste temporairement indisponible d’une suppression confirmée. Afficher l’âge du dernier succès par titre et son statut périmé.

### HA-06 · P2 · Quota personnel

coordinator.py L176–221. Le compteur est remis à zéro à chaque reconstruction et les titres sont parcourus dans le même ordre. Avec 11 titres EODHD et 10 appels autorisés par jour, le dernier peut ne jamais être servi. Conserver jour UTC, compteur et prochain indice dans le stockage HA, partager le budget entre entrées d’une même clé via une empreinte locale protégée, réserver avant l’appel, conserver le plancher de const.py L30. Vérifier deux redémarrages et deux entrées le même jour, puis le passage à minuit. Limiter le temps passé au premier chargement, actuellement jusqu’à 20 secondes par titre en série avant la création des plateformes. Ne pas relayer les cours via Feedrion.

## Régressions proposées

Fichier tests/test_review.py exécuté sur copie jetable avec Python 3.14.10. Huit échecs cibles et un témoin réussi (unknown). Le test de chevauchement simule deux appels du minuteur. Les tests de cotation isolent le fournisseur. Relancer avec python -m pytest -q tests/test_review.py.

```python
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.feedrion import coordinator as co
from custom_components.feedrion.api import FeedrionClient, FeedrionConnectionError
from custom_components.feedrion.stocks import QuoteError, fetch_quote, parse_twelvedata


async def test_late_401():
    api = FeedrionClient(None, "https://feedrion.example", "old", "fake")
    rotations = []
    started, release = asyncio.Event(), asyncio.Event()

    async def send(method, path, *args, **kwargs):
        if path == "/auth/refresh":
            rotations.append(1)
            return 200, {"access_token": "new", "refresh_token": "next"}
        if api.access_token == "old":
            if path.endswith("/me"):
                started.set()
                await release.wait()
            return 401, {}
        return 200, {}

    api._send = send
    slow = asyncio.create_task(api.me())
    await started.wait()
    try:
        await api.state([])
    finally:
        release.set()
    await slow
    assert len(rotations) == 1


async def test_bad_success():
    api = FeedrionClient(None, "https://feedrion.example", "fake")
    api._send = AsyncMock(return_value=(200, None))
    with pytest.raises(FeedrionConnectionError):
        await api.state([])


async def test_event_overlap():
    hass, entry = Mock(), NS(options={}, entry_id="test")
    started, release = asyncio.Event(), asyncio.Event()

    async def events(cursor, feeds):
        started.set()
        await release.wait()
        return {"cursor": "a2|m0", "events": [
            {"type": "new_article", "article": {"id": 2}}] if cursor == "a1|m0" else []}

    poller = co.FeedrionEvents(hass, entry, NS(events=events))
    poller.cursor = "a1|m0"
    first = asyncio.create_task(poller.poll())
    await started.wait()
    second = asyncio.create_task(poller.poll())
    await asyncio.sleep(0)
    release.set()
    await first
    await second
    assert hass.bus.async_fire.call_count == 1


async def test_private_provider_error():
    session = Mock()
    session.get.side_effect = aiohttp.ClientError("apikey=FAKE_VALUE")
    with pytest.raises(QuoteError) as caught:
        await fetch_quote(session, "twelvedata", "FAKE_VALUE", "TEST")
    assert "FAKE_VALUE" not in str(caught.value)


@pytest.mark.parametrize("price", ["nan", "inf", "-inf", "unknown"])
def test_invalid_quote(price):
    with pytest.raises(QuoteError):
        parse_twelvedata({"close": price})


async def test_removed_stock(monkeypatch):
    monkeypatch.setattr(co, "async_get_clientsession", lambda _: None)
    stocks = NS(enabled=True, provider="eodhd", _day=None, _spent=0,
                data={"gone": 1}, errors={"gone": "old"}, symbols=lambda: [], hass=None)
    result = await co.StocksCoordinator._async_update_data(stocks)
    assert result == {}
    assert stocks.errors == {}
```

## Cartes et automatisations

### HA-07 · P2 · Sélection explicite du compte

frontend/feedrion-cards.js L1312 et 1481 appelle mark_episode_watched et mark_movie_watched sans config_entry_id. services.py L39–48 refuse une action ambiguë quand deux comptes sont chargés. Le bouton redevient actif sans message. Résoudre l’entrée depuis le registre de l’entité affichée, transmettre son ID pour les deux actions, conserver le refus côté serveur et afficher une erreur traduite si impossible. Ne jamais choisir arbitrairement la première entrée. Vérifier deux comptes A et B, carte sur B, seul B reçoit l’action, puis retirer B et vérifier qu’A ne reçoit rien. Même garde pour les sélecteurs de cartes si une entité explicitement choisie disparaît, notamment météo L1558–1561.

### HA-08 · P2 · Prévision tardive

frontend/feedrion-cards.js L1564–1617. Le désabonnement est asynchrone. Un ancien message peut remplacer la prévision du nouveau lieu, un ancien rejet peut effacer _subscribedTo. Capturer une génération par abonnement et l’identité de connexion, invalider à chaque changement et à la déconnexion. Déclencher aussi la réévaluation dans setConfig. Tester deux promesses résolues en ordre inverse et une ancienne notification après déconnexion. Vérifier un seul abonnement courant, aucune prévision de l’ancien lieu. Le cas nécessite un essai du composant dans le navigateur.

### HA-09 · P2 · Plages d’épisodes

frontend/feedrion-cards.js L850–865. Deux épisodes de la même saison le même jour ne sont pas forcément consécutifs. Grouper seulement si les numéros sont entiers et le suivant vaut number_to + 1. Garder l’ordre de diffusion et le jour local. Tests proposés dans tests/js/review.test.cjs, deux échecs et un témoin réussi sous Node 24.22.3.

```javascript
const test = require("node:test");
const assert = require("node:assert/strict");
const cards = require("../../custom_components/feedrion/frontend/feedrion-cards.js");
for (const [numbers, expected] of [[[2, 4], 2], [[2, 3], 1], [[4, 2], 2]]) {
  test("grouping " + numbers, () => {
    const rows = numbers.map(number => ({
      show_id: 1, season: 2, aired: "2026-10-28", number
    }));
    assert.equal(cards.groupUpcoming(rows).length, expected);
  });
}
```

## Relevé des fichiers de la base

Sur copie isolée, Ruff 0.14.0 passe, python -m pytest -q donne 37 succès, node --check et node --test --test-concurrency=1 tests/js/*.test.cjs donnent 11 succès. Couverture combinée instructions et branches de la suite Python initiale de 81 % (917 instructions exécutées sur 1 093). Node local 24 au lieu de 22 en CI. Total distinct des 12 essais proposés, dont 10 échecs cibles. Aucun test sur installation réelle, fournisseur externe, HACS ou hassfest. Vérifications automatiques des ressources, lecture manuelle ciblée du code et des contrats. Pas de validation linguistique ou visuelle exhaustive.

| Fichier du composant | Couverture combinée | Point à préserver ou à vérifier |
|---|---:|---|
| __init__.py | 86 % | Déchargement pendant rotation et requête en cours, version de cache du module JS |
| api.py | 88 % | HA-02 et HA-04, URLs HTTPS uniquement, refuser aussi identifiants intégrés, requête et fragment dans la base |
| calendar.py | 95 % | Deux filtres d’intersection identiques L77 et 103, extraire une fonction. Tester changement d’heure et fin exclusive sur journée entière |
| config_flow.py | 71 % | HA-01. Vérifier session approuvée avec les deux jetons avant L180. En réauthentification confirmer la continuité du compte avec un identifiant opaque stable si fourni par l’API, jamais par nom affiché |
| const.py | 100 % | Limites de 50 flux et 50 articles concordantes avec l’API, maintenir des tests de contrat |
| coordinator.py | 69 % | HA-03 à HA-06. Corriger la documentation des quatre appels, jusqu’à huit lectures par cycle complet. Mesurer la durée par appel avant de regrouper les réponses |
| entity.py | 100 % | Identité par entrée et clé, éviter le renommage massif lors d’une mise à jour |
| sensor.py | 81 % | HA-01 et HA-05. Préserver les listes hors historique L82, tester la disparition des entités dynamiques |
| services.py | 74 % | HA-07. Distinguer saved_pages_limit renvoyé en 402 par la sauvegarde de la perte globale de Premium, proposer une action adaptée au quota |
| stocks.py | 83 % | HA-01, HA-05 et HA-06, identifiant de place boursière préservé |
| todo.py | 78 % | L58, 91, 126 mutualiser contrôle de statut, conversion UID, traduction des erreurs et rafraîchissement après succès. Tester refus et double validation |
| weather.py | 81 % | Vérifier les unités et les prévisions absentes, aligner la disparition du lieu et le comportement de la carte |
| frontend/feedrion-cards.js | Node | HA-07 à HA-09. Isoler formatage, traductions et abonnements en gardant un module distribué sans dépendance. Préserver le balisage constant des logos |
| manifest.json et hacs.json à la racine pour ce dernier | JSON | Vérifier la version minimale 2025.6.0 en plus de la version de test récente, contrôler le nom feedrion.zip |
| services.yaml | YAML | Six opérations, options de compte à conserver pour les appels depuis les cartes |
| strings.json, translations/en.json, translations/fr.json | JSON | 93 chemins terminaux identiques pour chaque traduction. Ajouter les nouveaux messages dans les trois fichiers |
| brand/icon.png, brand/icon@2x.png | Décodage | Les deux images sont lisibles, vérifier rendu clair et sombre |

### Distribution, documentation et tests

- .github/workflows/ci.yml, .github/workflows/release.yml et .github/dependabot.yml. YAML lu. Épingler actions et validateurs par SHA vérifié, garder les mises à jour automatiques, exiger les tests JS avant publication et isoler la signature des étapes qui exécutent les tests. Conserver les exécuteurs hébergés pour les contributions publiques.
- .gitignore, LICENSE, CLAUDE.md, README.md, docs/PUBLISHING.md. Garder exclusions des artefacts, licence et règles de publication. Documenter les limites des listes paginées, les quotas et l’usage à plusieurs comptes. Ajouter la vérification d’installation depuis l’archive signée à la recette.
- pyproject.toml et requirements_test.txt. Cible Ruff 3.13, CI Python 3.14, dépendance de test épinglée. Vérifier ces deux versions pour la compatibilité revendiquée.
- scripts/package.py. Essai local version 0.0.0, 20 entrées et CRC valides. Ajouter comparaison de deux constructions et vérification de la liste d’inclusion avant signature.
- scripts/screenshots/fetch-fonts.sh, scripts/screenshots/package.json, scripts/screenshots/render.mjs. Syntaxe Bash, JSON et Node validée. Figer les empreintes des polices et les dépendances transitives de rendu. Conserver les données inventées.
- docs/images/cards-*.webp (toutes les langues de la base). Contrôle de décodage uniquement, vérifier à l’œil les textes de droite à gauche et le débordement à petite largeur.
- tests/__init__.py et tests/conftest.py. Conserver l’isolation des fixtures, ajouter deux entrées et des réponses différées. tests/test_cards.py et tests/js/cards.test.cjs couvrent l’enregistrement et les aides de présentation, compléter avec le cycle de vie DOM. tests/test_config_flow.py pour la rotation de fournisseur, tests/test_init.py pour la concurrence et le déchargement, tests/test_movies.py pour le ciblage de compte, tests/test_units.py pour les valeurs non finies et les dates.

### Pistes produit après stabilisation

Exposer un diagnostic local facultatif par entrée avec âge du dernier succès, quota restant et statut de connexion, sans contenu de lecture ni secret. Ajouter un aperçu du briefing limité aux titres déjà masqués et une indication explicite si une liste est tronquée. Maintenir les cartes en lecture des entités locales, sans connexion directe au service.

## Complément du 12 décembre 2026 · Reprise et fonctionnement prolongé

### HA-10 · P2 · Avertissement Premium maintenu après rétablissement

coordinator.py L50–60, 83 et 104–112 et __init__.py L96–97. La réparation est inscrite dans le registre HA après un refus 402. Le coordinateur suivant redémarre avec premium_missing faux. Après réponse complète réussie, il ne supprime pas l’avertissement antérieur. Reproduit avec le vrai registre de test, deux coordinateurs et une réponse HTTP simulée. Ne marquer le droit rétabli qu’après un cycle valide. Supprimer alors l’entrée de réparation de façon idempotente pour cet entry_id, sans dépendre du drapeau initial. Nettoyer aussi à la suppression définitive de la liaison. Conserver l’alerte après erreur transitoire et préserver celle d’un deuxième compte.

### HA-06 · Mesure sur deux journées simulées

Avec 11 titres, EODHD et 24 appels horaires, le coordinateur consomme 10 requêtes. Après réinitialisation journalière, il ressert les mêmes titres. Le onzième n’a jamais été demandé. Avec reconstruction du coordinateur à midi, le premier jour atteint 20 appels au lieu des 10 réservés à l’intégration. Les deux tests utilisent une horloge déterministe et ne consomment aucun quota réel. Le scénario de reconstruction s’arrête à la première assertion en échec.

### Tests proposés dans tests/test_review_recovery.py

Trois échecs cibles sur la copie jetable. Ruff sans diagnostic. Exécuter avec python -m pytest -q tests/test_review_recovery.py.

```python
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.helpers import issue_registry
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.feedrion import coordinator as co
from custom_components.feedrion.api import FeedrionPremiumRequired
from custom_components.feedrion.const import DOMAIN


async def test_repair_after_recreation(hass, entry):
    client = AsyncMock()
    client.state.side_effect = FeedrionPremiumRequired(402)
    first = co.FeedrionCoordinator(hass, entry, client)
    with pytest.raises(UpdateFailed):
        await first._async_update_data()
    registry = issue_registry.async_get(hass)
    key = f"premium_required_{entry.entry_id}"
    assert registry.async_get_issue(DOMAIN, key) is not None
    client.state.side_effect = None
    client.state.return_value = {}
    client.articles.return_value = []
    client.alerts.return_value = []
    fresh = co.FeedrionCoordinator(hass, entry, client)
    await fresh._async_update_data()
    assert registry.async_get_issue(DOMAIN, key) is None


@pytest.mark.parametrize("restart", [False, True])
async def test_quote_budget(hass, entry, monkeypatch, restart):
    hass.config_entries.async_update_entry(entry, options={
        "stock_provider": "eodhd", "stock_api_key": "fake",
    })
    state = SimpleNamespace(data=co.FeedrionData(state={
        "personal_stocks": [{"id": str(i)} for i in range(11)]}))
    quote = AsyncMock(return_value=co.Quote(1.0, None, None, None))
    monkeypatch.setattr(co, "fetch_quote", quote)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    clock = SimpleNamespace(now=lambda tz: now)
    monkeypatch.setattr(co, "datetime", clock)
    stocks = co.StocksCoordinator(hass, entry, state)
    for hour in range(24):
        if restart and hour == 12:
            stocks = co.StocksCoordinator(hass, entry, state)
        stocks.data = await stocks._async_update_data()
        now += timedelta(hours=1)
    assert quote.await_count == 10
    await stocks._async_update_data()
    assert len({c.args[-1] for c in quote.await_args_list}) == 11
```

### Complément HA-03 · API et client

Même en sérialisant les polls locaux, deux pages consécutives peuvent transporter le même article si une insertion a lieu pendant la construction de la réponse. Le cas a été reproduit séparément dans le backend sur SQLite et PostgreSQL. Vérifier les deux côtés avec une seule insertion entre lecture du maximum et sélection. Garder deux notifications distinctes si deux alertes légitimes portent sur le même article. Préférer un identifiant d’événement stable fourni par le serveur à une mémoire sans limite des articles reçus.

### HA-01 et HA-05 · Changement de fournisseur et isolation d’une cotation

Le test soumet les options de l’ancien fournisseur avec pour seule modification le nom du nouveau. Le gestionnaire accepte la même clé. Le test vérifie la décision de validation, sans prétendre qu’une clé réelle a été envoyée ou que toutes les interfaces conservent le champ. Retirer la clé des valeurs suggérées, conserver une clé existante uniquement pour son fournisseur, demander une nouvelle valeur en cas de changement. Ne jamais journaliser la valeur ou l’inclure dans un message de validation.

Dans stocks.py L48–57 les deux dates synthétiques hors plage lèvent OverflowError. Un retour fournisseur mal formé peut interrompre les demandes suivantes. Intercepter les erreurs de conversion et de plage au niveau du parseur. Retourner une date inconnue si le prix reste valide, ou une erreur métier générique limitée au titre concerné.

Tests proposés dans tests/test_review_provider.py. Trois échecs cibles supplémentaires.

```python
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.feedrion import config_flow as cf
from custom_components.feedrion.stocks import QuoteError, parse_twelvedata


async def test_key_cannot_follow_provider_change():
    previous = {"stock_provider": "eodhd", "stock_api_key": "fake_A"}
    client = SimpleNamespace(catalog=AsyncMock(return_value={}))
    entry = SimpleNamespace(options=previous, runtime_data=SimpleNamespace(client=client))
    flow = SimpleNamespace(config_entry=entry,
                           async_show_form=lambda **kw: kw,
                           async_create_entry=lambda **kw: kw)
    result = await cf.FeedrionOptionsFlow.async_step_init(
        flow, {**previous, "stock_provider": "twelvedata"})
    assert result.get("errors", {}).get("stock_api_key") == "key_required"


@pytest.mark.parametrize("timestamp", [10**30, -10**30])
def test_bad_timestamp_is_local(timestamp):
    try:
        quote = parse_twelvedata({"timestamp": timestamp, "close": "10"})
    except QuoteError:
        return
    assert quote.as_of is None
```

### HA-11 · P2 · Versions transitives des outils de test

La consultation OSV par nom et version ne remonte pas d’avis pour les deux dépendances npm directes des captures ni pour la référence directe de requirements_test.txt. Sur les 152 distributions de l’environnement Python de test, Home Assistant 2026.10.4 épingle Pillow 12.3.0 et orjson 3.11.9, toutes deux signalées. Exemples à examiner dans la prochaine mise à niveau de la fixture HA : [Pillow GHSA-22hg-r758-rrw9](https://osv.dev/vulnerability/GHSA-22hg-r758-rrw9), corrigé dans 13.0.0 pour cet avis, et [PYSEC-2026-4403](https://osv.dev/vulnerability/PYSEC-2026-4403), [4405](https://osv.dev/vulnerability/PYSEC-2026-4405), [4406](https://osv.dev/vulnerability/PYSEC-2026-4406) pour orjson. Les identifiants peuvent être des alias.

Le manifeste du composant déclare une liste requirements vide et le composant n’importe directement aucune de ces deux bibliothèques. La version installée chez les utilisateurs est inconnue. Mettre à jour la version de pytest-homeassistant-custom-component dans une branche dédiée, vérifier les versions résolues, réinterroger OSV, rejouer les 37 tests initiaux puis HACS et hassfest. Éviter de forcer individuellement une version incompatible avec les contraintes de l’hôte. Vérifier la version réellement déployée avant toute conclusion sur l’exposition.

### Duplication et bilan

Comparaison AST de 144 fonctions du composant. Aucun corps identique d’au moins dix lignes. Les méthodes de todo.py restent des variantes proches. Les points d’entrée de cycle de vie et de configuration apparemment sans appel local sont invoqués par HA. Ne pas les retirer sur une simple recherche de texte. Ce complément porte le total à 11 fiches. Six nouveaux cas de test sur les reprises, quotas et entrées invalides échouent sur les comportements souhaités. Aucun appel à un fournisseur réel.
