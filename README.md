# Dédupliquer prudemment sur APFS

`apfs_dedupe.py` remplace des fichiers strictement identiques par des clones
APFS. Ce ne sont pas des hard links : chaque chemin conserve son inode et une
écriture ultérieure devient privée par copy-on-write. Supprimer un chemin ne
supprime donc pas l'autre fichier.

## Usage conseillé

Fermez les éditeurs, builds, synchronisations cloud et conteneurs qui utilisent
l'arborescence, puis lancez directement la déduplication :

```zsh
python3 apfs_dedupe.py "$HOME/Documents/GITs"
```

Vous pouvez aussi dédupliquer à travers plusieurs dossiers explicitement :

```zsh
python3 apfs_dedupe.py "$HOME/Documents/GITs" "$HOME/Music" "$HOME/Photos"
```

Les chemins doivent tous être sur le même volume APFS. Si un chemin est contenu
dans un autre, il est ignoré avec un avertissement visible. Le journal d'état
par défaut est créé sous le premier chemin passé. `recover` doit recevoir les
mêmes chemins que l'exécution interrompue.

La progression du parcours, du hachage, de la comparaison puis des
remplacements s'affiche directement dans le terminal sur la sortie d'erreur
standard. `apply` n'écrit pas de rapport JSON à la fin : même après `Ctrl-C`,
il affiche seulement un bilan court avec les compteurs. Cela évite de déverser
les milliers de chemins d'un grand arbre dans le terminal.

Pour obtenir seulement un rapport, sans aucun remplacement :

```zsh
python3 apfs_dedupe.py audit "$HOME/Documents/GITs" "$HOME/Music" > audit.json
```

Les sous-commandes `apply` et `recover` restent disponibles, mais `apply` ne
demande plus `--confirm`. Un dossier nommé exactement `audit`, `apply` ou
`recover` doit être passé avec `./` ou un chemin absolu.

Le journal privé `TARGET/.apfs-dedupe-state/` n'existe que pendant une
exécution réussie et est supprimé juste après. Il est conservé seulement après
une interruption, une erreur ou un nettoyage impossible. Pour conserver des
journaux volontairement, fournissez un répertoire explicite :

```zsh
python3 apfs_dedupe.py "$HOME/Documents/GITs" --state-dir "$HOME/Library/Logs/apfs-dedupe"
```

Pendant la phase d'application, un unique `Ctrl-C` demande un arrêt différé :
la transaction en cours se termine d'abord, puis le programme affiche
`application interrompue proprement` et retourne le code 130. Si le journal
par défaut ne contient plus aucune transaction en attente, il est supprimé
automatiquement.

Après un arrêt forcé, un crash, ou une interruption produite par une ancienne
version, ne supprimez jamais un fichier temporaire à la main avant d'avoir
tenté :

```zsh
python3 apfs_dedupe.py recover "$HOME/Documents/GITs" "$HOME/Music"
```

`recover` ne retire un temporaire que si le contenu, les métadonnées et les
chemins journalisés correspondent encore exactement. Si la cible a changé, il
refuse volontairement et conserve l'original temporaire. Il enlève aussi un
ancien journal par défaut qui prouve déjà qu'une exécution s'est terminée sans
transaction en attente.

## Performance

La sûreté stricte a un coût : pour chaque groupe de doublons potentiel, le
programme lit les données pour le SHA-256 puis les compare octet par octet. Une
première exécution sur plusieurs gigaoctets d'audio est donc bornée par le débit
réel du disque. Le scan lit un fichier à la fois par défaut, pour le SHA-256
puis la comparaison octet à octet. Les écritures APFS, les contrôles `lsof` et
les transactions restent strictement séquentiels.

Vous pouvez demander jusqu'à huit lectures en parallèle avec `--workers`, mais
augmentez cette valeur seulement après un benchmark sur le disque concerné :
elle peut ralentir le scan au lieu de l'accélérer.

```zsh
python3 apfs_dedupe.py "$HOME/Documents/GITs" --workers 1
```

Les clones déjà présents sont détectés avant les rehashages et appels `lsof` de
la phase d'écriture ; une seconde exécution reste un scan intégral, mais évite
cette troisième lecture inutile.

La progression d'application affiche séparément les clones terminés, les
clones déjà présents et les remplacements refusés. Un refus de métadonnées est
détecté avant les contrôles `lsof` et le rehashage complet du temporaire : il
reste sûr, mais peut indiquer que cette famille de fichiers n'est pas clonable
de manière transparente sur cette version de macOS.

Quand l'unique incompatibilité vérifiée est l'ajout de
`com.apple.provenance`, le clone peut être accepté pour des fichiers ordinaires
non exécutables. Cette exception ne couvre ni la suppression ni le remplacement
de cet attribut, et tous les autres xattrs, ACL, droits, dates et flags restent
strictement comparés. Les refus de provenance sur les fichiers protégés sont
mémorisés uniquement pendant l'exécution pour la même signature d'attributs
étendus. Avant d'ignorer une cible depuis ce cache, le script la reclassifie :
un fichier ordinaire n'est donc jamais écarté à cause d'un refus observé sur un
exécutable.

