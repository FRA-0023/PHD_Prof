import time
from typing import Any, Dict, List, Optional

import requests

from src.ports.outbound.notion_client_port import INotionClient

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
SLEEP_NOTION_BATCH = 0.4

_CONTAINER_TYPES = {
    "column_list", "column", "toggle", "callout",
    "bulleted_list_item", "numbered_list_item", "quote",
    "synced_block", "template", "table",
}

class NotionApiAdapter(INotionClient):
    """
    Adapter for interacting with Notion REST API v1.
    Adheres strictly to Notion rate limits, batch constraints (100 blocks), and pagination.
    """
    def __init__(self, token: str):
        self.token = token
        self._title_prop_cache: Dict[str, str] = {}

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Notion-Version": NOTION_VERSION,
        }

    def _request_with_retry(
        self,
        method: str,
        url: str,
        max_retries: int = 4,
        base_delay: float = 1.0,
        **kwargs
    ) -> requests.Response:
        """
        Executes HTTP requests against Notion API with exponential backoff.
        Handles rate limits (HTTP 429) respecting 'Retry-After' header, and recovers from
        transient gateway instability (HTTP 500, 502, 503, 504).
        """
        headers = kwargs.pop("headers", self._headers())
        timeout = kwargs.pop("timeout", 30)

        m = method.upper()
        fn = requests.get if m == "GET" else (requests.post if m == "POST" else (requests.patch if m == "PATCH" else requests.request))

        last_exc = None
        for attempt in range(max_retries):
            try:
                if fn in (requests.get, requests.post, requests.patch):
                    r = fn(url, headers=headers, timeout=timeout, **kwargs)
                else:
                    r = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)

                if r.status_code == 429 or (500 <= r.status_code <= 504):
                    if attempt == max_retries - 1:
                        r.raise_for_status()

                    retry_after = r.headers.get("Retry-After") if hasattr(r, "headers") else None
                    if retry_after:
                        try:
                            delay = float(retry_after)
                        except ValueError:
                            delay = base_delay * (2 ** attempt)
                    else:
                        delay = base_delay * (2 ** attempt)

                    print(f"    [Notion API] Rate limit o errore server ({r.status_code}). Attesa {delay:.1f}s (tentativo {attempt + 1}/{max_retries})...")
                    time.sleep(delay)
                    continue

                r.raise_for_status()
                return r

            except requests.RequestException as exc:
                last_exc = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status and status < 500 and status != 429:
                    raise exc

                if attempt == max_retries - 1:
                    raise exc

                delay = base_delay * (2 ** attempt)
                print(f"    [Notion API] Errore di rete ({exc}). Attesa {delay:.1f}s prima del riprova...")
                time.sleep(delay)

        if last_exc:
            raise last_exc
        raise RuntimeError("Impossibile completare la richiesta Notion.")

    def _fetch_children(self, parent_id: str) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        params: Dict[str, Any] = {"page_size": 100}
        url: Optional[str] = f"{NOTION_API_BASE}/blocks/{parent_id}/children"

        while url:
            r = self._request_with_retry("GET", url, params=params)
            data = r.json()
            results.extend(data.get("results", []))
            if data.get("has_more"):
                params = {"page_size": 100, "start_cursor": data["next_cursor"]}
            else:
                url = None
        return results

    def fetch_courses(self, root_page_id: str) -> List[Dict[str, Any]]:
        """Queries course pages from the root Courses database or page."""
        results: List[Dict[str, Any]] = []
        payload: Dict[str, Any] = {"page_size": 100}
        url: Optional[str] = f"{NOTION_API_BASE}/databases/{root_page_id}/query"

        try:
            while url:
                r = self._request_with_retry("POST", url, json=payload)
                data = r.json()
                for page in data.get("results", []):
                    title = "Senza titolo"
                    for prop in page.get("properties", {}).values():
                        if prop.get("type") == "title":
                            parts = prop.get("title", [])
                            if parts:
                                title = parts[0].get("plain_text", "Senza titolo")
                            break
                    results.append({"id": page["id"], "title": title})
                if data.get("has_more"):
                    payload = {"page_size": 100, "start_cursor": data["next_cursor"]}
                else:
                    url = None
        except requests.HTTPError as exc:
            # Fallback if root_page_id is a Page instead of a Database
            if exc.response is not None and exc.response.status_code == 400:
                children = self._fetch_children(root_page_id)
                for b in children:
                    if b.get("type") == "child_page":
                        results.append({
                            "id": b["id"],
                            "title": b.get("child_page", {}).get("title", "Senza titolo")
                        })
            else:
                raise exc

        return results

    def _fetch_database_title(self, database_id: str) -> str:
        try:
            r = self._request_with_retry("GET", f"{NOTION_API_BASE}/databases/{database_id}")
            data = r.json()
            parts = data.get("title", [])
            return parts[0].get("plain_text", "") if parts else ""
        except Exception:
            return ""

    def fetch_targets_in_course(self, course_id: str, _depth: int = 0) -> List[Dict[str, Any]]:
        if _depth > 4:
            return []
        items: List[Dict[str, Any]] = []
        for b in self._fetch_children(course_id):
            btype = b.get("type")
            if btype == "child_database":
                db_id = b["id"]
                title = b.get("child_database", {}).get("title", "").strip()
                if not title:
                    title = self._fetch_database_title(db_id)
                items.append({"id": db_id, "title": title or "Senza titolo", "kind": "database"})
            elif btype == "child_page":
                items.append({
                    "id": b["id"],
                    "title": b.get("child_page", {}).get("title", "Senza titolo"),
                    "kind": "page",
                })
            elif btype in _CONTAINER_TYPES and b.get(btype, {}).get("has_children") is not False:
                nested = self.fetch_targets_in_course(b["id"], _depth + 1)
                items.extend(nested)
        return items

    def resolve_database_id(self, target: Dict[str, Any]) -> str:
        if target["kind"] == "database":
            return target["id"]
        # Search inner database inside page
        inner = [
            b for b in self._fetch_children(target["id"])
            if b.get("type") == "child_database"
        ]
        if not inner:
            raise RuntimeError(
                f"Nessun database trovato dentro la pagina '{target['title']}'. "
                "Assicurati che contenga un database inline."
            )
        return inner[0]["id"]

    def _get_title_property_name(self, database_id: str) -> str:
        if database_id in self._title_prop_cache:
            return self._title_prop_cache[database_id]
        try:
            r = self._request_with_retry("GET", f"{NOTION_API_BASE}/databases/{database_id}")
            if r.status_code == 200:
                props = r.json().get("properties", {})
                for name, pdata in props.items():
                    if pdata.get("type") == "title":
                        self._title_prop_cache[database_id] = name
                        return name
        except Exception:
            pass
        self._title_prop_cache[database_id] = "Name"
        return "Name"

    def page_exists(self, database_id: str, title: str) -> bool:
        title_prop = self._get_title_property_name(database_id)
        r = self._request_with_retry(
            "POST",
            f"{NOTION_API_BASE}/databases/{database_id}/query",
            json={"filter": {"property": title_prop, "title": {"equals": title}}},
        )
        return len(r.json().get("results", [])) > 0

    def create_page(self, database_id: str, title: str) -> str:
        title_prop = self._get_title_property_name(database_id)
        r = self._request_with_retry(
            "POST",
            f"{NOTION_API_BASE}/pages",
            json={
                "parent": {"database_id": database_id},
                "properties": {
                    title_prop: {"title": [{"type": "text", "text": {"content": title[:2000]}}]}
                },
            },
        )
        return r.json()["id"]

    def append_blocks(self, page_id: str, blocks: List[Dict[str, Any]]) -> None:
        for i in range(0, len(blocks), 100):
            batch = blocks[i:i + 100]
            r = self._request_with_retry(
                "PATCH",
                f"{NOTION_API_BASE}/blocks/{page_id}/children",
                json={"children": batch},
            )
            self._recover_broken_image_blocks(page_id, batch, r)
            time.sleep(SLEEP_NOTION_BATCH)

    def _recover_broken_image_blocks(
        self,
        page_id: str,
        batch: List[Dict[str, Any]],
        response: requests.Response,
    ) -> None:
        """Re-appends any created image block whose external URL was dropped or malformed by Notion."""
        if not any(b.get("type") == "image" for b in batch):
            return
        try:
            results = response.json().get("results", [])
        except Exception:
            return
        if not isinstance(results, list):
            return

        prev_id = ""
        for idx, created in enumerate(results):
            bid = created.get("id", "")
            if created.get("type") == "image":
                ext_url = created.get("image", {}).get("external", {}).get("url", "")
                orig_url = batch[idx].get("image", {}).get("external", {}).get("url", "") if idx < len(batch) else ""
                if not ext_url and orig_url and bid:
                    sep = "&" if "?" in orig_url else "?"
                    refreshed_url = f"{orig_url}{sep}v={int(time.time())}"
                    try:
                        self._request_with_retry("DELETE", f"{NOTION_API_BASE}/blocks/{bid}")
                        payload: Dict[str, Any] = {
                            "children": [{
                                "object": "block",
                                "type": "image",
                                "image": {"type": "external", "external": {"url": refreshed_url}},
                            }]
                        }
                        if prev_id:
                            payload["after"] = prev_id
                        r_new = self._request_with_retry(
                            "PATCH",
                            f"{NOTION_API_BASE}/blocks/{page_id}/children",
                            json=payload,
                        )
                        new_results = r_new.json().get("results", [])
                        if new_results:
                            bid = new_results[0].get("id", bid)
                    except Exception:
                        pass
            if bid:
                prev_id = bid

    def archive_page(self, page_id: str) -> None:
        try:
            self._request_with_retry(
                "PATCH",
                f"{NOTION_API_BASE}/pages/{page_id}",
                json={"archived": True},
            )
        except Exception as exc:
            print(f"    [ATTENZIONE] Impossibile archiviare la pagina orfana {page_id}: {exc}")
