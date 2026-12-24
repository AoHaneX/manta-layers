# Interface MCP et ligne de commande

Manta Layers livre, à côté de l'application, un petit programme **sans fenêtre** : `mcp\mantalayers-mcp.exe`. Il offre aux
assistants IA (par MCP) et aux scripts (par la ligne de commande) les mêmes 19 outils pour inspecter, modifier par lot,
prévisualiser et exporter des projets `.manta`, avec le modèle, la lecture/écriture de fichiers et le moteur de rendu de
l'éditeur : un assistant voit exactement ce que vous verriez.

Il n'ouvre aucun port réseau, ne se connecte à rien, n'exécute aucune commande et n'écrit **jamais** par-dessus un projet
existant. Les projets produits s'ouvrent et se modifient normalement dans Manta Layers.

Pour piloter Manta Layers depuis un assistant sans configurer ce serveur à la main, utilisez le connecteur `manta-layers`
de **ReefKit Tools** (outils `mantalayers_*`) : il trouve l'exécutable, applique vos dossiers autorisés et la lecture seule.

## Lancer le serveur ou la commande

```powershell
# Version
.\mcp\mantalayers-mcp.exe --version
# Serveur MCP (entrée/sortie standard), dossiers autorisés en lecture et en écriture
.\mcp\mantalayers-mcp.exe --allow-dir "C:\Projets\Manta"
# Lecture seule
.\mcp\mantalayers-mcp.exe --allow-dir "C:\Projets\Manta" --read-only
# Ligne de commande : liste, schémas, appel d'un outil
.\mcp\mantalayers-mcp.exe tools [--schema]
.\mcp\mantalayers-mcp.exe --allow-dir "C:\Projets\Manta" call mantalayers_inspect_project --args '{"source":"C:\\Projets\\Manta\\Projet.manta"}'
```

En développement : `python -m app.assistant …` (mêmes options).

| Option | Effet |
|---|---|
| `--allow-dir D` | dossier lu **et** écrit (répétable) |
| `--input-dir D` / `--output-dir D` | dossier en lecture seule / en écriture seule |
| `--read-only` | aucun outil d'écriture, listé ou accepté |
| `MANTALAYERS_MCP_ALLOWED_DIRS`, `_INPUT_DIRS`, `_OUTPUT_DIRS` | mêmes réglages par variables d'environnement (séparateur `;`) |

Sans dossier, le serveur est en **lecture seule et ne lit rien**. Seul l'utilisateur règle ces options : aucun outil ne peut
les modifier. La sortie standard ne porte que le protocole ; les journaux vont sur la sortie d'erreur.

Codes de sortie de `call` : 0 succès, 6 paramètres invalides, 3 permission refusée, 2 dossier de démarrage invalide, 1 autre échec.

## Conventions

- Coordonnées en **pixels du document**, origine en haut à gauche, `x` vers la droite, `y` vers le bas.
- La position `x, y` d'un calque est son coin haut-gauche avant rotation, qui est aussi le pivot. Rotation en degrés, sens horaire.
- Les **limites visuelles** (`bounds`) sont la boîte alignée sur les axes du calque *après* échelle, symétries et rotation : c'est
  elle qu'utilisent l'ajout, le déplacement, l'alignement et le placement.
- Ancres : `top_left`, `top`, `top_right`, `left`, `center`, `right`, `bottom_left`, `bottom`, `bottom_right`.
- Les calques se désignent par **identifiant stable** (les noms ne sont pas uniques). Dans un lot, `ref` nomme un calque créé et
  `@ref` le désigne dans les opérations suivantes.
- Couleurs `#RRGGBB` ; la transparence passe par l'opacité du calque.
- Un calque verrouillé refuse toute modification, comme dans l'éditeur ; les proportions verrouillées sont respectées ; les
  membres d'un dossier restent contigus.

## Les outils

**Lecture** (toujours disponibles)

