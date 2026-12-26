# Historique des versions

Les notes sont ajoutées sous « Non publié » au fil des commits. `scripts/release.sh`
crée ensuite la section datée de la release, avec une version au format `YYYY.W.N`
(année ISO, semaine ISO, numéro de release dans la semaine). Une release sans note
est refusée.

## [Non publié]

## [2026.52.9] — 2026-12-26

- Nouveau plugin MangaFire 1.0.0 : catalogue, chapitres en six langues (français et anglais par défaut) et téléchargement depuis le lecteur public. Demande une version de Panel qui sait lire les pages dessinées en JavaScript (2026.52.88 ou plus récente).

## [2026.52.8] — 2026-12-26

- Atsumaru 1.1.0 : la liste « Authorized Works » disparaît, toutes les séries du catalogue peuvent être téléchargées. La source est aussi proposée pour toutes les séries de la bibliothèque qu’elle connaît.

## [2026.52.7] — 2026-12-26

- MangaDex 1.0.3 : les pages sont de nouveau lues avec le client HTTP, comme le reste de son API. Avec Chrome, une partie des chapitres échouait en 404. Demande Panel 2026.52.87 ou plus récent.

## [2026.52.6] — 2026-12-26

- Les sources web et les images de MangaDex passent par Chrome. Ces versions doivent être installées avec un Panel qui fournit le nouveau transport navigateur.

## [2026.52.5] — 2026-12-26

- Les identifiants des sources utilisent le suffixe `_source`. Panel migre les installations existantes.

- Chaque plugin fournit ses descriptions dans les sept langues de Panel pour le Marketplace.
- La source « MangaDex (chapters) » s’appelle désormais « MangaDex ».

## [2026.52.4] — 2026-12-26

- Dépôt de développement : `index.dev.json` liste les plugins tels qu’ils sont sur `main` du Forgejo, pour les essayer dans Panel sans publier de release sur GitHub. Il est régénéré à chaque release et ne part pas vers GitHub.

## [2026.52.3] — 2026-12-26

- Prowlarr 1.1.0 : le plugin s’appelle « Prowlarr » et télécharge aussi avec Transmission, Deluge 2 ou rTorrent, en plus de qBittorrent. Les réglages existants sont repris.

## [2026.52.2] — 2026-12-26

- Les sources sortent de Panel et arrivent ici : MangaDex (chapitres), WEBTOON, ONO, MangaDraft, SushiScan, Atsumaru, Prowlarr, OPDS et import local.

## [2026.52.1] — 2026-12-26

- Création du dépôt : structure `plugins/<id>/`, index généré, contrôles et publication sur GitHub. Aucun plugin pour l’instant.
