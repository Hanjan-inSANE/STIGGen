"""GLB-06: Create run directories from scratch. Copy each base skill into the run; Search settings and three skill product sections start at v000.
Mutable elements cannot be imported from earlier runs.
Dashboard files (dashboard/) are not created here; only Dashboard Manager opens them (GLB-04)."""
import json
import os
import pathlib
import shutil

from app.state import ENUMS

V000 = "v000"

# GUIDE §4: current.json = {"current": "<version>"}. Replace pointers only with an atomic file rename (HM-06).
CURRENT_FILE = "current.json"

# SR-03: Empty initial settings (no weights/exclusions, default k, reranking off). Four keys from elements.json search_config_items.
SEARCH_CONFIG_ITEMS: tuple[str, ...] = tuple(ENUMS["search_config_items"])
EMPTY_SEARCH_CONFIG: dict[str, object] = {
    "source_weights": {},
    "exclude_sources": [],
    "default_k": None,
    "rerank": False,
}

# SKF-01 / GUIDE §4: Product section v000 contains only its heading (SKL-04).
SKILL_AGENTS: tuple[str, ...] = tuple(t.split(":", 1)[1] for t in ENUMS["version_tool"] if t.startswith("skill:"))
EMPTY_PRODUCT_SECTION: str = "# What we learned about this product\n"
BASE_SKILL_FILE = "base.md"


def _write_pointer(directory: pathlib.Path, version: str) -> None:
    """HM-06 / GUIDE §4: Write current.json to a temporary file and replace atomically by rename."""
    tmp = directory / (CURRENT_FILE + ".tmp")
    tmp.write_text(json.dumps({"current": version}), encoding="utf-8")
    os.replace(tmp, directory / CURRENT_FILE)


def create_run_dir(runs_root: pathlib.Path, run_id: str, skills_dir: pathlib.Path | None = None,
                   workflow_version: str = "4.1") -> pathlib.Path:
    """GLB-06: Create fresh Search and skill v000 files and frozen base guides under runs/<run_id>/mutable/; return the run directory.
    Reject an existing run directory with FileExistsError. There is no argument to import from another run."""
    run_dir = pathlib.Path(runs_root) / run_id
    if run_dir.exists():
        raise FileExistsError(f"run directory already exists: {run_dir}")
    mutable = run_dir / "mutable"

    # Search settings: mutable/search/v000.json + current.json
    sr = mutable / "search"
    sr.mkdir(parents=True)
    (sr / f"{V000}.json").write_text(json.dumps(EMPTY_SEARCH_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_pointer(sr, V000)

    # Freeze each common reference guide inside the run. Skill Manager versions
    # only the separate reference-data section for that run.
    skills_source = pathlib.Path(skills_dir) if skills_dir is not None else pathlib.Path(__file__).resolve().parents[1] / "skills"
    for agent in SKILL_AGENTS:
        sk = mutable / "skills" / agent
        sk.mkdir(parents=True)
        source_name = (f"{agent}_7.md" if workflow_version == "7" else
                       f"{agent}_6.md" if workflow_version == "6" else
                       f"{agent}_51.md" if workflow_version == "5.1" else
                       f"{agent}_5.md" if workflow_version in ("5", "5.1") else
                       f"{agent}_42.md" if workflow_version == "4.2" else f"{agent}.md")
        shutil.copyfile(skills_source / source_name, sk / BASE_SKILL_FILE)
        (sk / f"{V000}.md").write_text(EMPTY_PRODUCT_SECTION, encoding="utf-8")
        _write_pointer(sk, V000)

    return run_dir
