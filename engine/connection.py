"""
Salesforce Connection Manager  |  v3 — Full Engine Edition
============================================================
New in this version:
  - patch_record()     : PATCH a single record for deferred relationship repair
  - query_delta()      : extract only records modified after a given date (delta mode)
  - get_createable_fields() : returns only createable fields from target org describe
  - filter_for_insert() : strips non-createable + system fields before insert
  - object_exists()    : cached — no repeat API calls
  - bulk_insert/upsert : delegates to BulkAPIEngine
"""
import subprocess, json, logging, requests, time
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)

COMPOSITE_BATCH = 25   # Salesforce hard limit — never raise
SYSTEM_FIELDS   = frozenset({
    "Id", "CreatedDate", "CreatedById", "LastModifiedDate", "LastModifiedById",
    "SystemModstamp", "IsDeleted", "LastActivityDate", "LastViewedDate",
    "LastReferencedDate", "UserRecordAccessId", "MasterRecordId",
})

# Fields that must ALWAYS be included in INSERT payloads regardless of the org's
# createable=False flag. Some RCA orgs mark these as non-createable in describe()
# but Salesforce actually requires them at insert time and rejects without them.
# REQUIRED_FIELD_MISSING: [ParentProductId] is the canonical symptom.
FORCE_INCLUDE_FIELDS: Dict[str, Set[str]] = {
    "ProductComponentGroup": {"ParentProductId", "Sequence"},
    "ProductRelatedComponent": {"ParentProductId", "ChildProductId"},
    "PricebookEntry": {"Pricebook2Id", "Product2Id", "UnitPrice"},
    "QuoteLineItem":  {"QuoteId", "PricebookEntryId", "Product2Id"},
    "OrderItem":      {"OrderId", "PricebookEntryId", "Product2Id"},
}


def run_sf(cmd: str) -> int:
    return subprocess.run(cmd, shell=True).returncode


def run_sf_json(cmd: str) -> dict:
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    raw = r.stdout.strip().lstrip("\ufeff")
    if not raw:
        raise RuntimeError(f"No output from: {cmd}\nSTDERR: {r.stderr}")
    return json.loads(raw)


