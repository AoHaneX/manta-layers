"""Folder policy of the assistant interface: what may be read and where files may be written.

Every check runs on ``os.path.realpath`` results, so symbolic links, junctions and ``..`` are resolved
before the comparison: a link inside an allowed folder that leads outside it is refused. Nothing here
changes the policy: it comes from the command line or the environment, set by the user, never by a tool.
"""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from app.paths import safe_file_stem

from .errors import ToolError, invalid

PROJECT_SUFFIX = ".manta"
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")


def real_path(value: object, what: str = "chemin") -> Path:
    """Resolve an absolute path, following links; a relative path would depend on the client's folder."""
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise invalid(f"{what.capitalize()} invalide.")
    path = Path(value)
    if not path.is_absolute():
        raise invalid(f"Le {what} doit être absolu, par exemple C:\\Users\\Nom\\Projet.manta : {value}")
    return Path(os.path.realpath(path))


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def _root(value: str) -> Path:
    path = real_path(value, "dossier autorisé")
    if not path.is_dir():
        raise invalid(f"Dossier autorisé introuvable : {value}")
    if path.parent == path:
        raise invalid(f"Choisissez un sous-dossier plutôt que la racine d'un disque : {value}")
    return path


@dataclass(frozen=True)
class Access:
    inputs: tuple[Path, ...] = ()
    outputs: tuple[Path, ...] = ()

    @classmethod
    def from_folders(cls, inputs: Iterable[str], outputs: Iterable[str]) -> Access:
        """The policy of configured folders, which must exist and not be a whole drive."""
        return cls(tuple(_root(value) for value in inputs), tuple(_root(value) for value in outputs))

    @property
    def read_only(self) -> bool:
        return not self.outputs

    # --- reading ------------------------------------------------------------------------

    def read_file(self, value: object, suffixes: tuple[str, ...], what: str = "fichier") -> Path:
        path = real_path(value, what)
        if not _inside(path, self.inputs):
            raise ToolError("permission_denied",
                            f"Le {what} est hors des dossiers autorisés en lecture (voir mantalayers_info) : {value}")
        if path.suffix.lower() not in suffixes:
            raise invalid(f"Extension non prise en charge pour le {what} : {path.suffix or 'aucune'} "
                          f"(attendu : {', '.join(suffixes)})")
        if not path.is_file():
            raise ToolError("not_found", f"Fichier introuvable : {value}")
        return path

    # --- writing ------------------------------------------------------------------------

    def _require_writable(self) -> None:
        if not self.outputs:
            raise ToolError("permission_denied",
                            "Lecture seule : aucun dossier d'écriture n'est autorisé (voir mantalayers_info).")

    def write_folder(self, value: object, what: str = "dossier de sortie") -> Path:
        """A folder inside the allowed write folders; missing parts are created, then checked again."""
        self._require_writable()
        folder = real_path(value, what)
        if not _inside(folder, self.outputs):
            raise ToolError("permission_denied",
                            f"Le {what} est hors des dossiers autorisés en écriture (voir mantalayers_info) : {value}")
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ToolError("io_error", f"Impossible de créer le {what} : {exc.strerror or exc}") from exc
        # Resolve again: a link could have replaced a missing part of the path in the meantime.
        folder = Path(os.path.realpath(folder))
        if not _inside(folder, self.outputs) or not folder.is_dir():
            raise ToolError("permission_denied", f"Le {what} est hors des dossiers autorisés en écriture.")
        return folder

    def write_target(self, value: object, suffixes: tuple[str, ...], what: str = "fichier de sortie") -> Path:
        """A new file path inside the allowed write folders. An existing file is never replaced."""
        self._require_writable()
        path = real_path(value, what)
        if path.suffix.lower() not in suffixes:
            raise invalid(f"Extension non prise en charge pour le {what} : {path.suffix or 'aucune'} "
                          f"(attendu : {', '.join(suffixes)})")
        if safe_file_stem(path.stem, "") != path.stem or path.name != path.name.strip():
            raise invalid(f"Nom de fichier invalide : {path.name}")
        folder = self.write_folder(str(path.parent), "dossier de sortie")
        target = folder / path.name
        if target.exists() or (target.is_symlink()):
            raise ToolError("conflict",
                            f"Le fichier existe déjà et ne sera pas remplacé : {target}. Choisissez un autre nom.",
                            {"suggestion": str(free_name(folder, target.stem, target.suffix))})
        return target


def free_name(folder: Path, stem: str, suffix: str) -> Path:
    """First of ``stem-2``, ``stem-3``... that does not exist in ``folder``."""
    for index in range(2, 10_000):
        candidate = folder / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
    raise ToolError("conflict", "Aucun nom de sortie libre.")


def temporary_name(folder: Path, suffix: str) -> Path:
    """A private, unique name next to the final one: a half-written file never carries the final name."""
    return folder / f".mantalayers-{uuid.uuid4().hex}{suffix}"


def claim(temporary: Path, final: Path) -> Path:
    """Give ``temporary`` its final name without ever replacing an existing file.

    A hard link fails when ``final`` exists, on Windows and elsewhere, so two clients writing the same
    name at the same time each get their own file. shortcut: a file system without hard links falls back
    to a rename after an existence check, which is not atomic; fine for local NTFS folders.
    """
    try:
        os.link(temporary, final)
    except FileExistsError as exc:
        raise ToolError("conflict", f"Le fichier existe déjà et ne sera pas remplacé : {final}") from exc
    except OSError:
        if final.exists():
            raise ToolError("conflict", f"Le fichier existe déjà et ne sera pas remplacé : {final}") from None
        os.rename(temporary, final)
        return final
    temporary.unlink(missing_ok=True)
    return final