| Outil | Rôle |
|---|---|
| `mantalayers_info` | version, dossiers autorisés, limites, opérations, règles : à appeler en premier |
| `mantalayers_describe_operations` | catalogue compact des 34 opérations et des conventions |
| `mantalayers_inspect_project` | canevas, fond, nombre de calques et de dossiers, animations, empreinte du fichier |
| `mantalayers_list_layers` | calques paginés (`offset`, `limit`, `kind`, `name_contains`) avec limites visuelles |
| `mantalayers_get_layer` | propriétés complètes de 20 calques au plus (transformation, texte, forme, image, animation, retouches) |
| `mantalayers_validate_project` | images illisibles, ressources et polices manquantes, calques hors canevas, noms en double, ancien format |
| `mantalayers_analyze_layout` | débordements du canevas, chevauchements (informatifs), marges, avec ou sans lot non enregistré |
| `mantalayers_measure_text` | taille d'un texte avec la police réelle, avant de l'ajouter |
| `mantalayers_inspect_animation` | calques animés, images, durées |
| `mantalayers_plan_changes` | valide un lot **sans rien écrire** et renvoie son résultat prévu et l'empreinte du plan |
| `mantalayers_render_preview`, `_render_layer`, `_render_region` | image PNG (1024 px par défaut, 2048 au plus), y compris pour un lot non enregistré, avec damier, blanc, noir ou transparence |

**Écriture** (absents en lecture seule ; décrivent seulement ce qu'ils feraient tant que `confirm` n'est pas `true`)

| Outil | Rôle |
|---|---|
| `mantalayers_apply_changes` | applique un lot dans un **nouveau** `.manta` (`<nom>-v2.manta` par défaut) ; exige l'empreinte du projet source |
| `mantalayers_create_project` | crée un projet (taille, fond, modèle, opérations initiales) |
| `mantalayers_save_preview` | écrit l'aperçu (calque, zone ou document) dans un nouveau PNG |
| `mantalayers_export_project` | PNG, JPEG, WebP, GIF animé ou APNG |
| `mantalayers_export_layers` | un fichier par calque (100 au plus) |
| `mantalayers_generate_variants` | jusqu'à 10 variantes indépendantes d'un modèle, chacune dans son `.manta` (et son PNG au choix) |

### Les opérations d'un lot

Images : `add_image` (PNG, JPEG, WebP, BMP, GIF et APNG animés), `add_animation` (2 à 120 images), `replace_image`,
`trim_transparent`, `remove_color` (fond de couleur unie, avec tolérance et adoucissement), `replace_color`.
Texte, toujours modifiable : `add_text`, `add_title`, `add_caption`, `add_bullets`, `update_text`, `replace_text`.
Formes : `add_shape` (rectangle, ellipse, polygone, ligne, flèche, bulle, pensée, bannière), `add_line`, `connect` (relie deux
calques par leurs bords), `add_frame`, `add_backdrop` (fond noir semi-transparent derrière du texte), `update_shape`.
Calques : `duplicate_layer`, `update_layer`, `move`, `resize`, `rotate`, `reorder`, `delete_layers`, `set_canvas`.
Mise en page : `align`, `distribute`, `place`, `fit_in_box`. Dossiers : `create_folder`, `update_folder`, `dissolve_folder`, `move_folder`.

Toute propriété inconnue est refusée. Un lot compte 200 opérations au plus et s'arrête à la première erreur : **rien n'est alors
écrit**. Les identifiants créés sont déterministes pour un même projet et un même lot.

## Le chemin habituel : inspecter, planifier, voir, appliquer, exporter

1. `mantalayers_inspect_project` puis `mantalayers_list_layers` : comprendre le projet.
2. Écrire le lot ; `mantalayers_plan_changes` le vérifie et donne `plan_sha256` et l'empreinte du projet source.
3. `mantalayers_render_preview` avec **le même lot** : voir le résultat sans rien enregistrer ; `mantalayers_analyze_layout`
   signale débordements et chevauchements.
4. Montrer le plan à l'utilisateur et attendre son accord.
5. `mantalayers_apply_changes` avec `confirm=true`, l'empreinte du projet source et celle du plan : un nouveau `.manta` est écrit, relu et
   comparé. S'il y a un doute (délai, réponse perdue), ne **jamais** réappliquer sans refaire le plan : l'empreinte source et le nom
   de sortie libre évitent d'écraser quoi que ce soit.
