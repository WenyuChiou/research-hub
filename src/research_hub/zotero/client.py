r"""
Shared Zotero client -- single source of truth for credentials and helpers.

Usage from any script::

    from zotero_client import get_client, get_collection, add_note, check_duplicate

    zot = get_client()
    zot.create_items([...])

For dual-mode (local reads + web writes)::

    from zotero_client import ZoteroDualClient
    dual = ZoteroDualClient()
    results = dual.search("flood adaptation")
    dual.create_note("I3P2J58S", "My Notes", "Key findings...")
"""
import json
import os
import sys
import time
import urllib.request
import urllib.error
import warnings
from collections.abc import Callable
from pathlib import Path

from research_hub.errors import MissingCredential
from research_hub.config import zotero_credential_fallback_paths
from research_hub.security.secret_box import decrypt, is_encrypted

_reconfigure = getattr(sys.stdout, "reconfigure", None)
if callable(_reconfigure):
    try:
        _reconfigure(encoding="utf-8")
    except Exception:
        pass

# Local API settings
LOCAL_API_BASE = "http://localhost:23119/api"
LOCAL_API_HEADERS = {"Zotero-Allowed-Request": "true"}


def _load_config() -> dict:
    """Load config.json using the same resolution as research_hub.config."""

    from research_hub.config import _resolve_config_path

    path = _resolve_config_path()
    if path is None or not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _config_dir() -> Path | None:
    from research_hub.config import _resolve_config_path

    path = _resolve_config_path()
    return path.parent if path is not None else None


def _decrypt_config_value(value: str | None) -> str | None:
    if not isinstance(value, str):
        return value
    config_dir = _config_dir()
    if config_dir is None:
        return value
    if is_encrypted(value):
        return decrypt(value, config_dir)
    return value


def _read_env_file() -> dict[str, str]:
    """Read Zotero credentials from ~/.claude/.env if present."""

    env_values: dict[str, str] = {}
    env_file = Path.home() / ".claude" / ".env"
    if not env_file.exists():
        return env_values
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        env_values[key.strip()] = value.strip().strip('"').strip("'")
    return env_values


_LEGACY_ZOTERO_SKILL_CONFIG = (
    Path.home() / ".claude" / "skills" / "zotero-skills" / "config.json"
)


