import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from . import config


COLLECTION_SCHEMAS = [
    {
        "name": "lvtoj_users",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "username", "type": "text", "required": True},
            {"name": "display_name", "type": "text"},
            {"name": "pending_username", "type": "text"},
            {"name": "password_hash", "type": "text", "required": True},
            {"name": "role", "type": "text"},
            {"name": "team_role", "type": "text"},
            {"name": "is_approved", "type": "bool"},
            {"name": "is_banned", "type": "bool"},
            {"name": "locked_until", "type": "text"},
            {"name": "about_me", "type": "text"},
            {"name": "avatar_url", "type": "text"},
            {"name": "pending_avatar_url", "type": "text"},
            {"name": "must_change_password", "type": "bool"},
            {"name": "google_sub", "type": "text"},
            {"name": "google_email", "type": "text"},
            {"name": "created_at", "type": "text"},
        ],
    },
    {
        "name": "lvtoj_problems",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "code", "type": "text", "required": True},
            {"name": "title", "type": "text", "required": True},
            {"name": "title_en", "type": "text"},
            {"name": "statement_md", "type": "text"},
            {"name": "statement_md_en", "type": "text"},
            {"name": "subtask_config", "type": "text"},
            {"name": "difficulty", "type": "text"},
            {"name": "tags", "type": "text"},
            {"name": "category", "type": "text"},
            {"name": "year", "type": "number"},
            {"name": "points", "type": "number"},
            {"name": "is_public", "type": "bool"},
            {"name": "allowed_role", "type": "text"},
            {"name": "time_limit_ms", "type": "number"},
            {"name": "memory_limit_mb", "type": "number"},
            {"name": "io_filename", "type": "text"},
            {"name": "sample_input", "type": "text"},
            {"name": "sample_output", "type": "text"},
            {"name": "created_at", "type": "text"},
        ],
    },
    {
        "name": "lvtoj_test_cases",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "problem_id", "type": "number", "required": True},
            {"name": "input_data", "type": "text"},
            {"name": "expected_output", "type": "text"},
            {"name": "is_sample", "type": "bool"},
            {"name": "order_index", "type": "number"},
            {"name": "subtask", "type": "number"},
        ],
    },
    {
        "name": "lvtoj_exams",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "code", "type": "text", "required": True},
            {"name": "title", "type": "text", "required": True},
            {"name": "category", "type": "text"},
            {"name": "scope", "type": "text"},
            {"name": "organizer", "type": "text"},
            {"name": "year", "type": "number"},
            {"name": "exam_date", "type": "text"},
            {"name": "description", "type": "text"},
            {"name": "is_public", "type": "bool"},
            {"name": "allowed_role", "type": "text"},
            {"name": "created_at", "type": "text"},
        ],
    },
    {
        "name": "lvtoj_exam_problems",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "exam_id", "type": "number", "required": True},
            {"name": "problem_id", "type": "number", "required": True},
            {"name": "points", "type": "number"},
            {"name": "order_index", "type": "number"},
        ],
    },
    {
        "name": "lvtoj_contests",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "code", "type": "text", "required": True},
            {"name": "title", "type": "text", "required": True},
            {"name": "description", "type": "text"},
            {"name": "start_time", "type": "text"},
            {"name": "end_time", "type": "text"},
            {"name": "password_hash", "type": "text"},
            {"name": "is_public", "type": "bool"},
            {"name": "allowed_role", "type": "text"},
            {"name": "created_at", "type": "text"},
        ],
    },
    {
        "name": "lvtoj_contest_problems",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "contest_id", "type": "number", "required": True},
            {"name": "problem_id", "type": "number", "required": True},
            {"name": "points", "type": "number"},
            {"name": "order_index", "type": "number"},
        ],
    },
    {
        "name": "lvtoj_contest_participants",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "contest_id", "type": "number", "required": True},
            {"name": "user_id", "type": "number", "required": True},
            {"name": "joined_at", "type": "text"},
        ],
    },
    {
        "name": "lvtoj_submissions",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "user_id", "type": "number", "required": True},
            {"name": "problem_id", "type": "number", "required": True},
            {"name": "contest_id", "type": "number"},
            {"name": "language", "type": "text"},
            {"name": "source_code", "type": "text"},
            {"name": "verdict", "type": "text"},
            {"name": "verdict_source", "type": "text"},
            {"name": "execution_time_ms", "type": "number"},
            {"name": "passed_tests", "type": "number"},
            {"name": "total_tests", "type": "number"},
            {"name": "created_at", "type": "text"},
        ],
    },
    {
        "name": "lvtoj_comments",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "problem_id", "type": "number", "required": True},
            {"name": "user_id", "type": "number", "required": True},
            {"name": "content", "type": "text"},
            {"name": "is_approved", "type": "bool"},
            {"name": "created_at", "type": "text"},
        ],
    },
    {
        "name": "lvtoj_notifications",
        "type": "base",
        "schema": [
            {"name": "legacy_id", "type": "number", "required": True},
            {"name": "user_id", "type": "number", "required": True},
            {"name": "kind", "type": "text"},
            {"name": "title", "type": "text", "required": True},
            {"name": "message", "type": "text"},
            {"name": "link", "type": "text"},
            {"name": "is_read", "type": "bool"},
            {"name": "created_at", "type": "text"},
        ],
    },
]


