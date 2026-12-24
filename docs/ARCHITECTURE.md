# Architecture technique de Manta Layers

Note pour les développeurs. L'usage est décrit dans le [README](../README.md) et le [guide d'utilisation](GUIDE.md).

## Principes

- **Modèle séparé du rendu.** Les modules sans Qt (`model.py`, `textpath.py`, `selection.py`, `background.py`) contiennent les données et les calculs. Ils se testent sans interface. `graphics.py` et `window.py` les traduisent en objets Qt.
- **Rien n'est rasterisé définitivement.** Les images sources ne sont jamais réécrites. Remplissages, traits de gomme, masques de calque et formes de texte restent des réglages, rejoués au rendu.
- **Toute modification passe par `QUndoStack`.** `DocumentCommand` (`commands.py`) mémorise un instantané du document avant et après ; les calques, traits et remplissages inchangés sont partagés avec l'instantané précédent (`MainWindow._push`), si bien que l'historique grandit avec les changements et non avec la taille du document. Les instantanés ne sont jamais modifiés : le canvas affiche une copie. `SelectionCommand` mémorise les masques de sélection compressés en PNG.

## Modules

| Module | Rôle | Dépend de Qt |
|---|---|---|
| `model.py` | `Document`, `Layer`, validation et compatibilité des projets | non |
| `textpath.py` | Géométrie des trajectoires de texte : droit, arc, U, U inversé, Bézier ; poignées | non |
| `selection.py` | Masques de sélection : formes, baguette, combinaisons, adoucissement, masques de calque | non |
| `background.py` | Détourage : couleur de fond (sans IA) et modèles ONNX facultatifs, téléchargement explicite | non |
| `storage.py` | Format `.manta` (ZIP + `manifest.json` + PNG non recompressés), écriture atomique vérifiée | non |
| `recovery.py` | Copies de récupération : écriture en arrière-plan, verrous, copies des sessions interrompues | QtCore seulement |
| `export.py` | Écriture de l'image finale ou d'un calque en PNG, JPEG ou WebP | non |
| `templates.py`, `paths.py` | Modèles de projet et d'éléments (extraction, insertion), dossier de données utilisateur, noms de fichiers valides | non |
| `diagnostics.py` | Journal des erreurs (`logs/manta.log`, `crash.log`), `sys.excepthook`, messages Qt ; installé par `main.py` | non (Qt importé à la demande) |
| `imaging.py` | Marges transparentes, grilles et extraction de spritesheets | non |
| `tokens.py` | Composition des tokens de jeu de rôle (portrait, cadres, bordures) | non |
| `builtin_templates.py` | Modèles d'éléments fournis, construits en formes et textes | non |
| `layer_panel.py` | Lignes du panneau des calques : calques cochables et dossiers | oui |
| `shape_item.py`, `shape_panel.py` | Géométrie et rendu des formes vectorielles, leurs propriétés | oui |
| `screen_picker.py` | Pipette sur tout le bureau (captures temporaires par écran) | oui |
| `template_library.py`, `token_dialog.py`, `sprite_dialog.py` | Bibliothèque de modèles, créateur de tokens, découpe de spritesheets | oui |
| `graphics.py` | Item de texte vectoriel, rendu et cache des calques, gomme, exports, ponts Pillow ↔ Qt | oui |
| `canvas.py` | `CanvasView` : vue de la scène, outils souris et clavier, aperçus en direct | oui |
| `background_dialog.py` | Aperçu du détourage, calcul en arrière-plan (`QThread`) | oui |
| `window.py` | `MainWindow` : état, installation du document, propriétés, historique (`mutate`, `_push`), calques simples, fermeture | oui |
| `commands.py` | `DocumentCommand`, `SelectionCommand` : étapes de l'historique | oui |
| `file_flows.py` | Mixin : nouveau, ouvrir, enregistrer, exporter, dossiers mémorisés, copies de récupération | oui |
| `layer_flows.py`, `text_flows.py` | Mixins : panneau des calques (cases, dossiers, fusion, glisser-déposer) ; texte (formes, couleurs, saisie sur le canvas) | oui |
| `selection_flows.py`, `color_tools.py` | Mixins : sélections, presse-papiers, masques, détourage, recadrage ; gomme, pipette, pot, couleurs | oui |
| `window_panels.py` | Mixin : construction des panneaux, onglets d'outils, propriétés et menus | oui |
| `dialogs.py`, `widgets.py`, `icons.py`, `theme.py` | Boîtes de dialogue, petits widgets, pictogrammes, charte ReefKit | oui |

## Dossiers, sélection multiple et fusion

