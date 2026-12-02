"""Project and artifact authority without relocating researchers' files.

SQLite owns project metadata and the execution ledger. Existing workflow YAML
and the writing skill's manuscript state remain separate authorities, referenced
here rather than copied into competing state machines.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import uuid


SUPPORTED_ARCHETYPES = (
    "empirical",
    "review",
    "formal",
    "qualitative",
    "simulation",
    "design-science",
    "mixed",
)
SUPPORTED_CONTRIBUTION_TYPES = (
    "empirical_delta",
    "methodological",
    "reframing",
    "synthesis",
)
SUPPORTED_PAPER_DIR_SCOPES = ("project", "root", "none")
SUPPORTED_ARTIFACT_EXTENSIONS = frozenset({
    ".md", ".tex", ".docx", ".pdf", ".csv", ".tsv", ".json", ".txt",
    ".png", ".svg", ".jpg", ".jpeg", ".xlsx", ".bib", ".py", ".r",
    ".parquet", ".npz", ".npy", ".h5", ".hdf5", ".nc", ".tif", ".tiff",
    ".rds", ".dta", ".sav", ".ipynb", ".jl", ".lean", ".v", ".thy",
    ".smt2", ".tla", ".agda", ".srt", ".vtt", ".eaf", ".qdpx",
    ".yaml", ".yml", ".toml", ".sql", ".rs", ".go", ".c", ".cpp", ".ts",
})


class WorkspaceError(ValueError):
    def __init__(self, message: str, code: str = "invalid_request"):
        super().__init__(message)
        self.code = code


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def encoded(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(encoded(value).encode("utf-8")).hexdigest()


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else _stream_hash(stream)


def _stream_hash(stream) -> str:
    value = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        value.update(block)
    return value.hexdigest()


def _expand_windows_short_path(path: Path) -> Path:
    """Normalize Windows 8.3 short-path components without resolving symlinks/junctions."""
    if os.name != "nt":
        return path
    import ctypes

    candidate = str(path.absolute())
    buf = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetLongPathNameW(candidate, buf, len(buf))
    if 0 < length < len(buf):
        return Path(buf.value)
    return path


def safe_path(root: Path, value: str | Path, *, exists: bool = False) -> Path:
    """Reject escape paths, symlinks and Windows junctions before file access."""
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    else:
        try:
            candidate.absolute().relative_to(root)
        except ValueError:
            candidate = _expand_windows_short_path(candidate)
    try:
        relative = candidate.absolute().relative_to(root)
    except ValueError as exc:
        raise WorkspaceError("Path is outside the selected workspace", "unsafe_path") from exc
    if ".." in relative.parts:
        raise WorkspaceError("Parent traversal is not allowed", "unsafe_path")
    if any(":" in part or part.endswith((".", " ")) for part in relative.parts):
        raise WorkspaceError("Ambiguous path component is not allowed", "unsafe_path")
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise WorkspaceError("Linked paths are not allowed", "unsafe_path")
        if current.exists() and getattr(current.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise WorkspaceError("Reparse paths are not allowed", "unsafe_path")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise WorkspaceError("Resolved path escapes the workspace", "unsafe_path")
    if exists and not resolved.is_file():
        raise WorkspaceError("The selected file does not exist", "missing_file")
    return resolved


def atomic_json(path: Path, value, *, replace: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".hub-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(encoded(value) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            for attempt in range(5):
                try:
                    os.replace(temporary, path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    import time
                    time.sleep(0.02 * (attempt + 1))
        else:
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


ROLES = {"main_manuscript", "evidence", "figure", "table", "supplement", "analysis", "reviewer_response"}
RECORD_FIELDS = {
    "question": ("text",), "source": ("title", "locator"), "claim": ("text",),
    "screening": ("source_id", "decision", "rationale"),
    "source_curation": ("source_id",),
    "analysis": ("question", "method", "result", "limitation"),
    "outline": ("section", "function", "claim", "evidence", "bridge"),
    "review": ("comment", "severity"),
}
SOURCE_CURATION_FIELDS = frozenset({"source_id", "category", "year", "authors", "venue", "relevance", "summary", "tags", "doi", "archived"})

_SCOPE_RANK: dict[str, int] = {
    "unknown": 0,
    "not-read": 0,
    "unread": 0,
    "note-metadata": 1,
    "metadata-only": 1,
    "metadata": 1,
    "title-only": 1,
    "abstract-snippet": 2,
    "snippet": 2,
    "abstract-only": 3,
    "abstract": 3,
    "selected-sections": 4,
    "partial-body": 4,
    "excerpt": 4,
    "full-text": 5,
    "fulltext": 5,
}


_RANK_CANONICAL: dict[int, str] = {
    0: "unknown",
    1: "metadata-only",
    2: "abstract-snippet",
    3: "abstract-only",
    4: "selected-sections",
    5: "full-text",
}


def _clean_scope_value(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[\r\n\x85\u2028\u2029]+", " ", value).strip()


def resolve_reading_scope(data: Mapping[str, object]) -> str:
    """Resolve canonical reading_scope, failing closed to the narrower level on disagreement."""
    if not isinstance(data, Mapping):
        return "unknown"
    scope = _clean_scope_value(data.get("reading_scope"))
    level = _clean_scope_value(data.get("reading_level"))
    if not scope and not level:
        return "unknown"
    if scope and not level:
        return "full-text" if scope.casefold() == "fulltext" else scope
    if level and not scope:
        return "full-text" if level.casefold() == "fulltext" else level
    if scope == level:
        return "full-text" if scope.casefold() == "fulltext" else scope
    scope_key = scope.casefold()
    level_key = level.casefold()
    scope_rank = _SCOPE_RANK.get(scope_key, 1)
    level_rank = _SCOPE_RANK.get(level_key, 1)
    if level_rank < scope_rank:
        return "full-text" if level_key == "fulltext" else level
    if scope_rank < level_rank:
        return "full-text" if scope_key == "fulltext" else scope
    if scope_key in _SCOPE_RANK and level_key in _SCOPE_RANK:
        return _RANK_CANONICAL[scope_rank]
    return min(scope, level, key=lambda item: item.casefold())


def _clean_text_field(value: object, *, name: str, limit: int) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise WorkspaceError(f"{name} must be valid UTF-8 text")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise WorkspaceError(f"{name} must be valid UTF-8 text") from exc
    cleaned = value.strip()
    if len(cleaned) > limit:
        raise WorkspaceError(f"{name} must be at most {limit} characters")
    return cleaned


def _clean_list_field(value: object, *, name: str, max_items: int, item_limit: int) -> list[str]:
    if isinstance(value, str):
        delimiter = r"[;；\n]+" if re.search(r"[;；\n]", value) else r"[,，]+"
        raw_items = [part for part in re.split(delimiter, value)]
    elif isinstance(value, list):
        raw_items = value
    else:
        raise WorkspaceError(f"{name} must be a list of strings")
    items: list[str] = []
    for entry in raw_items:
        cleaned = _clean_text_field(entry, name=name, limit=item_limit)
        if cleaned:
            items.append(cleaned)
    if len(items) > max_items:
        raise WorkspaceError(f"{name} supports at most {max_items} entries")
    return items


def _clean_tags_field(value: object, *, max_items: int = 30, item_limit: int = 80) -> list[str]:
    if isinstance(value, str):
        raw_items = [part for part in re.split(r"[;；,，\n]+", value)]
    elif isinstance(value, list):
        raw_items = value
    else:
        raise WorkspaceError("tags must be a list of strings")
    seen: set[str] = set()
    items: list[str] = []
    for entry in raw_items:
        cleaned = _clean_text_field(entry, name="tags", limit=item_limit).lstrip("#").strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            items.append(cleaned)
    if len(items) > max_items:
        raise WorkspaceError(f"tags supports at most {max_items} entries")
    return items


def _clean_year_field(value: object) -> str:
    if isinstance(value, bool):
        raise WorkspaceError("year must be a 4-digit year or empty")
    if isinstance(value, int):
        if 1000 <= value <= 2100:
            return str(value)
        raise WorkspaceError("year must be a 4-digit year between 1000 and 2100")
    cleaned = _clean_text_field(value, name="year", limit=16)
    if not cleaned:
        return ""
    if not re.fullmatch(r"\d{4}", cleaned) or not (1000 <= int(cleaned) <= 2100):
        raise WorkspaceError("year must be a 4-digit year between 1000 and 2100")
    return cleaned


def _validate_source_curation(data: dict) -> dict:
    extra = set(data) - SOURCE_CURATION_FIELDS
    if extra:
        raise WorkspaceError(f"Unsupported source_curation fields: {', '.join(sorted(extra))}")
    normalized: dict = {"source_id": _clean_text_field(data.get("source_id"), name="source_id", limit=128)}
    if "category" in data:
        normalized["category"] = _clean_text_field(data["category"], name="category", limit=120)
    if "year" in data:
        normalized["year"] = _clean_year_field(data["year"])
    if "authors" in data:
        normalized["authors"] = _clean_list_field(data["authors"], name="authors", max_items=50, item_limit=200)
    if "venue" in data:
        normalized["venue"] = _clean_text_field(data["venue"], name="venue", limit=300)
    if "relevance" in data:
        normalized["relevance"] = _clean_text_field(data["relevance"], name="relevance", limit=4000)
    if "summary" in data:
        normalized["summary"] = _clean_text_field(data["summary"], name="summary", limit=20000)
    if "tags" in data:
        normalized["tags"] = _clean_tags_field(data["tags"], max_items=30, item_limit=80)
    if "doi" in data:
        normalized["doi"] = _clean_text_field(data["doi"], name="doi", limit=200)
    if "archived" in data:
        if not isinstance(data["archived"], bool):
            raise WorkspaceError("archived must be a boolean")
        normalized["archived"] = data["archived"]
    return normalized


def _inspect_paper_dir(root_path: Path, rel_dir: str) -> dict | None:
    candidate = safe_path(root_path, rel_dir)
    if not candidate.is_dir():
        return None
    files: dict[str, str] = {}
    for fname in ("claims.yml", "figures.yml"):
        fpath = safe_path(root_path, f"{rel_dir}/{fname}")
        if fpath.is_file():
            files[fname] = file_hash(fpath)
    if not files:
        return None
    return {"relative_path": rel_dir, "path": str(candidate), "files": files}


def _read_project_json_dict(root_path: Path, project_id: str) -> dict | None:
    try:
        pj_path = safe_path(root_path, f".research/projects/{project_id}/project.json")
    except WorkspaceError:
        return None
    if not pj_path.is_file():
        return None
    try:
        data = json.loads(pj_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _project_json_paper_scope(root_path: Path, project_id: str) -> str | None:
    data = _read_project_json_dict(root_path, project_id)
    if not isinstance(data, dict):
        return None
    raw_scope = data.get("paper_dir_scope")
    if isinstance(raw_scope, str):
        norm = raw_scope.strip().lower()
        if norm in SUPPORTED_PAPER_DIR_SCOPES:
            return norm
    return None


def _sync_project_json_paper_scope(root_path: Path, project_id: str, paper_dir_scope: str | None) -> None:
    try:
        pj_path = safe_path(root_path, f".research/projects/{project_id}/project.json")
    except WorkspaceError:
        return
    if not pj_path.is_file():
        return
    try:
        data = json.loads(pj_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    if paper_dir_scope is None:
        data.pop("paper_dir_scope", None)
    else:
        data["paper_dir_scope"] = paper_dir_scope
    atomic_json(pj_path, data)


def _count_filesystem_projects(root_path: Path) -> int:
    try:
        projects_parent = safe_path(root_path, ".research/projects")
    except WorkspaceError:
        return 2
    if not projects_parent.is_dir():
        return 0
    try:
        return sum(1 for entry in projects_parent.iterdir() if entry.is_dir())
    except OSError:
        return 2


def resolve_project_paper_authority(
    root: Path,
    project_id: str | None = None,
    *,
    project_meta: dict | None = None,
    multi_project: bool = False,
) -> dict:
    """Resolve the single authoritative .paper/ directory for a project."""
    root_path = Path(root).resolve()
    configured_scope = project_meta.get("paper_dir_scope") if isinstance(project_meta, dict) else None
    if configured_scope is not None:
        if not isinstance(configured_scope, str) or configured_scope.strip().lower() not in SUPPORTED_PAPER_DIR_SCOPES:
            raise WorkspaceError("Unsupported paper_dir_scope; use 'project', 'root', or 'none'", "invalid_request")
        configured_scope = configured_scope.strip().lower()
    elif project_id:
        configured_scope = _project_json_paper_scope(root_path, project_id)
    if configured_scope is not None:
        if configured_scope == "none":
            return {
                "status": "absent",
                "scope": "sql_only",
                "configured_scope": "none",
                "path": None,
                "relative_path": None,
                "files": {},
                "warning": None,
            }
        if configured_scope == "project":
            if not project_id:
                raise WorkspaceError("project_id is required when paper_dir_scope is 'project'", "invalid_request")
            rel = f".research/projects/{project_id}/.paper"
            info = _inspect_paper_dir(root_path, rel)
            if info:
                return {"status": "active", "scope": "project", "configured_scope": "project", **info, "warning": None}
            return {
                "status": "absent",
                "scope": "sql_only",
                "configured_scope": "project",
                "path": None,
                "relative_path": None,
                "files": {},
                "warning": f"Configured project .paper/ at {rel} has no claims.yml or figures.yml.",
            }
        info = _inspect_paper_dir(root_path, ".paper")
        if info:
            return {"status": "active", "scope": "root", "configured_scope": "root", **info, "warning": None}
        return {
            "status": "absent",
            "scope": "sql_only",
            "configured_scope": "root",
            "path": None,
            "relative_path": None,
            "files": {},
            "warning": "Configured root .paper/ has no claims.yml or figures.yml.",
        }

    project_info = _inspect_paper_dir(root_path, f".research/projects/{project_id}/.paper") if project_id else None
    root_info = _inspect_paper_dir(root_path, ".paper")
    if project_info and root_info:
        return {
            "status": "ambiguous",
            "scope": "ambiguous",
            "configured_scope": None,
            "path": None,
            "relative_path": None,
            "candidates": [project_info["relative_path"], root_info["relative_path"]],
            "files": {},
            "warning": (
                f"Ambiguous .paper/ authority: both {project_info['relative_path']} and "
                f"{root_info['relative_path']} contain claims.yml/figures.yml; "
                "configure paper_dir_scope ('project', 'root', or 'none')."
            ),
        }
    if project_info:
        return {"status": "active", "scope": "project", "configured_scope": None, **project_info, "warning": None}
    effective_multi_project = bool(multi_project) or (_count_filesystem_projects(root_path) > 1)
    if root_info:
        if not effective_multi_project:
            return {"status": "active", "scope": "root", "configured_scope": None, **root_info, "warning": None}
        return {
            "status": "absent",
            "scope": "sql_only",
            "configured_scope": None,
            "path": None,
            "relative_path": None,
            "files": {},
            "warning": "Root .paper/ is ignored in multi-project workspaces unless paper_dir_scope is explicitly set to 'root'.",
        }
    return {
        "status": "absent",
        "scope": "sql_only",
        "configured_scope": None,
        "path": None,
        "relative_path": None,
        "files": {},
        "warning": None,
    }


class Workspace:
    def __init__(self, root: str | Path):
        from research_hub.run_provenance import _has_any_linked_ancestor

        raw_input = Path(root).expanduser()
        original = raw_input.absolute()
        if _has_any_linked_ancestor(raw_input) or _has_any_linked_ancestor(original):
            raise WorkspaceError("Workspace root must not be a linked directory", "unsafe_path")
        self.raw_root = original
        self.root = original.resolve()
        self.control = safe_path(self.root, ".research")
        self.db_path = safe_path(self.root, ".research/workspace.sqlite3")

    @contextmanager
    def db(self, *, write: bool = False):
        if not write and not self.db_path.exists():
            raise WorkspaceError("No workspace yet; create a project first", "not_initialized")
        safe_path(self.root, self.db_path)
        if write:
            self.control.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path if write else self.db_path.as_uri() + "?mode=ro", timeout=5, uri=not write)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS artifacts (id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), body TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), kind TEXT NOT NULL, body TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), body TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), body TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS actions (id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), body TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS workspace_metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
                connection.execute("INSERT OR IGNORE INTO workspace_metadata VALUES ('instance_id', ?)", (str(uuid.uuid4()),))
                connection.execute("CREATE TABLE IF NOT EXISTS prepare_requests (project TEXT NOT NULL REFERENCES projects(id), request_key TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id), payload_digest TEXT NOT NULL, PRIMARY KEY(project, request_key))")
            from ._source_storage import check_schema
            check_schema(connection)
            yield connection
            if write:
                connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize_preparations(self) -> None:
        """Explicit startup upgrade; reads never initialize an empty workspace."""
        if self.db_path.exists():
            with self.db(write=True):
                pass

    def preparation_namespace(self) -> str | None:
        if not self.db_path.exists():
            return None
        with self.db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_metadata'").fetchone():
                return None
            row = db.execute("SELECT value FROM workspace_metadata WHERE name='instance_id'").fetchone()
        return row[0] if row else None

    def list_projects(self) -> list[dict]:
        if not self.db_path.exists():
            return []
        with self.db() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT body FROM projects ORDER BY id")]

    def create_project(
        self,
        *,
        id: str,
        title: str,
        archetype: str = "empirical",
        goal: str = "",
        contribution_type: str | None = None,
        paper_dir_scope: str | None = None,
    ) -> dict:
        if not isinstance(id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", id):
            raise WorkspaceError("Project ID must be 1–63 lowercase letters, digits or hyphens")
        if not isinstance(title, str) or not title.strip() or archetype not in SUPPORTED_ARCHETYPES:
            raise WorkspaceError(
                f"A title and supported archetype ({', '.join(SUPPORTED_ARCHETYPES)}) are required"
            )
        if not isinstance(goal, str):
            raise WorkspaceError("Goal must be text")
        if contribution_type is not None and contribution_type not in SUPPORTED_CONTRIBUTION_TYPES:
            raise WorkspaceError(
                f"Unsupported contribution_type ({', '.join(SUPPORTED_CONTRIBUTION_TYPES)})"
            )
        if paper_dir_scope is not None and paper_dir_scope not in SUPPORTED_PAPER_DIR_SCOPES:
            raise WorkspaceError("Unsupported paper_dir_scope; use 'project', 'root', or 'none'")
        project = {"id": id, "title": title.strip(), "archetype": archetype, "goal": goal, "created_at": now()}
        if contribution_type is not None:
            project["contribution_type"] = contribution_type
        effective_scope = paper_dir_scope
        if effective_scope is None:
            effective_scope = _project_json_paper_scope(self.root, id)
        if effective_scope is not None:
            project["paper_dir_scope"] = effective_scope
        with self.db(write=True) as db:
            if db.execute("SELECT 1 FROM projects WHERE id=?", (id,)).fetchone():
                raise WorkspaceError("Project already exists; existing data was preserved", "conflict")
            from research_hub.workflow_runtime import initialize_workflow, load_state
            workflow_path = safe_path(self.root, f".research/projects/{id}/workflow_state.yml")
            if workflow_path.exists():
                if load_state(workflow_path).get("workflow_id") != f"workspace-{id}":
                    raise WorkspaceError("Existing workflow belongs to another project", "conflict")
            else:
                initialize_workflow(self.root, workflow_id=f"workspace-{id}", state_path=workflow_path)
            db.execute("INSERT INTO projects VALUES (?,?)", (id, encoded(project)))
        if paper_dir_scope is not None:
            _sync_project_json_paper_scope(self.root, id, paper_dir_scope)
        return project

    def configure_project(self, project_id: str, *, paper_dir_scope: str | None = None) -> dict:
        if paper_dir_scope is not None and paper_dir_scope not in SUPPORTED_PAPER_DIR_SCOPES:
            raise WorkspaceError("Unsupported paper_dir_scope; use 'project', 'root', or 'none'", "invalid_request")
        with self.db(write=True) as db:
            row = db.execute("SELECT body FROM projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise WorkspaceError("Unknown project", "not_found")
            project = json.loads(row[0])
            if paper_dir_scope is None:
                project.pop("paper_dir_scope", None)
            else:
                project["paper_dir_scope"] = paper_dir_scope
            project["updated_at"] = now()
            db.execute("UPDATE projects SET body=? WHERE id=?", (encoded(project), project_id))
        _sync_project_json_paper_scope(self.root, project_id, paper_dir_scope)
        return project

    def project(self, project_id: str) -> dict:
        with self.db() as db:
            row = db.execute("SELECT body FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            raise WorkspaceError("Unknown project", "not_found")
        return json.loads(row[0])

    def project_dir(self, project_id: str) -> Path:
        self.project(project_id)
        return safe_path(self.root, f".research/projects/{project_id}")

    def artifacts(self, project_id: str, *, history: bool = False, source_record_ids: set[str] | frozenset[str] | None = None) -> list[dict]:
        self.project(project_id)
        with self.db() as db:
            items = [json.loads(r[0]) for r in db.execute("SELECT body FROM artifacts WHERE project=? ORDER BY rowid", (project_id,))]
        if not history:
            items = [item for item in items if not item.get("superseded_by")]
        if source_record_ids is not None:
            items = [item for item in items if item.get("source_record_id") in source_record_ids]
        for item in items:
            try:
                from ._source_storage import current_hash
                item["current"] = current_hash(self, item) == item["sha256"]
            except (WorkspaceError, OSError, KeyError, TypeError, ValueError):
                item["current"] = False
        return items

    def register_artifact(self, project_id: str, *, path: str, role: str, expected_sha256: str | None = None,
                          source_record_id: str | None = None) -> dict:
        self.project(project_id)
        if role not in ROLES:
            raise WorkspaceError("Unsupported artifact role")
        if source_record_id is not None:
            if not isinstance(source_record_id, str) or not source_record_id or role != "evidence":
                raise WorkspaceError("Select an existing project source for evidence", "invalid_source")
            # Check selected identity before probing any caller path.
            with self.db() as db:
                source = db.execute("SELECT kind FROM records WHERE project=? AND id=?",
                                    (project_id, source_record_id)).fetchone()
            if not source or source[0] != "source":
                raise WorkspaceError("Evidence references an unknown project source", "invalid_source")
        target = safe_path(self.root, path, exists=True)
        if target.suffix.lower() not in SUPPORTED_ARTIFACT_EXTENSIONS:
            raise WorkspaceError("Unsupported research artifact format")
        if role in {"main_manuscript", "reviewer_response"} and target.suffix.lower() not in {".md", ".tex", ".docx"}:
            raise WorkspaceError("Editable manuscripts must be Word, LaTeX or Markdown")
        relative = target.relative_to(self.root).as_posix()
        if relative.startswith(".research/"):
            raise WorkspaceError("Internal state cannot be registered as research evidence")
        path_owner = None
        with self.db() as db:
            for row in db.execute("SELECT body FROM artifacts WHERE project=?", (project_id,)):
                previous = json.loads(row[0])
                owner = previous.get("source_record_id")
                if previous.get("path") == relative and owner is not None:
                    if not isinstance(owner, str) or not owner:
                        raise WorkspaceError("Existing evidence ownership is invalid", "invalid_source")
                    if path_owner not in {None, owner} or source_record_id not in {None, owner}:
                        raise WorkspaceError("Evidence is already bound to another source", "conflicting_source")
                    path_owner = owner
        if expected_sha256 is not None:
            # Only the opt-in captured-profile path needs bounded pinned reads;
            # generic existing artifact registration retains its old contract.
            from . import text_intake as local_files
            if not local_files.publication_supported():
                raise WorkspaceError("Safe captured-artifact registration unavailable", "unsupported_capability")
            with local_files._directory(self.root, Path(relative).parts[:-1], create=False, private=False) as directory:
                captured = local_files._read_file(directory, Path(relative).name, limit=4 * 1024 * 1024)
                if len(captured) > 4 * 1024 * 1024:
                    raise WorkspaceError("Captured artifact exceeds byte limit", "invalid_request")
                local_files._verify_location(self, Path(relative).parts[:-1], directory, private=False)
            observed_hash = hashlib.sha256(captured).hexdigest()
        else:
            observed_hash = file_hash(target)
        item = {"id": uuid.uuid4().hex, "path": relative, "role": role, "sha256": observed_hash, "registered_at": now()}
        selected_owner = source_record_id if source_record_id is not None else path_owner
        if selected_owner is not None:
            item.update(project_id=project_id, source_record_id=selected_owner)
        if expected_sha256 is not None and item["sha256"] != expected_sha256:
            raise WorkspaceError("Artifact differs from the captured input", "stale_input")
        with self.db(write=True) as db:
            # Hashing occurs outside the write lock. Recheck every historical
            # owner after BEGIN IMMEDIATE, including rows superseded meanwhile.
            rows = [(row[0], json.loads(row[1])) for row in db.execute("SELECT id,body FROM artifacts WHERE project=?", (project_id,))]
            for _, previous in rows:
                owner = previous.get("source_record_id")
                if previous.get("path") == relative and owner is not None:
                    if not isinstance(owner, str) or not owner:
                        raise WorkspaceError("Existing evidence ownership is invalid", "invalid_source")
                    if item.get("source_record_id") not in {None, owner}:
                        raise WorkspaceError("Evidence is already bound to another source", "conflicting_source")
                    item.update(project_id=project_id, source_record_id=owner)
            for artifact_id, previous in rows:
                if not previous.get("superseded_by") and (previous.get("path") == relative or (role == "main_manuscript" and previous["role"] == role)):
                    # A legacy generic replacement must not erase path ownership,
                    # including when the file bytes or artifact role changed.
                    if previous.get("path") == relative and previous.get("source_record_id") is not None:
                        owner = previous["source_record_id"]
                        if not isinstance(owner, str) or not owner:
                            raise WorkspaceError("Existing evidence ownership is invalid", "invalid_source")
                        if item.get("source_record_id") not in {None, owner}:
                            raise WorkspaceError("Evidence is already bound to another source", "conflicting_source")
                        if source_record_id is None:
                            item.update(project_id=project_id, source_record_id=owner)
                    if source_record_id is not None and previous.get("source_record_id") not in {None, source_record_id}:
                        raise WorkspaceError("Evidence is already bound to another source", "conflicting_source")
                    if previous.get("path") == relative and previous["sha256"] == item["sha256"] and previous["role"] == role:
                        if item.get("source_record_id") is not None and previous.get("source_record_id") is None:
                            previous.update(project_id=project_id, source_record_id=item["source_record_id"])
                            db.execute("UPDATE artifacts SET body=? WHERE id=?", (encoded(previous), artifact_id))
                        return {**previous, "current": True}
                    previous["superseded_by"] = item["id"]
                    db.execute("UPDATE artifacts SET body=? WHERE id=?", (encoded(previous), artifact_id))
            db.execute("INSERT INTO artifacts VALUES (?,?,?)", (item["id"], project_id, encoded(item)))
        return {**item, "current": True}

    def records(self, project_id: str) -> list[dict]:
        self.project(project_id)
        with self.db() as db:
            return [{"id": r[0], "kind": r[1], "data": json.loads(r[2])} for r in db.execute("SELECT id,kind,body FROM records WHERE project=? ORDER BY rowid", (project_id,))]

    def add_record(self, project_id: str, *, kind: str, data: dict) -> dict:
        self.project(project_id)
        if kind not in RECORD_FIELDS or not isinstance(data, dict):
            raise WorkspaceError("Unsupported record kind or payload")
        data = json.loads(encoded(data))
        for field in RECORD_FIELDS[kind]:
            if not isinstance(data.get(field), str) or not data[field].strip():
                raise WorkspaceError(f"{kind} requires nonempty {field}")
        if kind == "source":
            # Identity claims from callers are not verifier evidence.
            data["identity_status"] = "unverified"
            if "authors" in data and data["authors"] is not None:
                if isinstance(data["authors"], str):
                    cleaned_authors = _clean_list_field(data["authors"], name="authors", max_items=50, item_limit=200)
                    if cleaned_authors:
                        data["authors"] = cleaned_authors
                    else:
                        data.pop("authors", None)
                elif isinstance(data["authors"], list):
                    if all(isinstance(item, str) for item in data["authors"]):
                        cleaned_authors = _clean_list_field(data["authors"], name="authors", max_items=50, item_limit=200)
                        if cleaned_authors:
                            data["authors"] = cleaned_authors
                        else:
                            data.pop("authors", None)
                    elif any(not isinstance(item, (str, dict)) for item in data["authors"]):
                        raise WorkspaceError("authors must be a list of strings or author objects")
                else:
                    raise WorkspaceError("authors must be a string or list of authors")
            elif "authors" in data:
                data.pop("authors", None)
            if "year" in data and data["year"] is not None:
                cleaned_year = _clean_year_field(data["year"])
                if cleaned_year:
                    data["year"] = cleaned_year
                else:
                    data.pop("year", None)
            elif "year" in data:
                data.pop("year", None)
            if "tags" in data and data["tags"] is not None:
                cleaned_tags = _clean_tags_field(data["tags"], max_items=30, item_limit=80)
                if cleaned_tags:
                    data["tags"] = cleaned_tags
                else:
                    data.pop("tags", None)
            elif "tags" in data:
                data.pop("tags", None)
            if "reading_scope" in data and data["reading_scope"] is not None:
                cleaned_scope = _clean_text_field(data["reading_scope"], name="reading_scope", limit=200)
                if not cleaned_scope:
                    data.pop("reading_scope", None)
                else:
                    data["reading_scope"] = cleaned_scope
            elif "reading_scope" in data:
                data.pop("reading_scope", None)
        if kind == "source_curation":
            data = _validate_source_curation(data)
            if not any(r["id"] == data["source_id"] and r["kind"] == "source" for r in self.records(project_id)):
                raise WorkspaceError("Source curation references an unknown source")
        if kind == "claim":
            links = data.get("source_ids", [])
            all_project_records = self.records(project_id)
            sources = {r["id"] for r in all_project_records if r["kind"] == "source"}
            if not isinstance(links, list) or any(not isinstance(v, str) or v not in sources for v in links):
                raise WorkspaceError("Claim references an unknown source")
            analysis_links = data.get("analysis_ids", [])
            analyses = {r["id"] for r in all_project_records if r["kind"] == "analysis"}
            if not isinstance(analysis_links, list) or any(not isinstance(v, str) or v not in analyses for v in analysis_links):
                raise WorkspaceError("Claim references an unknown analysis record")
            run_ids = data.get("run_ids", [])
            if not isinstance(run_ids, list) or any(not isinstance(v, str) or not v.strip() for v in run_ids):
                raise WorkspaceError("Claim run_ids must be a list of non-empty strings")
            data.update(source_ids=links, verification_status="unverified", human_acceptance="pending")
            if "analysis_ids" in data:
                data["analysis_ids"] = analysis_links
            if "run_ids" in data:
                data["run_ids"] = [v.strip() for v in run_ids]
        if kind == "screening":
            if data["decision"] not in {"include", "exclude"}:
                raise WorkspaceError("Screening decision must be include or exclude")
            if not any(r["id"] == data["source_id"] and r["kind"] == "source" for r in self.records(project_id)):
                raise WorkspaceError("Screening references an unknown source")
        if kind == "review":
            if data["severity"] not in {"S0", "S1", "S2", "S3", "S4"}:
                raise WorkspaceError("Review severity must be S0–S4")
            data["status"] = "OPEN"
        record_id = uuid.uuid4().hex
        data["recorded_at"] = now()
        with self.db(write=True) as db:
            db.execute("INSERT INTO records VALUES (?,?,?,?)", (record_id, project_id, kind, encoded(data)))
        return {"id": record_id, "kind": kind, "data": data}

    def save_source_batch(self, project_id: str, *, kind: str, data: list) -> dict:
        """Atomically create/reuse exact native batch keys; never update sources."""
        from .source_handoff import (prepare_source_batch_write, plan_stored_source_batch,
            parse_stored_source_data, stored_source_identity, SourceBatchConflict,
            MAX_SOURCE_RECORD_BYTES, MAX_SOURCE_SNAPSHOT_BYTES, MAX_PREVIEW_ITEMS)
        incoming = prepare_source_batch_write(project_id, kind=kind, data=data)
        self.project(project_id)  # Read-only precheck: an unknown root is not initialized.
        requested = {(item["batch_id"], item["id"]) for item in incoming}
        try:
            with self.db(write=True) as db:
                if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                    raise WorkspaceError("Unknown project", "not_found")
                snapshot = []
                snapshot_bytes = 2  # JSON array brackets; commas are counted below.
                for row in db.execute("SELECT id,body FROM records WHERE project=? AND kind='source' ORDER BY rowid", (project_id,)):
                    try:
                        if isinstance(row[1], str) and len(row[1].encode("utf-8")) > MAX_SOURCE_RECORD_BYTES:
                            identity = stored_source_identity(row[1])
                            if identity is None or identity not in requested:
                                continue
                        stored = parse_stored_source_data(row[1])
                    except (ValueError, TypeError) as exc:
                        raise WorkspaceError("Stored source metadata is unavailable", "conflict") from exc
                    key = (stored.get("batch_id"), stored.get("id"))
                    if not all(isinstance(value, str) for value in key) or key not in requested:
                        continue  # Legacy unbatched records are not guessed to be a match.
                    record = {"id": row[0], "kind": "source", "project_id": project_id, "data": stored}
                    try:
                        snapshot_bytes += len(encoded(record).encode("utf-8")) + bool(snapshot)
                    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
                        raise WorkspaceError("Stored source metadata is unavailable", "conflict") from exc
                    if snapshot_bytes > MAX_SOURCE_SNAPSHOT_BYTES or len(snapshot) >= MAX_PREVIEW_ITEMS:
                        raise WorkspaceError("Stored source snapshot exceeds its bounded budget", "conflict")
                    snapshot.append(record)
                plan = plan_stored_source_batch(project_id, incoming, snapshot)
                if plan["preview"]["counts"]["conflict"]:
                    raise SourceBatchConflict(plan)
                existing = {record["id"]: record for record in snapshot}
                records, created = [], 0
                for item in plan["preview"]["plans"]:
                    if item["disposition"] == "exact-reuse":
                        previous = existing[item["record_id"]]
                        records.append({key: previous[key] for key in ("id", "kind", "data")})
                    else:
                        saved = {**item["data"], "recorded_at": now()}
                        record_id = uuid.uuid4().hex
                        db.execute("INSERT INTO records VALUES (?,?,?,?)", (record_id, project_id, "source", encoded(saved)))
                        records.append({"id": record_id, "kind": "source", "data": saved})
                        created += 1
        except SourceBatchConflict as exc:
            return {"ok": False, "code": "conflict", "error": str(exc), "batch": {
                "persisted": False, "counts": {"created": 0, "reused": 0,
                    "conflicts": exc.plan["preview"]["counts"]["conflict"]}, "plan": exc.plan["preview"]}}
        return {"ok": True, "batch": {"project_id": project_id, "persisted": True,
            "counts": {"created": created, "reused": len(records) - created, "conflicts": 0},
            "records": records, "identity_or_scientific_verification": "not-performed",
            "destination_writes": {"research-hub": "committed", "zotero": "not-performed",
                                   "obsidian": "not-performed", "notebooklm": "not-performed"}}}

    def snapshot(self, project_id: str) -> dict:
        from .tasks import TaskService
        project = self.project(project_id)
        artifacts = self.artifacts(project_id)
        state_path = safe_path(self.root, self.project_dir(project_id) / "manuscript_state.json")
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None
        workflow_path = safe_path(self.root, self.project_dir(project_id) / "workflow_state.yml")
        workflow = None
        if workflow_path.exists():
            from research_hub.workflow_runtime import load_state
            workflow = load_state(workflow_path)
        from ._source_storage import reference as storage_reference
        warnings = [f"Source changed or unavailable: {storage_reference(a)}" for a in artifacts if not a["current"]]
        if state is None:
            warnings.append("Bind the public writing adapter to initialize manuscript authority; no manuscript checks have passed yet.")
        else:
            from .writing import check_alignment
            try:
                check_alignment(self, project_id, state)
            except (WorkspaceError, TypeError, KeyError, AttributeError) as exc:
                warnings.append(f"Manuscript authority needs review: {exc}")
        paper_authority = resolve_project_paper_authority(
            self.root,
            project_id,
            project_meta=project,
            multi_project=len(self.list_projects()) > 1,
        )
        if paper_authority.get("warning"):
            warnings.append(paper_authority["warning"])
        from .actions import ActionService
        with self.db() as db:
            actions = [
                ActionService.redact_action_for_read(json.loads(r[0]))
                for r in db.execute("SELECT body FROM actions WHERE project=? ORDER BY rowid DESC", (project_id,))
            ]
        from .native_summary import snapshot_records
        return {"ok": True, "project": project, "artifacts": artifacts, "records": snapshot_records(self.records(project_id)), "actions": actions,
                "tasks": TaskService(self).list(project_id), "manuscript": state, "workflow": workflow,
                "paper_authority": paper_authority,
                "decision_preview": build_decision_preview(self, project_id, project=project, workflow=workflow, artifacts=artifacts), "warnings": warnings}


def build_decision_preview(
    workspace: Workspace,
    project_id: str,
    *,
    project: dict | None = None,
    workflow: dict | None = None,
    artifacts: list[dict] | None = None,
) -> dict:
    """Tier C human-oriented decision preview showing plain readiness, trial counts, and affected claims."""
    from research_hub.design_brief import check_design_brief_readiness
    from research_hub.run_provenance import load_run_receipts, summarize_trial_ledger, verify_run_receipts

    proj = project or workspace.project(project_id)
    proj_dir = workspace.project_dir(project_id)
    brief_path = safe_path(workspace.root, proj_dir / "design_brief.md")
    brief_warnings: list[str] = []
    try:
        brief_info = check_design_brief_readiness(brief_path, target_stage="confirmatory")
        if not brief_info["exists"]:
            readiness_level = "missing"
        elif brief_info["ready_for_confirmatory"]:
            readiness_level = "confirmatory_ready"
        elif not brief_info["blocking_reasons"] or all("§§" in r or "§3" in r or "§4" in r or "Falsification" in r for r in brief_info["blocking_reasons"]):
            # Check scaffold readiness separately so plain state distinguishes draft vs scaffold vs confirmatory
            scaffold_info = check_design_brief_readiness(brief_path, target_stage="scaffold")
            readiness_level = "scaffold_ready" if scaffold_info["ready_for_downstream"] else "draft"
        else:
            readiness_level = "draft"
    except (OSError, UnicodeError) as exc:
        brief_info = {"exists": True, "ready_for_confirmatory": False, "sharpened_rq": ""}
        readiness_level = "unavailable"
        brief_warnings.append(f"design_brief.md is unreadable ({type(exc).__name__})")

    try:
        run_verification = verify_run_receipts(getattr(workspace, "raw_root", workspace.root), project_id=project_id, strict=True)
    except ValueError as exc:
        raise WorkspaceError(str(exc), "unsafe_path") from exc
    trial_summary = run_verification["trial_ledger"]
    receipts_for_outputs = run_verification["receipts"]
    failed_run_ids = set(run_verification.get("failed_run_ids") or [])
    has_completed_run_outputs = any(
        isinstance(r, dict)
        and not r.get("_corrupt")
        and r.get("run_id") not in failed_run_ids
        and isinstance(r.get("execution"), dict)
        and r["execution"].get("status") == "completed"
        and isinstance(r.get("outputs"), list)
        and bool(r.get("outputs"))
        and all(
            isinstance(o, dict) and bool(o.get("path")) and bool(o.get("sha256"))
            for o in r["outputs"]
        )
        for r in receipts_for_outputs
    )
    from ._source_storage import reference as storage_reference
    import posixpath

    arts = artifacts if artifacts is not None else workspace.artifacts(project_id)
    stale_artifacts = [storage_reference(a) for a in arts if not a.get("current")]
    records = workspace.records(project_id)
    claims = [r for r in records if r.get("kind") == "claim"]
    questions = [r for r in records if r.get("kind") == "question"]

    present_run_ids = {
        str(r.get("run_id"))
        for r in receipts_for_outputs
        if isinstance(r, dict) and r.get("run_id") and not r.get("_corrupt")
    }
    parsed_claims: list[tuple[dict, set[str], set[str], bool, bool]] = []
    all_claim_run_ids: set[str] = set()
    malformed_claim_errors: list[str] = []
    for rec in claims:
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        malformed_claim = not isinstance(rec.get("data"), dict)
        if malformed_claim:
            malformed_claim_errors.append(f"claim {rec.get('id')!r} has malformed body")
        if "run_ids" not in data:
            claim_run_ids = set()
        else:
            raw_rids = data.get("run_ids")
            if isinstance(raw_rids, list) and all(isinstance(x, str) and x.strip() for x in raw_rids):
                claim_run_ids = {x.strip() for x in raw_rids}
            else:
                claim_run_ids = (
                    {x.strip() for x in raw_rids if isinstance(x, str) and x.strip()}
                    if isinstance(raw_rids, list)
                    else set()
                )
                malformed_claim = True
                malformed_claim_errors.append(f"claim {rec.get('id')!r} has malformed run_ids")

        if "source_ids" not in data:
            claim_source_ids = set()
        else:
            raw_sids = data.get("source_ids")
            if isinstance(raw_sids, list) and all(isinstance(x, str) and x.strip() for x in raw_sids):
                claim_source_ids = {x.strip() for x in raw_sids}
            else:
                claim_source_ids = (
                    {x.strip() for x in raw_sids if isinstance(x, str) and x.strip()}
                    if isinstance(raw_sids, list)
                    else set()
                )
                malformed_claim = True
                malformed_claim_errors.append(f"claim {rec.get('id')!r} has malformed source_ids")

        if "analysis_ids" not in data:
            has_analysis_ids = False
        else:
            raw_aids = data.get("analysis_ids")
            if isinstance(raw_aids, list) and all(isinstance(x, str) and x.strip() for x in raw_aids):
                has_analysis_ids = bool(raw_aids)
            else:
                has_analysis_ids = isinstance(raw_aids, list) and any(
                    isinstance(x, str) and x.strip() for x in raw_aids
                )
                malformed_claim = True
                malformed_claim_errors.append(f"claim {rec.get('id')!r} has malformed analysis_ids")

        all_claim_run_ids.update(claim_run_ids)
        parsed_claims.append((rec, claim_run_ids, claim_source_ids, has_analysis_ids, malformed_claim))

    missing_run_ids_set = all_claim_run_ids - present_run_ids
    run_errors = (
        list(run_verification["errors"])
        + [f"claim references missing run receipt {rid!r}" for rid in sorted(missing_run_ids_set)]
        + malformed_claim_errors
    )

    sources_by_path: dict[str, set[str]] = {}
    for rec in records:
        if rec.get("kind") != "source":
            continue
        src_data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        raw_loc = src_data.get("locator")
        if not isinstance(raw_loc, str):
            continue
        loc = raw_loc.strip().replace("\\", "/")
        if not loc or "://" in loc or loc.startswith("/") or re.match(r"^[A-Za-z]:", loc):
            continue
        norm_loc = posixpath.normpath(loc)
        if norm_loc and norm_loc != "." and not norm_loc.startswith(".."):
            sources_by_path.setdefault(norm_loc, set()).add(str(rec["id"]))

    stale_source_ids: set[str] = set()
    has_unscoped_stale_artifact = False
    for a in arts:
        if a.get("current"):
            continue
        if a.get("source_record_id"):
            stale_source_ids.add(str(a["source_record_id"]))
        elif a.get("path") in sources_by_path:
            stale_source_ids.update(sources_by_path[a["path"]])
        elif a.get("role") in {"analysis", "evidence", "figure", "table"}:
            has_unscoped_stale_artifact = True

    has_output_artifacts = any(
        a.get("role") in {"analysis", "figure", "table"} and not a.get("source_record_id")
        for a in arts
    )

    evidence_states = {
        "brief_readiness": readiness_level,
        "output_bytes_verified": (not stale_artifacts) and (not run_errors) and (has_completed_run_outputs or has_output_artifacts),
        "run_imported": trial_summary["total_attempts"] > 0 and run_verification["ok"],
        "stale_upstream_digest": bool(stale_artifacts) or bool(brief_warnings) or bool(run_verification["warnings"]) or bool(run_errors),
    }

    is_brief_approved = readiness_level in {"scaffold_ready", "confirmatory_ready"}
    approved_rq = (
        str(brief_info.get("sharpened_rq") or "").strip() if is_brief_approved else ""
    )
    rq_texts = {
        q["data"]["text"].strip()
        for q in questions
        if isinstance(q, dict)
        and isinstance(q.get("data"), dict)
        and isinstance(q["data"].get("text"), str)
        and q["data"]["text"].strip()
    }
    rq_aligned = bool(approved_rq) and bool(rq_texts) and (approved_rq in rq_texts)

    wf = workflow
    if wf is None:
        wf_path = safe_path(workspace.root, proj_dir / "workflow_state.yml")
        if wf_path.exists():
            from research_hub.workflow_runtime import load_state
            wf = load_state(wf_path)
    next_action = None
    if isinstance(wf, dict) and isinstance(wf.get("pending_action"), dict):
        pa = wf["pending_action"]
        next_action = {
            "action_id": pa.get("action_id"),
            "gate": pa.get("gate"),
            "action_hash": pa.get("action_hash"),
            "status": wf.get("status"),
        }

    warned_run_ids = set(run_verification.get("warned_run_ids") or [])
    affected_claims = []
    for rec, claim_run_ids, claim_source_ids, has_analysis_ids, malformed_claim in parsed_claims:
        if (
            malformed_claim
            or (claim_run_ids & (failed_run_ids | warned_run_ids | missing_run_ids_set))
            or (claim_source_ids & stale_source_ids)
            or (has_unscoped_stale_artifact and has_analysis_ids)
        ):
            affected_claims.append(rec["id"])

    return {
        "project_id": project_id,
        "archetype": proj.get("archetype"),
        "contribution_type": proj.get("contribution_type"),
        "approved_question": approved_rq,
        "rq_aligned": rq_aligned,
        "readiness_level": readiness_level,
        "trial_summary": trial_summary,
        "evidence_states": evidence_states,
        "stale_artifacts": stale_artifacts,
        "affected_claims": affected_claims,
        "run_warnings": brief_warnings + list(run_verification["warnings"]),
        "run_errors": run_errors,
        "next_consequential_action": next_action,
    }
