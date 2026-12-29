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

    # -----------------------------------------------------------------------
    # Private Encrypted Backup Storage & Native PocketBase Backups API
    # -----------------------------------------------------------------------
    @staticmethod
    def _redact_text(text: str) -> str:
        import re as _re
        return _re.sub(r"(token=)[^&\s\"']+", r"\1[REDACTED]", str(text or ""))

    def health_check(self, timeout: int = 8) -> Dict[str, Any]:
        if not self.base_url:
            return {"reachable": False, "configured": False, "detail": "POCKETBASE_URL not configured"}
        req = urllib.request.Request(f"{self.base_url}/api/health", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                data = json.loads(raw) if raw else {}
                return {
                    "reachable": resp.status == 200,
                    "configured": self.enabled,
                    "status_code": resp.status,
                    "message": data.get("message", "OK"),
                }
        except Exception as e:
            return {"reachable": False, "configured": self.enabled, "detail": self._redact_text(str(e))}

    def get_file_token(self) -> str:
        res = self._request("POST", "/api/files/token")
        tok = (res or {}).get("token", "")
        if not tok:
            raise RuntimeError("PocketBase did not return a file token")
        return tok

    def ensure_backup_collection(self, collection_name: Optional[str] = None) -> Dict[str, Any]:
        """Create or verify the private, superuser-only `lvt_database_backups` collection
        with a protected file field (`protected: true`, restrictive null rules = superuser only).
        """
        col_name = collection_name or config.POCKETBASE_BACKUP_COLLECTION
        if not self._token:
            self.auth_admin()
        existing = self._request("GET", "/api/collections?perPage=200")
        by_name = {c["name"]: c for c in existing.get("items", [])}
        if col_name in by_name:
            col = by_name[col_name]
            # Enforce restrictive superuser-only rules if any rule was accidentally opened
            if any(col.get(k) is not None for k in ("listRule", "viewRule", "createRule", "updateRule", "deleteRule")):
                col = self._request(
                    "PATCH",
                    f"/api/collections/{col['id']}",
                    body={
                        "listRule": None,
                        "viewRule": None,
                        "createRule": None,
                        "updateRule": None,
                        "deleteRule": None,
                    },
                )
            return col

        v23_fields = [
            {"name": "backup_id", "type": "text", "required": True},
            {"name": "source_instance", "type": "text"},
            {"name": "database_engine", "type": "text"},
            {"name": "backup_type", "type": "text"},
            {"name": "created_timestamp", "type": "text"},
            {"name": "schema_version", "type": "text"},
            {"name": "original_size", "type": "number"},
            {"name": "compressed_size", "type": "number"},
            {"name": "encrypted_size", "type": "number"},
            {"name": "sha256_checksum", "type": "text"},
            {"name": "sha256_encrypted", "type": "text"},
            {"name": "encryption_meta", "type": "text"},
            {"name": "verification_status", "type": "text"},
            {"name": "manifest_json", "type": "text"},
            {
                "name": "backup_file",
                "type": "file",
                "maxSelect": 1,
                "maxSize": 104857600,  # 100 MB (LVTOJ compressed SQLite is ~0.2-5 MB)
                "protected": True,
                "thumbs": [],
            },
        ]
        body: Dict[str, Any] = {
            "name": col_name,
            "type": "base",
            "listRule": None,
            "viewRule": None,
            "createRule": None,
            "updateRule": None,
            "deleteRule": None,
        }
        if self._is_v23 is not False:
            body["fields"] = v23_fields
        else:
            # Legacy PB <0.23 schema format
            legacy_schema = []
            for f in v23_fields:
                if f["type"] == "file":
                    legacy_schema.append({
                        "name": f["name"],
                        "type": "file",
                        "options": {"maxSelect": 1, "maxSize": f["maxSize"], "protected": True},
                    })
                else:
                    legacy_schema.append({"name": f["name"], "type": f["type"], "required": bool(f.get("required"))})
            body["schema"] = legacy_schema
        return self._request("POST", "/api/collections", body=body)

    def upload_backup_record(
        self,
        collection_name: str,
        fields: Dict[str, Any],
        file_path: str,
        file_name: str,
        *,
        timeout: int = 120,
    ) -> Dict[str, Any]:
        """Stream-upload an encrypted backup file as multipart/form-data to PocketBase
        without loading large files into RAM (uses httpx streaming or stdlib http.client).
        """
        import http.client
        import os
        import uuid as _uuid

        if not self._token:
            self.auth_admin()

        boundary = f"----LVTOJBackupBoundary{_uuid.uuid4().hex}"
        preamble_parts: List[bytes] = []
        for k, v in fields.items():
            if v is None:
                continue
            preamble_parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n".encode("utf-8")
            )
        safe_fname = os.path.basename(file_name).replace('"', "_")
        preamble_parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="backup_file"; filename="{safe_fname}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        )
        preamble = b"".join(preamble_parts)
        epilogue = f"\r\n--{boundary}--\r\n".encode("utf-8")
        file_size = os.path.getsize(file_path)
        total_len = len(preamble) + file_size + len(epilogue)

        parsed = urllib.parse.urlsplit(self.base_url)
        path = f"{parsed.path.rstrip('/')}/api/collections/{urllib.parse.quote(collection_name)}/records"

        for attempt in range(2):
            conn = (
                http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
                if parsed.scheme == "https"
                else http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
            )
            try:
                conn.putrequest("POST", path)
                conn.putheader("Authorization", self._token)
                conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
                conn.putheader("Content-Length", str(total_len))
                conn.endheaders()
                conn.send(preamble)
                with open(file_path, "rb") as fh:
                    while True:
                        chunk = fh.read(262144)
                        if not chunk:
                            break
                        conn.send(chunk)
                conn.send(epilogue)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="ignore")
                if resp.status in (401, 403) and attempt == 0:
                    self.auth_admin()
                    continue
                if resp.status >= 400:
                    raise RuntimeError(f"PocketBase upload HTTP {resp.status}: {self._redact_text(raw[:400])}")
                return json.loads(raw) if raw else {}
            finally:
                conn.close()
        raise RuntimeError("PocketBase upload failed after re-authentication")

    def download_backup_file_stream(
        self,
        collection_id_or_name: str,
        record_id: str,
        file_name: str,
        dest_path: str,
        *,
        timeout: int = 180,
    ) -> int:
        """Stream-download a protected backup file from a PocketBase record using a short-lived file token."""
        file_token = self.get_file_token()
        url = (
            f"{self.base_url}/api/files/"
            f"{urllib.parse.quote(collection_id_or_name)}/"
            f"{urllib.parse.quote(record_id)}/"
            f"{urllib.parse.quote(file_name)}"
            f"?token={urllib.parse.quote(file_token)}"
        )
        req = urllib.request.Request(url, method="GET")
        written = 0
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest_path, "wb") as out:
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
        except Exception as e:
            raise RuntimeError(f"PocketBase file download failed: {self._redact_text(str(e))}")
        return written

    def delete_backup_record(self, collection_name: str, record_id: str) -> None:
        self._request("DELETE", f"/api/collections/{urllib.parse.quote(collection_name)}/records/{urllib.parse.quote(record_id)}")

    def list_backup_records(self, collection_name: Optional[str] = None) -> List[Dict[str, Any]]:
        col = collection_name or config.POCKETBASE_BACKUP_COLLECTION
        return self.list_all(col)

    # Native PocketBase `/api/backups` endpoints
    def list_pb_backups(self) -> List[Dict[str, Any]]:
        res = self._request("GET", "/api/backups")
        return res if isinstance(res, list) else []

    def create_pb_backup(self, name: Optional[str] = None) -> None:
        body = {"name": name} if name else {}
        self._request("POST", "/api/backups", body=body)

    def download_pb_backup_stream(self, key: str, dest_path: str, *, timeout: int = 300) -> int:
        """Stream-download a PocketBase server backup zip using a short-lived file token."""
        file_token = self.get_file_token()
        url = f"{self.base_url}/api/backups/{urllib.parse.quote(key)}?token={urllib.parse.quote(file_token)}"
        req = urllib.request.Request(url, method="GET")
        written = 0
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest_path, "wb") as out:
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
        except Exception as e:
            raise RuntimeError(f"PocketBase backup download failed: {self._redact_text(str(e))}")
        return written

    def delete_pb_backup(self, key: str) -> None:
        self._request("DELETE", f"/api/backups/{urllib.parse.quote(key)}")

    def restore_pb_backup(self, key: str) -> None:
        """Invoke PocketBase's native backup restoration API (never mutates pb_data/data.db directly)."""
        self._request("POST", f"/api/backups/{urllib.parse.quote(key)}/restore")