- `Folder` (`model.py`) : identifiant, nom, visibilité, repli. Un calque appartient à un dossier par `Layer.folder` ; les membres d'un dossier forment toujours un bloc contigu de la pile (`Document.normalize_folders`, appelé après chaque modification). Pas de dossiers imbriqués.
- Visibilité effective : `Document.is_visible` (calque et dossier) ; le canvas et tous les rendus l'utilisent.
- La sélection multiple (`MainWindow.checked_ids`) est un état d'affichage, hors du document et de l'historique ; le repli d'un dossier est enregistré dans le projet mais ne crée pas d'étape d'historique.
- Fusion : `render_layers_region` rend les calques cochés visibles, hors limites du canvas compris, rogné au contenu ; `merge_changes_appearance` détecte qu'un calque intermédiaire non coché les recouvre.
- Format : version 3 si le projet contient des dossiers ou des formes, sinon version 2.

## Texte

Un calque texte reste du texte : `text`, police, taille, couleur, et une trajectoire définie par `text_deformation` (la forme), `curve_intensity` et `path_controls`.

- `textpath.sample_path()` renvoie la polyligne de la trajectoire, dans les coordonnées locales de l'item.
- L'arc reprend exactement la courbe des versions précédentes : les anciens projets s'affichent à l'identique.
- Les formes U sont des demi-ellipses (100 = demi-cercle).
- La courbe personnalisée est une Bézier cubique ; ses deux points de contrôle sont exprimés en fractions de la largeur.
- `CurvedTextGraphicItem` place chaque glyphe sur cette polyligne (tangente ou lettres droites). Chaque ligne d'un texte multiligne suit la même forme.
- Le cadre de l'item épouse les glyphes réellement dessinés.
- Les poignées (sommet, ou points de contrôle) sont déplacées en direct ; le relâchement crée une seule commande.
- L'outil Texte et le double-clic ouvrent un éditeur flottant (`InlineTextEditor`) avec aperçu en direct. Ctrl+Entrée valide, Échap annule.

## Sélections et masques de calque

- La sélection est un masque `L` (0 à 255) de la taille du document. Elle est conservée dans la fenêtre, pas dans le projet.
- Le mode **pixel parfait** produit des valeurs 0 ou 255 seulement. Le mode doux sur-échantillonne les ellipses et peut flouter les bords (adoucissement).
- La baguette compare les quatre canaux RGBA à la tolérance près. Un pixel entièrement transparent n'a pas de couleur : une graine transparente sélectionne la transparence, une graine opaque l'ignore.
- `document_mask_to_layer()` reporte un masque du document dans les pixels sources d'un calque, à travers sa transformation (position, échelle, rotation, retournements), avec les mêmes conventions que le rendu Qt.
- **Supprimer, couper, masquer et révéler** modifient le **masque du calque** (`Layer.mask`, une ressource PNG 8 bits). L'image source n'est jamais touchée.
- Copier et couper vers un nouveau calque, ainsi que Ctrl+glisser, créent un calque avec les pixels visibles de la sélection, à leur position.

## Détourage

| Méthode | Dépendances | Usage |
|---|---|---|
| Couleur de fond | aucune | Zone reliée aux bords, de couleur proche de la couleur dominante des bords |
| IA locale | `onnxruntime`, `numpy` (`requirements-ai.txt`) | Modèle U²-Net ou IS-Net `.onnx` exécuté sur le processeur |

- Les modèles se trouvent dans `%LOCALAPPDATA%\MantaLayers\models`.
- Aucun modèle n'est téléchargé sans confirmation explicite (bouton « Télécharger un modèle… », u2netp de 4,6 Mo).
- Le résultat s'applique comme masque du calque, corrigeable ensuite avec les sélections (« masquer » ou « révéler »). Il peut aussi créer un nouveau calque détouré.
- **Limite assumée :** seule la suppression du fond entier est prise en charge. La segmentation d'un objet choisi au clic ne l'est pas, car ces modèles n'acceptent pas de point de référence.

## Historique et sauvegarde