class OrgConnection:
    def __init__(self, alias: str, instance_url: str, access_token: str,
                 api_version: str = "59.0"):
        self.alias        = alias
        self.instance_url = instance_url.rstrip("/")
        self.access_token = access_token
        self.api_version  = api_version

        # Schema caches
        self._field_meta:    Dict[str, List[Dict]] = {}
        self._createable:    Dict[str, Set[str]]   = {}
        self._all_fields:    Dict[str, Set[str]]   = {}
        self._object_exists: Dict[str, bool]       = {}

    # ── URLs / headers ────────────────────────────────────────────────────────

    @property
    def base_url(self) -> str:
        return f"{self.instance_url}/services/data/v{self.api_version}"

    @property
    def headers(self) -> Dict:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type":  "application/json",
            "Accept":        "application/json",
        }

    # ── SOQL query with full pagination ───────────────────────────────────────

    def query(self, soql: str) -> List[Dict]:
        """Execute SOQL with automatic nextRecordsUrl pagination. No record cap."""
        soql    = " ".join(soql.split())
        records = []
        url     = f"{self.base_url}/query/?q={requests.utils.quote(soql)}"

        while url:
            resp = requests.get(
                url if url.startswith("http") else self.instance_url + url,
                headers=self.headers)
            if not resp.ok:
                try:    detail = resp.json()
                except: detail = resp.text
                raise RuntimeError(
                    f"Query failed [{resp.status_code}]: {detail}\nSOQL: {soql[:300]}")
            data = resp.json()
            records.extend(data.get("records", []))
            url = data.get("nextRecordsUrl")

        logger.info(f"  [{self.alias}] query → {len(records)} records")
        return records

    def query_delta(self, soql_base: str, since_date: str) -> List[Dict]:
        """
        Append a LastModifiedDate filter to extract only recently-changed records.
        since_date format: "2024-01-01T00:00:00Z"

        Example:
            query_delta("SELECT Id, Name FROM Product2", "2024-06-01T00:00:00Z")
            → "SELECT Id, Name FROM Product2 WHERE LastModifiedDate > 2024-06-01T00:00:00Z"
        """
        soql = soql_base.strip()
        if "WHERE" in soql.upper():
            soql += f" AND LastModifiedDate > {since_date}"
        else:
            soql += f" WHERE LastModifiedDate > {since_date}"
        logger.info(f"  [delta] Filter: LastModifiedDate > {since_date}")
        return self.query(soql)

    def safe_query(self, soql_full: str, soql_fallback: str) -> List[Dict]:
        try:
            return self.query(soql_full)
        except Exception as e:
            logger.warning(f"  Full query failed ({str(e)[:80]}), trying fallback")
            return self.query(soql_fallback)

    # ── Schema discovery ──────────────────────────────────────────────────────

    def _describe(self, sobject: str) -> List[Dict]:
        """Return raw field descriptors for an object (cached)."""
        if sobject not in self._field_meta:
            resp = requests.get(
                f"{self.base_url}/sobjects/{sobject}/describe",
                headers=self.headers)
            if resp.ok:
                self._field_meta[sobject] = resp.json().get("fields", [])
            else:
                logger.warning(f"  describe({sobject}) failed [{resp.status_code}]")
                self._field_meta[sobject] = []
        return self._field_meta[sobject]

    def get_all_fields(self, sobject: str) -> Set[str]:
        if sobject not in self._all_fields:
            self._all_fields[sobject] = {f["name"] for f in self._describe(sobject)}
        return self._all_fields[sobject]

    def get_createable_fields(self, sobject: str) -> Set[str]:
        """
        Field names that are createable on this org.
        Excludes formula, calculated, compound address, and system fields.
        """
        if sobject not in self._createable:
            createable = set()
            for f in self._describe(sobject):
                if (f.get("createable")
                        and not f.get("calculated")
                        and f["type"] != "address"
                        and f["name"] not in SYSTEM_FIELDS):
                    createable.add(f["name"])
            self._createable[sobject] = createable
        return self._createable[sobject]

    # Legacy aliases
    def get_fields(self, sobject: str) -> List[str]:
        return list(self.get_all_fields(sobject))

    def get_fields_set(self, sobject: str) -> Set[str]:
        return self.get_all_fields(sobject)

    def object_exists(self, sobject: str) -> bool:
        """Cached existence check."""
        if sobject not in self._object_exists:
            try:
                self.query(f"SELECT Id FROM {sobject} LIMIT 1")
                self._object_exists[sobject] = True
            except Exception:
                self._object_exists[sobject] = False
        return self._object_exists[sobject]

    # ── Insert filtering ──────────────────────────────────────────────────────

    def filter_for_insert(self, sobject: str, records: List[Dict]) -> List[Dict]:
        """
        Strip every field that is not createable on this org.
        Called automatically by bulk_insert / rest_insert.

        FORCE_INCLUDE_FIELDS bypass: Some RCA orgs mark critical relationship
        fields (ParentProductId, PricebookEntryId, etc.) as non-createable in
        describe() but Salesforce actually REQUIRES them at insert time.
        Without this bypass those inserts fail with REQUIRED_FIELD_MISSING
        even though the value IS resolved and present in the payload.
        """
        allowed      = self.get_createable_fields(sobject)
        force_fields = FORCE_INCLUDE_FIELDS.get(sobject, set())
        cleaned      = []
        stripped_fx  = set()

        for rec in records:
            clean = {}
            for k, v in rec.items():
                if k.startswith("_") or k in SYSTEM_FIELDS:
                    continue
                if k not in allowed and k not in force_fields:
                    stripped_fx.add(k)
                    continue
                if v is None:
                    continue
                clean[k] = v
            cleaned.append(clean)

        if stripped_fx:
            logger.warning(
                f"  [filter] Stripped {len(stripped_fx)} non-createable fields "
                f"from {sobject}: {', '.join(sorted(stripped_fx))}")
        return cleaned

    # ── Record PATCH (for deferred relationship repair) ───────────────────────

    def patch_record(self, sobject: str, record_id: str,
                     fields: Dict) -> bool:
        """
        PATCH a single record with updated field values.
        Used by IDResolver.repair_deferred() to fix relationship fields
        after their parent records are inserted.
        """
        resp = requests.patch(
            f"{self.base_url}/sobjects/{sobject}/{record_id}",
            headers=self.headers,
            json=fields,
        )
        if resp.status_code == 204:   # Salesforce returns 204 No Content on success
            return True
        try:    err = resp.json()
        except: err = resp.text
        logger.error(
            f"  [patch] PATCH {sobject}/{record_id} failed "
            f"[{resp.status_code}]: {str(err)[:200]}")
        return False

    # ── REST Composite insert (batch=25) ──────────────────────────────────────

    def rest_insert(self, sobject: str, records: List[Dict]) -> Dict:
        """
        Direct REST Composite insert — used as final fallback.
        Calls filter_for_insert() first.
        """
        if not records:
            return {"success": [], "failed": [], "success_count": 0, "failed_count": 0}

        records = self.filter_for_insert(sobject, records)
        logger.info(f"  [rest] REST Composite → {len(records)} {sobject}")
        all_success, all_failed = [], []
        n_batches = (len(records) + COMPOSITE_BATCH - 1) // COMPOSITE_BATCH

        for batch_start in range(0, len(records), COMPOSITE_BATCH):
            batch     = records[batch_start: batch_start + COMPOSITE_BATCH]
            batch_num = batch_start // COMPOSITE_BATCH + 1
            logger.info(f"    Batch {batch_num}/{n_batches}: {len(batch)} records")

            sub_requests = [
                {
                    "method":      "POST",
                    "url":         f"/services/data/v{self.api_version}/sobjects/{sobject}",
                    "referenceId": f"r{batch_start + j}",
                    "body":        rec,
                }
                for j, rec in enumerate(batch)
            ]

            resp = requests.post(
                f"{self.base_url}/composite",
                headers=self.headers,
                json={"allOrNone": False, "compositeRequest": sub_requests},
            )

            if not resp.ok:
                logger.warning(
                    f"    Composite batch failed ({resp.status_code}), trying one-by-one...")
                for rec in batch:
                    r = requests.post(
                        f"{self.base_url}/sobjects/{sobject}",
                        headers=self.headers, json=rec)
                    body = r.json() if r.ok else {}
                    if r.ok and (body.get("success") or body.get("id")):
                        all_success.append({"sf__Id": body.get("id"), "sf__Created": True})
                    else:
                        try:    err = r.json()
                        except: err = r.text
                        all_failed.append({"sf__Error": str(err)[:300]})
                continue

            for result in resp.json().get("compositeResponse", []):
                body      = result.get("body", {})
                http_code = result.get("httpStatusCode", 0)
                if http_code in (200, 201) and isinstance(body, dict):
                    if body.get("success") or body.get("id"):
                        all_success.append({"sf__Id": body.get("id"), "sf__Created": True})
                    else:
                        all_failed.append({"sf__Error": json.dumps(body)[:300]})
                else:
                    err_msg = (json.dumps(body) if isinstance(body, (dict, list))
                               else str(body))[:300]
                    all_failed.append({"sf__Error": err_msg})

        return {
            "success":       all_success,
            "failed":        all_failed,
            "success_count": len(all_success),
            "failed_count":  len(all_failed),
        }

    # ── Main insert entry (delegates to BulkAPIEngine) ────────────────────────

    def bulk_insert(self, sobject: str, records: List[Dict],
                    batch_size: int = 200) -> Dict:
        """
        Attempt Bulk API 2.0 → fall back to REST Composite.
        filter_for_insert() applied before upload.
        """
        if not records:
            return {"success": [], "failed": [], "success_count": 0, "failed_count": 0}

        try:
            from engine.bulk_engine import BulkAPIEngine
            engine = BulkAPIEngine(self)
            clean  = self.filter_for_insert(sobject, records)
            return engine.insert(sobject, clean)
        except ImportError:
            pass
        except Exception as e:
            logger.warning(f"  BulkEngine error ({str(e)[:60]}), falling back to REST...")

        return self.rest_insert(sobject, records)