def _load_legacy_zotero_skill_config() -> dict:
    """Read ~/.claude/skills/zotero-skills/config.json if present.

    This is the older flat-keys credential file written by the
    standalone zotero-skills install. research-hub's own config
    resolver (`_resolve_config_path`) does not look here, but it is
    the canonical credential location for users who set up Zotero
    via the standalone skill before moving to research-hub. We treat
    it as a credential fallback only — never as the primary config.
    """
    if not _LEGACY_ZOTERO_SKILL_CONFIG.exists():
        return {}
    try:
        with _LEGACY_ZOTERO_SKILL_CONFIG.open(encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _load_credentials() -> tuple[str | None, str | None, str]:
    """Resolve Zotero credentials.

    Resolution order (first hit wins):
    1. Environment variables ``ZOTERO_API_KEY`` / ``ZOTERO_LIBRARY_ID`` / ``ZOTERO_LIBRARY_TYPE``
    2. ``~/.claude/.env`` file with the same keys
    3. The research-hub config.json — both flat keys
       (``zotero_api_key`` / ``zotero_library_id``) and the legacy
       nested ``zotero`` block (``zotero.api_key`` / ``zotero.library_id``)
    4. The standalone zotero-skills config at
       ``~/.claude/skills/zotero-skills/config.json`` — flat keys.
       This is checked LAST as a credential fallback for users who
       set up Zotero via the standalone skill before research-hub.

    All three forms are supported so a user who set things up months
    ago doesn't have to re-init.
    """

    api_key = os.environ.get("ZOTERO_API_KEY")
    lib_id = os.environ.get("ZOTERO_LIBRARY_ID")
    lib_type = os.environ.get("ZOTERO_LIBRARY_TYPE", "user")

    if not api_key or not lib_id:
        env_values = _read_env_file()
        if not api_key:
            api_key = env_values.get("ZOTERO_API_KEY")
        if not lib_id:
            lib_id = env_values.get("ZOTERO_LIBRARY_ID")
        lib_type = env_values.get("ZOTERO_LIBRARY_TYPE", lib_type)

    if not api_key or not lib_id:
        cfg = _load_config()
        # Flat keys
        if not api_key:
            api_key = _decrypt_config_value(cfg.get("zotero_api_key"))
        if not lib_id:
            lib_id = cfg.get("zotero_library_id")
        flat_type = cfg.get("zotero_library_type")
        if flat_type:
            lib_type = flat_type
        # Nested zotero block
        nested = cfg.get("zotero", {}) if isinstance(cfg.get("zotero"), dict) else {}
        if not api_key:
            api_key = _decrypt_config_value(nested.get("api_key"))
        if not lib_id:
            lib_id = nested.get("library_id")
        nested_type = nested.get("library_type")
        if nested_type:
            lib_type = nested_type

    if not api_key or not lib_id:
        legacy = _load_legacy_zotero_skill_config()
        if not api_key:
            api_key = _decrypt_config_value(legacy.get("zotero_api_key"))
        if not lib_id:
            lib_id = legacy.get("zotero_library_id")
        legacy_type = legacy.get("zotero_library_type")
        if legacy_type:
            lib_type = legacy_type

    return api_key, lib_id, lib_type


def check_local_api(timeout=2, *, library_id: str | None = None) -> bool:
    """Test if Zotero desktop local API is reachable.

    Returns True if localhost:23119 responds, False otherwise.
    """
    from research_hub.config import get_config

    resolved_id = library_id if library_id is not None else get_config().zotero_library_id
    if resolved_id is None:
        return False

    try:
        req = urllib.request.Request(
            f"{LOCAL_API_BASE}/users/{resolved_id}/items?limit=1",
            headers=LOCAL_API_HEADERS,
        )
        urllib.request.urlopen(req, timeout=timeout)
        return True
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def get_client():
    """Create authenticated Zotero Web API client from env, .env, or config."""
    api_key, lib_id, lib_type = _load_credentials()
    if not api_key or not lib_id:
        message = None
        if api_key and not lib_id:
            message = (
                "Missing Zotero credentials: library_id not configured. "
                "Set $ZOTERO_API_KEY and ZOTERO_LIBRARY_ID."
            )
        raise MissingCredential(
            "Zotero API key",
            env_var="ZOTERO_API_KEY",
            fallback_paths_tried=zotero_credential_fallback_paths(),
            message=message,
        )
    from pyzotero import zotero

    return zotero.Zotero(lib_id, lib_type, api_key)


def get_collection(name: str) -> str:
    """Get collection key by short name (e.g., 'paper3_wrr')."""
    cfg = _load_config()
    key = cfg.get("collections", {}).get(name)
    if not key:
        raise KeyError(
            f"Collection '{name}' not found in config.json. "
            f"Available: {list(cfg['collections'].keys())}"
        )
    return key


def add_note(zot, item_key: str, content: str, *, managed_summary: bool = False) -> bool:
    """Add a note; unowned unless explicitly requested as a managed summary.

    Auto-wraps plain text in <p> tags. Existing calls keep their unowned default.
    """
    note = dict(zot.item_template("note"))
    if not content.strip().startswith("<"):
        content = f"<p>{content}</p>"
    note["note"] = content
    note["parentItem"] = item_key
    if managed_summary:
        from research_hub.zotero.summary_note import SUMMARY_NOTE_TAG

        note["tags"] = [{"tag": SUMMARY_NOTE_TAG}]
    try:
        r = zot.create_items([note])
        return bool(r.get("successful"))
    except Exception as e:
        print(f"  Note error for {item_key}: {e}", file=sys.stderr)
        return False


def add_summary_note(zot, item_key: str, content: str) -> bool:
    """Create a replaceable Hub-owned summary; generic add_note stays unowned."""
    return add_note(zot, item_key, content, managed_summary=True)


def check_duplicate(
    zot,
    title: str,
    doi: str = "",
    *,
    collection_key: str | None = None,
    allow_library_duplicates: bool = False,
    item_matches_fn: Callable[[dict], bool] | None = None,
    raise_on_error: bool = False,
) -> bool:
    """Check if an item already exists in Zotero by DOI or title."""
    if allow_library_duplicates:
        return False
    from research_hub.dedup import normalize_title_unicode
    from research_hub.utils.doi import normalize_doi

    norm_doi = normalize_doi(doi) if doi else ""
    norm_title = (title or "").strip().lower()
    norm_title_loose = (
        normalize_title_unicode(title or "") if item_matches_fn is not None else ""
    )

    def _matches(items: list[dict]) -> bool:
        for entry in items or []:
            data = entry.get("data", {})
            if not isinstance(data, dict):
                data = {}
            if not data.get("key") and entry.get("key"):
                data = {**data, "key": entry["key"]}
            row_title = str(data.get("title") or "").strip()
            row_doi = normalize_doi(str(data.get("DOI") or ""))
            row_item_type = str(data.get("itemType") or "").strip().lower()
            title_hit = bool(norm_title and row_title.lower() == norm_title)
            if (
                not title_hit
                and item_matches_fn is not None
                and norm_title_loose
                and row_title
            ):
                title_hit = normalize_title_unicode(row_title) == norm_title_loose
            doi_hit = bool(norm_doi and row_doi == norm_doi)
            incomplete_with_key = bool(
                item_matches_fn is not None
                and str(data.get("key") or "").strip()
                and not row_title
                and not row_doi
                and row_item_type not in ("note", "attachment", "annotation")
            )
            if not (title_hit or doi_hit or incomplete_with_key):
                continue
            if item_matches_fn is not None and not item_matches_fn(data):
                continue
            return True
        return False

    query = doi or (title or "")[:50]
    try:
        if collection_key:
            existing = zot.collection_items(collection_key, q=query, limit=5)
        else:
            existing = zot.items(q=query, limit=5)
        if _matches(existing):
            return True
        # Zotero's QuickSearch q= parameter can tokenize DOI punctuation/slashes and
        # miss existing items on library-wide lookups; fall back to title prefix.
        if not existing and not collection_key and doi and title:
            fallback = zot.items(q=title[:50], limit=5)
            return _matches(fallback)
    except Exception:
        if raise_on_error:
            raise
        return False
    return False


def safe_api_call(func, *args, max_retries=3, **kwargs):
    """Retry an API call with exponential backoff on rate limiting (429)."""
    for attempt in range(max_retries):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            if "429" in str(e):
                wait = 2 ** attempt
                print(f"  Rate limited, waiting {wait}s...", file=sys.stderr)
                time.sleep(wait)
            else:
                raise
    raise Exception("Max retries exceeded")


def _find_top_level_collection_key(web_client, name: str) -> str:
    """Read-only lookup: return the key of the top-level Zotero collection named ``name``.

    Paginates through existing collections and returns the key of the first
    TOP-LEVEL collection (``parentCollection == False``) whose name matches
    exactly.  Returns ``""`` if no match is found.

    This helper is intentionally read-only — it NEVER creates a collection.
    It is used by the delete path so that a destructive operation never has
    a create side-effect.

    On any exception (network error, missing credentials, etc.) returns ``""``
    and never raises — the caller falls back to the primary ``coll_key``
    scoping safety.
    """
    if not name:
        return ""
    try:
        start = 0
        while True:
            chunk = web_client.collections(limit=100, start=start)
            if not chunk:
                break
            for c in chunk:
                data = c.get("data", {})
                parent = data.get("parentCollection")
                if parent is False and data.get("name") == name:
                    return data.get("key") or ""
            if len(chunk) < 100:
                break
            start += 100
        return ""
    except Exception:
        return ""


def _resolve_parent_collection_key_readonly(cfg) -> str:
    """Read-only resolver for the configured research-hub parent collection key.

    Reads ``cfg.zotero_parent_collection`` (defaults to ``"research-hub"``),
    lists existing Zotero collections via the web API, and returns the key of
    the top-level collection whose name matches exactly.

    Returns ``""`` when:
    - ``cfg.zotero_parent_collection`` is empty / falsy
    - No matching top-level collection exists
    - Any exception occurs (credentials missing, network error, etc.)

    Crucially, this function NEVER creates a collection.  It is intended
    for use in destructive operations (e.g. cascade-delete) where a
    create side-effect would be incorrect.
    """
    try:
        parent_name = getattr(cfg, "zotero_parent_collection", "research-hub") or ""
        if not parent_name:
            return ""
        client = ZoteroDualClient()
        return _find_top_level_collection_key(client.web, parent_name)
    except Exception:
        return ""


def ensure_parent_collection(client, name: str) -> str | None:
    """Idempotent: find or create a top-level Zotero collection named ``name``.

    Parameters
    ----------
    client:
        A :class:`ZoteroDualClient` instance (or anything with a ``.web``
        attribute that exposes ``create_collections`` and ``collections``).
    name:
        The human-readable name for the parent ("mother") collection.
        If falsy, returns ``None`` immediately (nesting disabled).

    Returns the collection key (string) or ``None`` on any failure.

    The resolved key is cached on ``client._parent_collection_cache`` so
    repeated calls within one run skip the network lookup.

    Design notes
    ------------
    - Only matches TOP-LEVEL collections (``parentCollection == False``) to
      avoid accidentally reusing a nested collection that happens to share the
      name.  Zotero returns ``False`` (bool) for top-level in the API
      response.
    - On failure (network error, missing credentials, etc.) returns ``None``
      and never raises — the caller degrades gracefully to top-level behavior.
    - To find an existing collection WITHOUT creating it, use
      :func:`_find_top_level_collection_key` (read-only, never creates).
    """
    if not name:
        return None
    # Per-instance cache: avoids repeated list() calls within a single run
    cache = getattr(client, "_parent_collection_cache", {})
    if name in cache:
        return cache[name]
    try:
        web = getattr(client, "web", None) or client
        # Reuse the read-only find helper for the lookup half
        key = _find_top_level_collection_key(web, name)
        if key:
            cache[name] = key
            client._parent_collection_cache = cache
            return key
        # Not found — create as top-level
        result = web.create_collections([{"name": name, "parentCollection": False}])
        successful = (result or {}).get("successful", {}) if isinstance(result, dict) else {}
        first = next(iter(successful.values()), None) if successful else None
        new_key = (first or {}).get("key") or (first or {}).get("data", {}).get("key")
        if new_key:
            cache[name] = new_key
            client._parent_collection_cache = cache
            return new_key
        return None
    except Exception:
        return None


class ZoteroDualClient:
    """Dual-mode Zotero client: local API for fast reads, Web API for writes.

    Automatically detects whether Zotero desktop is running.
    If local API is unreachable, all operations fall back to Web API, and
    periodically re-probe localhost:23119 after a cooldown to recover fast reads.
    """

    _LOCAL_RETRY_COOLDOWN_SEC = 30.0

    def __init__(self, user_id=None, api_key=None):
        from pyzotero import zotero

        resolved_api_key, resolved_lib_id, lib_type = _load_credentials()
        self.user_id = user_id or resolved_lib_id
        self.api_key = api_key or resolved_api_key
        self.lib_type = lib_type
        self._local_retry_after = 0.0

        # Web client for writes (needs API key) — also used as fallback for reads
        self.web = zotero.Zotero(self.user_id, lib_type, self.api_key)

        # Test local API connectivity before creating local client
        self.local_available = check_local_api(library_id=self.user_id)

        if self.local_available:
            try:
                self.local = zotero.Zotero(self.user_id, lib_type, local=True)
                # Verify with a real request
                self.local.top(limit=1)
                print("[ZoteroDualClient] Local API connected (fast reads enabled)", file=sys.stderr)
            except Exception as e:
                print(f"[ZoteroDualClient] Local API init failed: {e}", file=sys.stderr)
                print("[ZoteroDualClient] Falling back to Web API for all operations", file=sys.stderr)
                self.local = self.web
                self.local_available = False
                self._local_retry_after = time.monotonic() + self._LOCAL_RETRY_COOLDOWN_SEC
        else:
            print("[ZoteroDualClient] Zotero desktop not running (localhost:23119 unreachable)", file=sys.stderr)
            print("[ZoteroDualClient] Using Web API for all operations", file=sys.stderr)
            self.local = self.web
            self.local_available = False
            self._local_retry_after = time.monotonic() + self._LOCAL_RETRY_COOLDOWN_SEC

    def _maybe_reconnect_local(self) -> None:
        if getattr(self, "local_available", False):
            return
        retry_after = getattr(self, "_local_retry_after", 0.0)
        if time.monotonic() < retry_after:
            return
        cooldown = getattr(self, "_LOCAL_RETRY_COOLDOWN_SEC", 30.0)
        user_id = getattr(self, "user_id", None)
        lib_type = getattr(self, "lib_type", "user")
        if check_local_api(timeout=1, library_id=user_id):
            try:
                from pyzotero import zotero

                candidate = zotero.Zotero(user_id, lib_type, local=True)
                candidate.top(limit=1)
                self.local = candidate
                self.local_available = True
                print("[ZoteroDualClient] Reconnected Local API (fast reads restored)", file=sys.stderr)
                return
            except Exception:
                pass
        self._local_retry_after = time.monotonic() + cooldown

    def _read(self, method_name, *args, **kwargs):
        """Execute a read operation with automatic local-to-web fallback and reconnect."""
        if not getattr(self, "local_available", False):
            self._maybe_reconnect_local()
        if getattr(self, "local_available", False):
            try:
                return getattr(self.local, method_name)(*args, **kwargs)
            except Exception as e:
                error_str = str(e)
                # Connection refused, timeout, or other network error
                if any(k in error_str.lower() for k in ["connection", "timeout", "refused", "urlopen"]):
                    print(f"[ZoteroDualClient] Local API lost connection: {e}", file=sys.stderr)
                    print("[ZoteroDualClient] Switching to Web API for remaining operations", file=sys.stderr)
                    self.local_available = False
                    self.local = self.web
                    self._local_retry_after = time.monotonic() + getattr(self, "_LOCAL_RETRY_COOLDOWN_SEC", 30.0)
                else:
                    raise  # Re-raise non-connection errors
        # Web API fallback
        return getattr(self.web, method_name)(*args, **kwargs)

    def _require_web(self):
        if not self.api_key:
            raise ValueError(
                "Web API key required for write operations. "
                "Get one at https://www.zotero.org/settings/keys"
            )

    def status(self) -> dict:
        """Return current connection status."""
        return {
            "local_api": "connected" if self.local_available else "unavailable",
            "web_api": "connected" if self.api_key else "no API key",
            "read_source": "local (fast)" if self.local_available else "web",
            "write_source": "web",
        }

    # --- READ (local with web fallback) ---
    def search(self, query, limit=25, qmode="titleCreatorYear"):
        return self._read("items", q=query, qmode=qmode, limit=limit)

    def get_item(self, key):
        return self._read("item", key)

    def get_collections(self):
        return self._read("collections")

    def get_collection_items(self, collection_key, limit=100):
        return self._read("collection_items", collection_key, limit=limit)

    def get_tags(self):
        return self._read("tags")

    def get_children(self, key):
        return self._read("children", key)

    def search_by_tag(self, tag, limit=50):
        return self._read("items", tag=tag, limit=limit)

    def get_formatted(self, item_key: str, content_format: str = "bibtex") -> str:
        """Export an item in a Zotero content format (bibtex/biblatex/ris/csljson).

        Wraps pyzotero's `zot.item(key, content=format)`. The result is the
        raw body returned by the Zotero API — typically a single record for
        bibtex/biblatex/ris or a JSON object for csljson. The caller is
        responsible for concatenating multiple items into a single file.
        """
        valid = {"bibtex", "biblatex", "ris", "csljson", "citation"}
        if content_format not in valid:
            raise ValueError(
                f"Unsupported content format '{content_format}'. "
                f"Expected one of: {sorted(valid)}"
            )
        raw = self._read("item", item_key, content=content_format)
        if isinstance(raw, (list, tuple)):
            parts = [str(entry).strip() for entry in raw if entry]
            return "\n\n".join(parts)
        return str(raw or "").strip()

    # --- WRITE (web API only — local API does not support writes) ---
    def create_item(self, item_data):
        self._require_web()
        return self.web.create_items([item_data])

    def create_items(self, items_list):
        self._require_web()
        results = []
        for i in range(0, len(items_list), 50):
            batch = items_list[i:i + 50]
            results.append(self.web.create_items(batch))
        return results

    def create_note(self, parent_key, title, content, tags=None):
        self._require_web()
        if "<p>" not in content and "<h" not in content:
            content = f"<h1>{title}</h1><p>{content}</p>"
        note = {
            "itemType": "note",
            "parentItem": parent_key,
            "note": content,
            "tags": [{"tag": t} for t in (tags or [])],
        }
        return self.web.create_items([note])

    def create_collection(self, name, parent_key=False):
        self._require_web()
        return self.web.create_collections(
            [{"name": name, "parentCollection": parent_key}]
        )

    def ensure_parent_collection(self, name: str) -> str | None:
        """Return the key of the named top-level collection, creating it if absent.

        Returns None if ``name`` is falsy or any Zotero call fails (best-effort,
        never raises into the caller).  The resolved key is cached on the instance
        so repeated calls within a run skip the network lookup.
        """
        return ensure_parent_collection(self, name)

    # --- UPDATE (web API, reads version from local/web) ---
    def update_item(self, key, updates: dict):
        self._require_web()
        item = self._read("item", key)  # Read version (local or web fallback)
        for field, value in updates.items():
            item["data"][field] = value
        return self.web.update_item(item["data"])

    def add_tags(self, key, new_tags: list):
        self._require_web()
        item = self._read("item", key)
        existing = [t["tag"] for t in item["data"]["tags"]]
        for tag in new_tags:
            if tag not in existing:
                item["data"]["tags"].append({"tag": tag})
        return self.web.update_item(item["data"])

    def remove_tags(self, key, tags_to_remove: list):
        self._require_web()
        item = self._read("item", key)
        item["data"]["tags"] = [
            t for t in item["data"]["tags"] if t["tag"] not in tags_to_remove
        ]
        return self.web.update_item(item["data"])

    def move_to_collection(self, item_key, collection_key):
        self._require_web()
        item = self._read("item", item_key)
        if collection_key not in item["data"]["collections"]:
            item["data"]["collections"].append(collection_key)
        return self.web.update_item(item["data"])

    # --- DELETE (web API) ---
    def delete_item(self, key: str) -> dict:
        """Delete a single Zotero item by key.

        Items are moved to the Zotero *trash* (recoverable until the trash is
        emptied by the user). Operates only on the item key passed by the
        caller; scoping is the caller's responsibility.

        Returns a dict with keys ``"ok"`` (bool) and ``"error"`` (str or None).
        Never raises into the caller on failure — the error is captured and
        returned so the caller can decide how to surface it.
        """
        self._require_web()
        try:
            item = self._read("item", key)
            self.web.delete_item(item)
            return {"ok": True, "key": key, "error": None}
        except Exception as exc:
            return {"ok": False, "key": key, "error": str(exc)}

    def delete_items(self, keys: list[str]) -> dict:
        """Delete multiple Zotero items by key.

        Items are moved to the Zotero *trash* (recoverable until the trash is
        emptied by the user). Operates only on the item key(s) passed by the
        caller; scoping is the caller's responsibility.

        A single item failure does NOT abort the rest — errors are collected
        and returned in the summary dict under ``"errors"``.  The caller
        receives:
          ``{"deleted": int, "failed": int, "errors": list[dict]}``
        """
        self._require_web()
        deleted = 0
        failed = 0
        errors: list[dict] = []
        for key in keys:
            result = self.delete_item(key)
            if result["ok"]:
                deleted += 1
            else:
                failed += 1
                errors.append(result)
        return {"deleted": deleted, "failed": failed, "errors": errors}

    def delete_collection(self, collection_key):
        self._require_web()
        coll = self._read("collection", collection_key)
        return self.web.delete_collection(coll)

    def update_collection(
        self,
        key: str,
        name: str | None = None,
        parent_key: str | bool | None = None,
    ) -> dict:
        """PATCH Zotero collection name and/or parentCollection.

        ``parent_key=False`` sets the collection to top-level (Zotero API
        convention).  ``parent_key=None`` (default) means "do not change the
        parent".  ``name=None`` means "do not change the name".

        Uses the pyzotero-idiomatic full-collection PATCH: fetches the full
        collection object, mutates only the requested fields in ``data``, and
        passes the full collection dict to ``web.update_collection`` so no
        existing field (tags, relations, etc.) is silently dropped or blanked.

        If the fetched collection has no ``data`` key (unexpected shape), falls
        back to the prior minimal-payload behavior so the caller never crashes.
        """
        self._require_web()
        coll = self.web.collection(key)
        data = coll.get("data") if isinstance(coll, dict) else None
        if data is None:
            # Fallback: shape not as expected — build minimal payload as before
            version = coll.get("version") if isinstance(coll, dict) else None
            payload: dict = {"key": key, "version": version}
            if name is not None:
                payload["name"] = name
            else:
                payload["name"] = ""
            if parent_key is not None:
                payload["parentCollection"] = parent_key
            return self.web.update_collection(payload)
        # Mutate only the requested fields; all other fields are preserved as-is
        if name is not None:
            data["name"] = name
        if parent_key is not None:
            data["parentCollection"] = parent_key
        # Ensure top-level version is consistent with data["version"] for pyzotero
        if "version" not in coll and "version" in data:
            coll = dict(coll)
            coll["version"] = data["version"]
        return self.web.update_collection(coll)

    # --- TEMPLATES ---
    def get_template(self, item_type="journalArticle"):
        return self.web.item_template(item_type)
