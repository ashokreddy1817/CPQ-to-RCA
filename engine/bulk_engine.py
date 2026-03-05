"""
REST Insert Engine  |  v4 — REST-Primary Edition
=================================================
Replaces Bulk API 2.0 with a pure REST approach that works reliably
on ALL Salesforce org types, including Developer Edition.

Why REST instead of Bulk API?
  - Developer Edition orgs return UNSUPPORTED_CLIENT on Bulk API job creation
  - Bulk API adds 2-10s latency per object just for job creation/polling
  - REST gives per-record success/failure immediately — no polling needed
  - REST Composite (batch=25) is the Salesforce hard limit per request
  - Individual fallback on composite failure gives exact per-record errors
  - ID capture is immediate: parent ID registered before child insert begins

Insert strategy (in order):
  1. REST Composite  — batches of 25, allOrNone=False, non-blocking
  2. Per-record REST — individual POST for any batch where composite fails

Error classes:
  STORAGE_LIMIT_EXCEEDED   → org is full (prominent banner warning)
  FIELD_INTEGRITY_EXCEPTION → bad picklist or type value
  REQUIRED_FIELD_MISSING    → missing required field — fix transformer/mapping
  DUPLICATE_VALUE           → record already exists
  INVALID_FIELD             → field not on this org — fix schema filter
  OTHER                     → any other Salesforce error
"""
import json, logging, os, requests
from typing import Dict, List, Optional, Tuple
from enum import Enum

logger = logging.getLogger(__name__)

COMPOSITE_BATCH = 25    # Salesforce hard limit per composite request


class ErrorClass(str, Enum):
    STORAGE_LIMIT   = "STORAGE_LIMIT_EXCEEDED"
    FIELD_INTEGRITY = "FIELD_INTEGRITY_EXCEPTION"
    REQUIRED_MISSING= "REQUIRED_FIELD_MISSING"
    DUPLICATE       = "DUPLICATE_VALUE"
    INVALID_FIELD   = "INVALID_FIELD"
    INVALID_TYPE    = "INVALID_TYPE"
    ENTITY_NOT_FOUND= "ENTITY_IS_DELETED"
    OTHER           = "OTHER"


def classify_error(error_str: str) -> ErrorClass:
    e = str(error_str).upper()
    if "STORAGE_LIMIT_EXCEEDED" in e or "STORAGE LIMIT" in e:
        return ErrorClass.STORAGE_LIMIT
    if "FIELD_INTEGRITY_EXCEPTION" in e:
        return ErrorClass.FIELD_INTEGRITY
    if "REQUIRED_FIELD_MISSING" in e:
        return ErrorClass.REQUIRED_MISSING
    if "DUPLICATE_VALUE" in e or "DUPLICATES_DETECTED" in e:
        return ErrorClass.DUPLICATE
    if "INVALID_FIELD" in e or "NO_SUCH_COLUMN" in e:
        return ErrorClass.INVALID_FIELD
    if "INVALID_TYPE" in e or "CANNOT_INSERT_UPDATE_ACTIVATE_ENTITY" in e:
        return ErrorClass.INVALID_TYPE
    if "ENTITY_IS_DELETED" in e or "NOT_FOUND" in e:
        return ErrorClass.ENTITY_NOT_FOUND
    return ErrorClass.OTHER


