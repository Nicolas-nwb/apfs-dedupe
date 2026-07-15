# Repository Guidelines

## Structure du projet

Le dépôt reste volontairement compact. `apfs_dedupe.py` contient toute l’implémentation et le point d’entrée CLI (`audit`, `apply`, `recover`). `tests/test_apfs_dedupe.py` regroupe les tests `unittest`; `tests/run_apfs_integration.sh` pilote les essais réels sur un volume APFS jetable. `pyproject.toml` décrit le paquet Python 3.10+ et expose la commande `apfs-dedupe`. Le `README.md` constitue la documentation utilisateur. Il n’existe pas de répertoire d’assets ni de paquet source imbriqué.

## Commandes de développement

- `python3 -m pip install -e .` installe le projet localement et expose la CLI.
- `python3 apfs_dedupe.py audit /chemin` produit un rapport JSON sans modifier les fichiers.
- `python3 -m unittest tests.test_apfs_dedupe` exécute la suite standard.
- `tests/run_apfs_integration.sh /chemin/vers/un/petit/depot` lance la suite complète sur un sparse bundle APFS de 1 Go. Cette commande exige macOS et Docker.

Le dépôt ne configure actuellement aucun linter, formatter ou outil de build dédié. N’ajoutez pas de commande supposée à la procédure de validation.

## Style et conventions de nommage

Suivez le style existant: indentation Python de quatre espaces, annotations de types, fonctions et variables en `snake_case`, classes en `PascalCase`, constantes en `UPPER_SNAKE_CASE`. Les tests utilisent des noms descriptifs `test_<comportement>`, par exemple `test_change_after_scan_fails_closed`. Rédigez les docstrings et commentaires en français. Limitez les changements au comportement demandé et conservez l’approche prudente de refus en cas d’ambiguïté.

## Tests

Ajoutez un test pour toute nouvelle fonctionnalité ou correction. Couvrez en priorité les invariants de sécurité: contenu inchangé, métadonnées préservées, rollback, récupération et absence de mutation lors d’un échec. La suite peut ignorer certains cas hors macOS. Exécutez toujours les tests unitaires avant une PR; utilisez l’intégration APFS pour les changements touchant le clonage, les échanges atomiques ou Docker.

## Commits et pull requests

L’historique privilégie des sujets courts et impératifs, généralement en anglais, comme `Add pyproject.toml with pip install entry point`. Une PR doit expliquer le problème, la solution et les risques pour les données, puis indiquer les commandes de test exécutées. Liez un ticket s’il existe; les captures d’écran ne sont utiles que pour un changement visible de documentation.

## Sécurité

Testez d’abord avec `audit` ou sur des données jetables. Ne lancez jamais `apply` sur Time Machine, `Docker.raw` ou un volume géré. Fermez éditeurs, synchronisations et conteneurs qui utilisent l’arborescence ciblée.
