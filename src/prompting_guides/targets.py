"""Which reading files a target gets: the model lab's general file, the model's file and the
environment's file (which belongs to the lab that runs the environment, whatever model runs in it),
plus the file for the kind of prompt being written."""

import json
from pathlib import Path

from . import core

KINDS = {
    "system": "system-prompts.md",
    "instructions": "instruction-files.md",
    "tools": "tool-descriptions.md",
    "delegation": "delegation.md",
    "effort": "effort.md",
    "image": "media/image.md",
    "video": "media/video.md",
    "audio": "media/audio.md",
}


def read_views(pack: Path) -> dict:
    return json.loads((pack / "views" / "index.json").read_text())


def resolve(views: dict, model: str = "", lab: str = "", environment: str = "", kind: str = "") -> dict:
    """The files, in reading order, for a model (an id or another name the catalogue knows) or, when
    the model is unknown or chosen by the product, its lab. Each file is listed with its parts.

    A model the catalogue doesn't list is taken to belong to `lab`, or else to the environment's
    lab, and gets the file under its id if there is one. A routed product mode names no model, so
    it gets no model file."""
    model_id = views["aliases"].get(core.model_key(model), model)
    known = views["models"].get(model_id)
    # A model the catalogue doesn't know, named without its lab, is taken to be the environment's.
    lab = known["lab"] if known else lab or views["environments"].get(environment, {}).get("lab", "")
    modality = known["modality"] if known else "text"
    wanted = [f"{lab}/general.md" if modality == "text" else f"{lab}/media/{modality}.md"]
    if model_id:
        wanted.append(f"{lab}/models/{model_id}.md")
    if environment in views["environments"]:
        wanted.append(f"{views['environments'][environment]['lab']}/environments/{environment}.md")
    if kind:
        wanted.append(f"{lab}/{KINDS[kind]}")
        host = views["environments"].get(environment, {}).get("lab")
        if host and host != lab:  # what the lab that runs the environment says about that kind of prompt there
            wanted.append(f"{host}/{KINDS[kind]}")
    files, missing = [], []
    for rel in dict.fromkeys(wanted):
        entry = views["files"].get(f"skill/{rel}")
        if entry:
            files.append(
                {
                    "file": rel,
                    "paths": [f"views/skill/{part}" for part in entry["parts"]],
                    "passages": entry["passages"],
                    "chars": entry["chars"],
                }
            )
        else:
            missing.append(rel)
    info = views["labs"].get(lab, {})
    return {
        "lab": lab,
        "model": model_id if known else "",
        "files": files,
        "missing": missing,
        "coverage": info.get("coverage", "unknown lab"),
        "note": info.get("note", ""),
    }