class BulkAPIEngine:
    """
    REST-first insert engine (named BulkAPIEngine for loader.py compatibility).

    Uses REST Composite (batch=25, allOrNone=False) as the primary path.
    Falls back to individual POST per record if composite fails at the HTTP level.
    No Bulk API 2.0 job creation — works on all org types including Developer Edition.
    """

    def __init__(self, conn, data_dir: str = "data"):
        self.conn     = conn
        self.data_dir = data_dir
        self.fail_dir = os.path.join(data_dir, "failed")
        self.succ_dir = os.path.join(data_dir, "success")
        os.makedirs(self.fail_dir, exist_ok=True)
        os.makedirs(self.succ_dir, exist_ok=True)

    # ── Public API ────────────────────────────────────────────────────────────

    def insert(self, sobject: str, records: List[Dict],
               session_id: str = "") -> Dict:
        """
        Insert records via REST Composite with per-record fallback.
        Returns unified result dict with success/failed and error_breakdown.
        """
        if not records:
            return self._empty_result()

        logger.info(f"  [rest] Inserting {len(records)} {sobject}...")

        all_success: List[Dict] = []
        all_failed:  List[Dict] = []
        n_batches = (len(records) + COMPOSITE_BATCH - 1) // COMPOSITE_BATCH

        for batch_start in range(0, len(records), COMPOSITE_BATCH):
            batch     = records[batch_start : batch_start + COMPOSITE_BATCH]
            batch_num = batch_start // COMPOSITE_BATCH + 1
            logger.debug(f"    [rest] Batch {batch_num}/{n_batches}: {len(batch)} records")

            ok, failed = self._composite_batch(sobject, batch, batch_start)
            all_success.extend(ok)
            all_failed.extend(failed)

        result = {
            "success":       all_success,
            "failed":        all_failed,
            "success_count": len(all_success),
            "failed_count":  len(all_failed),
            "api":           "REST",
        }
        result = self._classify_failures(result)
        self._save_results(sobject, result, session_id)

        pct = result["success_count"] / len(records) * 100 if records else 0
        logger.info(f"  [rest] {sobject}: {result['success_count']}/{len(records)} OK ({pct:.0f}%)")
        if result["failed_count"]:
            self._log_error_summary(sobject, result)

        return result

    def upsert(self, sobject: str, records: List[Dict],
               external_id_field: str, session_id: str = "") -> Dict:
        """Upsert via REST PATCH on external ID field."""
        if not records:
            return self._empty_result()
        logger.info(f"  [rest] Upserting {len(records)} {sobject} on {external_id_field}...")
        all_success, all_failed = [], []

        for i, rec in enumerate(records):
            ext_val = rec.get(external_id_field)
            if not ext_val:
                ok, fail = self._single_insert(sobject, rec, i)
            else:
                payload = {k: v for k, v in rec.items()
                           if k != external_id_field and v is not None}
                url = (f"{self.conn.base_url}/sobjects/{sobject}"
                       f"/{external_id_field}/{ext_val}")
                resp = requests.patch(url, headers=self.conn.headers,
                                      json=payload, timeout=30)
                if resp.status_code in (200, 201, 204):
                    body = resp.json() if resp.text else {}
                    ok   = [{"sf__Id": body.get("id", ext_val),
                              "sf__Created": resp.status_code == 201}]
                    fail = []
                else:
                    ok, fail = [], [{"sf__Error": self._parse_error(resp), "record_index": i}]
            all_success.extend(ok)
            all_failed.extend(fail)

        result = {
            "success":       all_success,
            "failed":        all_failed,
            "success_count": len(all_success),
            "failed_count":  len(all_failed),
            "api":           "REST",
        }
        result = self._classify_failures(result)
        self._save_results(sobject, result, session_id)
        return result

    # ── REST Composite (primary) ──────────────────────────────────────────────

    def _composite_batch(self, sobject: str, batch: List[Dict],
                         base_index: int) -> Tuple[List, List]:
        """
        Send up to 25 records via REST Composite, allOrNone=False.
        Falls back to per-record mode if the composite endpoint itself errors.
        """
        sub_requests = [
            {
                "method":      "POST",
                "url":         f"/services/data/v{self.conn.api_version}/sobjects/{sobject}",
                "referenceId": f"ref{base_index + j}",
                "body":        rec,
            }
            for j, rec in enumerate(batch)
        ]

        try:
            resp = requests.post(
                f"{self.conn.base_url}/composite",
                headers=self.conn.headers,
                json={"allOrNone": False, "compositeRequest": sub_requests},
                timeout=60,
            )
        except requests.exceptions.RequestException as e:
            logger.warning(f"    [rest] Composite request error ({e}), switching to per-record...")
            return self._individual_batch(sobject, batch, base_index)

        if not resp.ok:
            logger.warning(
                f"    [rest] Composite endpoint error [{resp.status_code}], "
                f"switching to per-record mode...")
            return self._individual_batch(sobject, batch, base_index)

        ok, failed = [], []
        for j, result in enumerate(resp.json().get("compositeResponse", [])):
            body      = result.get("body", {})
            http_code = result.get("httpStatusCode", 0)
            idx       = base_index + j

            if http_code in (200, 201) and isinstance(body, dict):
                sf_id = body.get("id")
                if sf_id:
                    ok.append({"sf__Id": sf_id, "sf__Created": http_code == 201,
                               "record_index": idx})   # ← index into original records list
                else:
                    failed.append({"sf__Error": json.dumps(body)[:300], "record_index": idx})
            else:
                if isinstance(body, list) and body:
                    err = json.dumps(body[0])[:300]
                elif isinstance(body, dict):
                    err = json.dumps(body)[:300]
                else:
                    err = str(body)[:300]
                failed.append({"sf__Error": err, "record_index": idx})

        return ok, failed

    # ── Per-record fallback ───────────────────────────────────────────────────

    def _individual_batch(self, sobject: str, batch: List[Dict],
                          base_index: int) -> Tuple[List, List]:
        """Insert each record individually. Used when composite endpoint errors."""
        ok, failed = [], []
        for j, rec in enumerate(batch):
            s, f = self._single_insert(sobject, rec, base_index + j)
            ok.extend(s)
            failed.extend(f)
        return ok, failed

    def _single_insert(self, sobject: str, rec: Dict,
                       record_index: int) -> Tuple[List, List]:
        """Insert a single record via POST /sobjects/{sobject}."""
        try:
            resp = requests.post(
                f"{self.conn.base_url}/sobjects/{sobject}",
                headers=self.conn.headers,
                json=rec,
                timeout=30,
            )
        except requests.exceptions.RequestException as e:
            return [], [{"sf__Error": f"RequestException: {e}", "record_index": record_index}]

        if resp.status_code in (200, 201):
            body  = resp.json()
            sf_id = body.get("id")
            if sf_id:
                return [{"sf__Id": sf_id, "sf__Created": True,
                         "record_index": record_index}], []
            return [], [{"sf__Error": json.dumps(body)[:300], "record_index": record_index}]
        else:
            return [], [{"sf__Error": self._parse_error(resp), "record_index": record_index}]

    # ── Error handling ────────────────────────────────────────────────────────

    def _parse_error(self, resp: requests.Response) -> str:
        try:
            body = resp.json()
            if isinstance(body, list) and body:
                e = body[0]
                code = e.get("errorCode", "")
                msg  = e.get("message", "")
                return f"{code}: {msg}"[:300] if code else str(body[0])[:300]
            if isinstance(body, dict):
                code = body.get("errorCode", "")
                msg  = body.get("message", "")
                return f"{code}: {msg}"[:300] if code else str(body)[:300]
            return str(body)[:300]
        except Exception:
            return resp.text[:300]

    def _classify_failures(self, result: Dict) -> Dict:
        breakdown: Dict[str, List] = {ec.value: [] for ec in ErrorClass}
        for fail in result.get("failed", []):
            err_str = (fail.get("sf__Error") or fail.get("errors")
                       or fail.get("message") or str(fail))
            cls = classify_error(str(err_str))
            breakdown[cls.value].append({
                "error":  str(err_str)[:300],
                "record": fail.get("record_index", ""),
            })
        for cls, items in breakdown.items():
            if items:
                logger.warning(f"    [rest] {cls}: {len(items)} records")
        result["error_breakdown"] = {k: v for k, v in breakdown.items() if v}
        return result

    def _log_error_summary(self, sobject: str, result: Dict):
        breakdown = result.get("error_breakdown", {})
        if not breakdown:
            return
        logger.error(f"  Error breakdown for {sobject}:")
        for cls, items in breakdown.items():
            if items:
                sample = items[0]["error"][:150]
                logger.error(f"    {cls} ({len(items)}): {sample}")
        # Storage limit gets a prominent banner
        if ErrorClass.STORAGE_LIMIT.value in breakdown and breakdown[ErrorClass.STORAGE_LIMIT.value]:
            n = len(breakdown[ErrorClass.STORAGE_LIMIT.value])
            logger.error(
                f"\n  ╔═══════════════════════════════════════════════════════╗\n"
                f"  ║  STORAGE_LIMIT_EXCEEDED on {n} {sobject} records\n"
                f"  ║  Your target org is full. You must:\n"
                f"  ║    Option 1: Setup → Data → Storage Usage → delete old records\n"
                f"  ║    Option 2: Use a fresh Developer Edition org as target\n"
                f"  ╚═══════════════════════════════════════════════════════╝")

    # ── Output files ──────────────────────────────────────────────────────────

    def _save_results(self, sobject: str, result: Dict, session_id: str):
        ts = session_id or "run"
        if result.get("success"):
            path = os.path.join(self.succ_dir, f"{sobject}_{ts}_success.json")
            with open(path, "w") as f:
                json.dump(result["success"], f, indent=2)
        if result.get("failed"):
            path = os.path.join(self.fail_dir, f"{sobject}_{ts}_failed.json")
            with open(path, "w") as f:
                json.dump({
                    "sobject":         sobject,
                    "failed_count":    result["failed_count"],
                    "error_breakdown": result.get("error_breakdown", {}),
                    "records":         result["failed"],
                }, f, indent=2)
            logger.error(f"    [rest] Failures saved → {path}")

    @staticmethod
    def _empty_result() -> Dict:
        return {
            "success":         [],
            "failed":          [],
            "success_count":   0,
            "failed_count":    0,
            "error_breakdown": {},
            "api":             "REST",
        }