6. `mantalayers_export_project` pour l'image finale ; ouvrir le `.manta` dans Manta Layers pour la suite.

`confirm=true` n'est **pas** la preuve d'un accord humain : la vraie protection, ce sont la lecture seule et les dossiers
autorisés que vous réglez.

## Exemples de demandes en langage naturel

Un assistant branché sur ces outils comprend, par exemple :

1. « Que contient `Projet-MCP.manta` ? » → `inspect_project`, `list_layers`.
2. « Crée un visuel 1600 × 900, fond bleu nuit, avec mon logo en haut à gauche et le titre “Nouveauté” centré. » → `create_project` avec `add_image` et `add_title`.
3. « Ajoute un câble entre le logo ReefKit et l'emblème ReefKit Tools. » → `connect`.
4. « Entoure la prise d'un cadre bronze transparent. » → `add_frame` (`color`, `fill` et opacité).
5. « Écris “MCP / CLI” au-dessus du câble. » → `add_text` ou `add_caption`, avec `measure_text` pour la taille.
6. « Relie la prise aux trois logos d'assistants par des lignes. » → trois `connect` (avec `arrow`).
7. « Mets la liste des fonctions à côté de chaque mascotte, sur un fond noir semi-transparent. » → `add_bullets` et `add_backdrop`.
8. « Aligne les quatre mascottes sur la même ligne et répartis-les régulièrement. » → `align`, `distribute`.
9. « Remplace “2025” par “2026” dans tous les textes. » → `replace_text`.
10. « Montre-moi le résultat avant d'enregistrer. » → `render_preview` avec le lot.
11. « Y a-t-il quelque chose qui dépasse ou qui se chevauche ? » → `analyze_layout`.
12. « Enlève le fond uni de cette image et recadre les marges transparentes. » → `remove_color`, `trim_transparent`.
13. « Exporte en PNG, et l'animation en GIF. » → `export_project` (`png`, `gif`).
14. « Génère une carte par prénom de cette liste à partir du modèle. » → `generate_variants`.
15. « Range les calques du cadre dans un dossier “Câblage”. » → `create_folder`.

## Ce que cette interface ne fait pas

- **Pas de génération d'image par IA** : une illustration complexe (un câble en pixel art steampunk, par exemple) doit être fournie
  comme PNG transparent dans un dossier autorisé, puis importée. Le serveur ne produit que des formes vectorielles simples,
  des lignes, des cadres et du texte.
- **Pas de détourage par IA** : seul le retrait d'une couleur unie est proposé ; aucun modèle n'est jamais téléchargé.
- **Pas de police installée ni téléchargée** : si une police manque, le texte est rendu avec une police de remplacement et un
  avertissement le dit (`validate_project`, `get_layer`).
- **Pas d'animation par images clés** : les calques animés jouent leur propre séquence ; on peut en composer une à partir de 2 à
  120 images.
- **Pas de modification d'un projet existant** : toujours un nouveau fichier. Pas de projet ouvert dans l'éditeur ni de copie de
  récupération touchés.
- **Pas de réseau, de commande, de script** ; pas d'accès hors des dossiers autorisés.

## Limites

200 opérations et 500 calques ajoutés par lot, 60 images importées par lot (100 Mo chacune), canevas de 16 384 px de côté et
120 millions de pixels, rendu et export de 64 millions de pixels, aperçu de 2048 px et 1,5 Mo, 10 000 calques par projet,
projet de 1 Go et 30 000 entrées d'archive au plus, 120 images composées, 600 images d'export animé, 10 variantes, 100 calques exportés.
Une archive `.manta` piégée (doublons, noms dangereux, chiffrée, taille décompressée excessive) est refusée avant lecture.

## Tests

`tests\test_assistant.py` (service, lots, sécurité, rendu, exports, archives, scénario de référence, CLI) et
`tests\test_assistant_stdio.py` (vrai serveur en entrée/sortie standard). Avec `MANTALAYERS_MCP_EXE=<chemin de l'exe>`, les tests
stdio tournent contre l'exécutable compilé. `packaging\verify_mcp.py` fait la même vérification sur l'archive portable.