- Les déplacements, redimensionnements, rotations et déformations à la souris forment une commande au relâchement.
- Les flèches du clavier déplacent le calque (Maj : 10 px) ; les pressions rapprochées sont fusionnées par `mergeWith`.
- Le format de projet est en **version 3** si le projet contient des dossiers ou des formes, sinon en **version 2**. Les versions 1 (dont les anciens `.mcrab`) sont converties à l'ouverture ; une version plus récente est refusée avec un message clair. Les images sont rangées sans recompression (`ZIP_STORED`) ; seules les méthodes STORED et DEFLATE sont lues.
- Après chaque modification, les images et masques qu'aucun calque n'utilise sont retirés du document (`Document.prune_assets`) ; les instantanés de l'historique gardent les leurs.
- Une modification dont la scène ne peut pas être construite (image illisible, mémoire) est annoncée et n'entre pas dans l'historique : la scène est construite avant l'empilement, si bien que l'état enregistré et les étapes à rétablir sont conservés. Si une annulation échoue, la pile revient sur l'état affiché.
- Une image déjà endommagée dans un projet ouvert est affichée hachurée, avec un avertissement : le reste du projet reste modifiable, mais l'export la refuse.
- Les saisies en cours (nom, texte, valeurs numériques, texte tapé sur le canvas) sont validées avant la fermeture, l'enregistrement et l'export (`MainWindow._commit_pending_edits`).
- Gomme : l'aperçu en direct utilise le même calcul que le rendu final (`stamp_eraser_stroke`), dans les pixels source, et ne recalcule que la zone touchée ; sur un calque retourné, les pixels couverts sont miroités (`eraser_source_position`).
- Rendu des calques image : `PIXMAP_CACHE` garde les calques affichés ; `RENDER_CACHE` garde les rendus retouchés avant masque, indexés par l'asset et la suite des remplacements, traits et remplissages rejoués (un calque sans retouche n'y entre pas). Un nouveau trait ou remplissage repart du plus long préfixe déjà rendu : il ne coûte que lui-même, et son annulation est immédiate.
- La sauvegarde écrit un fichier temporaire, le force sur le disque (`fsync`), le relit (`open_project`), puis remplace l'ancien fichier.
- **Récupération de session :**
  - toutes les 60 s, si le document a des modifications non enregistrées, une copie est écrite dans `%LOCALAPPDATA%\MantaLayers\recovery`, protégée par un `QLockFile` ; elle est écrite par un thread (`RecoveryWriter`) à partir d'un instantané du document, sans bloquer l'interface ; un enregistrement ou une fermeture attend la fin d'une copie en cours avant de la supprimer ;
  - au démarrage, les copies dont le verrou est libre (session terminée de façon imprévue) sont proposées une à une, de la plus récente à la plus ancienne : restaurer, supprimer ou plus tard ; une copie n'est jamais supprimée sans avoir été montrée, et celles qui restent sont reproposées au démarrage suivant ;
  - une fermeture normale, un enregistrement, l'ouverture d'un autre document ou le retour à l'état enregistré les suppriment ;
  - une copie restaurée est remplacée aussitôt par la copie de la session, avant d'être supprimée ;
  - une copie impossible à écrire est signalée par `SessionRecovery.on_failure`, sur le thread de l'interface.
- Limites d'un projet, identiques à l'écriture et à la relecture : 10 000 calques (`MAX_LAYERS`, aussi refusé à l'édition par `mutate`) et 64 Mo de manifeste (`MAX_MANIFEST_BYTES`), vérifiés par `save_project` avant d'écrire.

## Interface assistant (MCP et ligne de commande)

`app/assistant/` est une couche **sans interface** au-dessus du modèle (`Document`, `storage`) et du rendu (`graphics`) : aucun second lecteur ni écrivain `.manta`. Trois niveaux :

- Service : `project.py` (lecture gardée contre les archives piégées, écriture dans un nouveau fichier relu et comparé, inspection, validation), `ops.py` (34 opérations pydantic, `extra="forbid"`, exécutées sur une copie de travail ; un lot est tout ou rien), `geometry.py` (limites visuelles par `graphics.layer_transform`), `render.py` (Qt sans fenêtre, aperçus, exports).
- Outils : `tools.py` (19 outils typés, un seul `dispatch` avec contrôle de permission, validation et taille de réponse) ; `access.py` (dossiers autorisés, chemins réels, jamais d'écrasement, écriture exclusive).
- Accès : `server.py` (MCP stdio) et `cli.py` (`serve`, `tools`, `call`) ne contiennent aucune logique d'outil.

Qt : la plateforme `windows` est utilisée sous Windows parce que `offscreen` n'y a pas de base de polices (mesures de texte fausses) ; aucune fenêtre n'est jamais affichée. L'exécutable gelé (`packaging/mantalayers-mcp.spec`) est un ensemble séparé dans `mcp\`, avec le seul greffon `windows`. Voir [MCP.md](MCP.md).

## Tests

```bat
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest
```

- `tests/conftest.py` fournit une fenêtre isolée : réglages et dossier de récupération temporaires, plateforme Qt hors écran par défaut.
- Les tests de détourage utilisent des images synthétiques, une fausse session ONNX et un faux téléchargement. Ils ne demandent ni réseau ni modèle.