class PocketBaseClient:
    def __init__(self, base_url: str = "", email: str = "", password: str = ""):
        self.base_url = (base_url or config.POCKETBASE_URL).rstrip("/")
        self.email = email or config.POCKETBASE_ADMIN_EMAIL
        self.password = password or config.POCKETBASE_ADMIN_PASSWORD
        self._token: str = ""
        self._is_v23: Optional[bool] = None
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.email and self.password)

    def _request(self, method: str, path: str, body: Optional[dict] = None, retry_auth: bool = True) -> Any:
        if not self._token and retry_auth:
            self.auth_admin()
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = self._token
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and retry_auth:
                self.auth_admin()
                return self._request(method, path, body=body, retry_auth=False)
            detail = e.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"PocketBase {method} {path} HTTP {e.code}: {detail}")

    def auth_admin(self) -> str:
        with self._lock:
            payload = json.dumps({"identity": self.email, "password": self.password}).encode("utf-8")
            endpoints = [
                ("/api/collections/_superusers/auth-with-password", True),
                ("/api/admins/auth-with-password", False),
            ]
            last_err: Optional[Exception] = None
            for ep, is_v23 in endpoints:
                req = urllib.request.Request(
                    f"{self.base_url}{ep}",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                    self._token = res["token"]
                    self._is_v23 = is_v23
                    return self._token
                except urllib.error.HTTPError as e:
                    last_err = e
                    if e.code == 404:
                        continue
                    raise
            if last_err:
                raise last_err
            raise RuntimeError("PocketBase admin auth failed")

    def ensure_collections(self):
        existing = self._request("GET", "/api/collections?perPage=200")
        by_name = {c["name"]: c for c in existing.get("items", [])}
        for spec in COLLECTION_SCHEMAS:
            c = by_name.get(spec["name"])
            if not c:
                body = dict(spec)
                if self._is_v23 is not False and "schema" in body:
                    body["fields"] = body.pop("schema")
                self._request("POST", "/api/collections", body=body)
            else:
                field_key = "fields" if "fields" in c else "schema"
                existing_fields = c.get(field_key, [])
                existing_fnames = {f.get("name") for f in existing_fields}
                missing_fields = [f for f in spec.get("schema", []) if f.get("name") not in existing_fnames]
                if missing_fields:
                    new_schema = list(existing_fields) + missing_fields
                    try:
                        self._request("PATCH", f"/api/collections/{c['id']}", body={field_key: new_schema})
                    except Exception:
                        pass

    def list_all(self, collection: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        page = 1
        while True:
            res = self._request("GET", f"/api/collections/{collection}/records?page={page}&perPage=500")
            batch = res.get("items", [])
            items.extend(batch)
            if page >= res.get("totalPages", 1) or not batch:
                break
            page += 1
        return items

    def get_by_legacy_id(self, collection: str, legacy_id: int) -> Optional[Dict[str, Any]]:
        flt = urllib.parse.quote(f"legacy_id={legacy_id}")
        res = self._request("GET", f"/api/collections/{collection}/records?filter={flt}&perPage=1")
        items = res.get("items", [])
        return items[0] if items else None

    def upsert_by_legacy_id(self, collection: str, legacy_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {**data, "legacy_id": legacy_id}
        existing = self.get_by_legacy_id(collection, legacy_id)
        if existing:
            return self._request("PATCH", f"/api/collections/{collection}/records/{existing['id']}", body=payload)
        return self._request("POST", f"/api/collections/{collection}/records", body=payload)

    def delete_by_legacy_id(self, collection: str, legacy_id: int) -> None:
        existing = self.get_by_legacy_id(collection, legacy_id)
        if existing:
            self._request("DELETE", f"/api/collections/{collection}/records/{existing['id']}")