# ── Auth Manager ──────────────────────────────────────────────────────────────

class SalesforceAuthManager:
    SOURCE_ALIAS = "cpq_source_org"
    TARGET_ALIAS = "rca_target_org"

    def __init__(self, config: dict):
        self.config      = config
        self.api_version = config.get("migration", {}).get("api_version", "59.0")

    def _check_cli(self):
        r = subprocess.run("sf --version", shell=True, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(
                "SF CLI not installed. "
                "Get it from: https://developer.salesforce.com/tools/salesforcecli")
        logger.info(f"SF CLI: {r.stdout.strip().splitlines()[0]}")

    def authorize_orgs(self):
        self._check_cli()
        logger.info("=" * 60)
        logger.info("AUTHORIZING ORGS VIA BROWSER LOGIN")
        logger.info("=" * 60)
        logger.info("\n[1/2] SOURCE org (CPQ)")
        input("Press ENTER to open browser for SOURCE org...")
        if run_sf(f"sf org login web --alias {self.SOURCE_ALIAS}") != 0:
            raise RuntimeError("Source org authorization failed")
        logger.info("\n[2/2] TARGET org (RCA)")
        input("Press ENTER to open browser for TARGET org...")
        if run_sf(f"sf org login web --alias {self.TARGET_ALIAS}") != 0:
            raise RuntimeError("Target org authorization failed")
        run_sf("sf org list")

    def connect_source(self) -> OrgConnection:
        return self._conn(self.SOURCE_ALIAS, "SOURCE (CPQ)")

    def connect_target(self) -> OrgConnection:
        return self._conn(self.TARGET_ALIAS, "TARGET (RCA)")

    def verify_connections(self):
        self.authorize_orgs()
        src = self.connect_source()
        tgt = self.connect_target()
        logger.info(f"Source: {src.instance_url}")
        logger.info(f"Target: {tgt.instance_url}")
        return src, tgt

    def _conn(self, alias: str, label: str) -> OrgConnection:
        logger.info(f"Getting token for {label}...")
        try:
            data   = run_sf_json(f"sf org display --target-org {alias} --json")
            result = data.get("result", {})
            token  = result.get("accessToken")
            url    = result.get("instanceUrl")
            if not token or not url:
                raise RuntimeError("Token or URL missing from sf org display output")
            logger.info(f"Connected to {label}: {url}")
            return OrgConnection(
                alias=alias, instance_url=url,
                access_token=token, api_version=self.api_version)
        except Exception as e:
            raise RuntimeError(
                f"Cannot connect to {label}.\n"
                f"Run: sf org login web --alias {alias}\nError: {e}")