## Protections mises en œuvre

- SHA-256 stable puis comparaison octet à octet, jamais le hash seul.
- Uniquement fichiers réguliers du même système de fichiers ; les liens
  symboliques, hard links existants, fichiers sparse, compressés APFS,
  dataless, points de montage et noms contenant une fin de ligne sont ignorés.
- Refus en écriture si `lsof` voit le fichier ouvert, ou si son inode, sa taille,
  son horodatage ou son hash a changé depuis le scan.
- Création par `fclonefileat`, suivie de la preuve APFS que tous les blocs sont
  effectivement partagés. Un clone non traçable est refusé.
- Métadonnées de la cible restaurées et comparées : droits, UID/GID, flags,
  dates, ACL et xattrs, y compris resource fork.
- L'ajout seul de `com.apple.provenance` peut être toléré uniquement pour deux
  fichiers ordinaires non exécutables. Le contrôle refuse les bits exécutables,
  shebangs, en-têtes Mach-O, ELF et PE, archives de bibliothèques, xattrs
  `com.apple.cs.*`, les bundles (`.app`, `.framework`, `.bundle`, extensions)
  et les bibliothèques ou objets natifs (`.dylib`, `.so`, `.node`, `.a`, etc.).
  Avant chaque exception, l'identité de la source est comparée à celle du scan ;
  la même règle est journalisée et revalidée pendant `recover`.
- `Ctrl-C` différé entre deux transactions : aucun échange atomique n'est
  abandonné au milieu de son contrôle.
- Échange atomique par `renameatx_np(RENAME_SWAP)` : l'ancien fichier reste à
  côté jusqu'aux vérifications de contenu et de métadonnées.
- La cible, le clone temporaire et leur répertoire restent ouverts par
  descripteur pendant toute la transaction. Le chemin courant du répertoire est
  revérifié juste avant l'échange ; rollback et nettoyage utilisent le
  descripteur, jamais un chemin qui pourrait avoir été recréé ailleurs.
- `recover` repart d'un descripteur de la racine, ouvre chaque répertoire avec
  `O_NOFOLLOW` et supprime le temporaire relativement au répertoire vérifié. Un
  symlink intermédiaire ou un déplacement hors de la racine provoque un refus.
- En cas de faute après l'échange, rollback seulement si la cible est encore
  exactement le clone installé par le script. Si un autre processus l'a
  modifiée, aucune restauration destructive n'est tentée.

## Limites importantes

Un système de fichiers ne fournit pas de compare-and-swap atomique sur le nom
d'un fichier. Aucun outil ne peut donc garantir la sûreté face à un processus
non coopératif qui modifierait le fichier ou déplacerait son répertoire dans la
minuscule fenêtre entre le dernier contrôle et le renommage. Les descripteurs
empêchent de viser un répertoire leurre et les contrôles détectent les
déplacements avant et après l'échange, mais cette micro-fenêtre ne peut pas être
supprimée par une API utilisateur. La règle d'exploitation reste : exécuter le
script sur une arborescence inactive, après une sauvegarde Time Machine récente.

Ne ciblez pas le disque Time Machine, `Docker.raw`, les volumes Docker nommés,
ni les stockages gérés par une application. Pour Docker Desktop, ce mécanisme
est prévu uniquement pour des bind mounts ordinaires d'un dossier hôte APFS ;
les synchronized file shares et le stockage interne de Docker ne sont pas des
cibles prises en charge.

Sur les versions récentes de macOS, un nouveau clone peut recevoir l'attribut
système protégé `com.apple.provenance`. Le programme ne le supprime jamais et
ne désactive ni SIP ni les contrôles de contenu, copy-on-write, rollback,
journal ou `lsof`. Seul son ajout, lorsqu'il était absent de la cible, est admis
dans le périmètre étroit décrit ci-dessus. Un fichier texte sans bit exécutable
ni shebang, par exemple `.js` ou `.php`, reste volontairement admissible même
s'il pourrait être passé explicitement à un interpréteur. C'est le compromis
nécessaire pour dédupliquer les dépendances et sources ordinaires ; les scripts
exécutables, bundles et composants natifs restent exclus de cette exception.

## Campagne d'intégration isolée

Le script suivant crée une image APFS jetable de 1 Gio, y copie deux fois un
petit dépôt Git octet par octet, mesure le gain d'espace et lance les tests de
copy-on-write, rollback, récupération et Docker :

```zsh
tests/run_apfs_integration.sh /chemin/vers/un/petit/depot-git
```

Il exige que Docker soit joignable et utilise `alpine:3.21` par défaut. Vous
pouvez fournir une image locale compatible avec `sh` :

```zsh
APFS_DEDUPE_DOCKER_IMAGE=alpine:3.21 tests/run_apfs_integration.sh /chemin/vers/depot
```

La source Git est contrôlée avant et après le test. Les seules écritures de la
campagne sont dans l'image APFS temporaire, détachée et supprimée au nettoyage.
Le cas Docker emploie un second répertoire APFS temporaire sur l'hôte : Docker
Desktop peut conserver un descripteur virtiofs sur une image APFS bind-mountée,
ce qui empêcherait son détachement propre.
