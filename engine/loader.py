"""
RCA Loader  |  v3 — Dependency Graph Edition
=============================================
New in this version:
  - Load order computed by DependencyGraph.topological_order() — no static lists
  - BulkAPIEngine used for all inserts
  - Resume mode: skips objects whose IDs are already in id_mapper
  - Post-load relationship repair via IDResolver.repair_deferred()
  - Pre-validation with REQUIRED_FIELDS check before insert
  - Per-object success/failed files written by BulkAPIEngine
"""
import json, logging, os
from typing import Dict, List, Optional, Set
from engine.connection import OrgConnection
from engine.dependency_graph import DependencyGraph
from engine.bulk_engine import BulkAPIEngine
from engine.id_resolver import IDResolver
from engine.mapping import OBJECT_DEPENDENCIES
from engine.session_logger import MigrationLogger

logger = logging.getLogger(__name__)

MAX_RECORD_BYTES = 30_000

# REQUIRED_FIELDS: only STATIC fields that are always present after transform.
# Do NOT include lookup ID fields (Pricebook2Id, Product2Id, ParentProductId, etc.)
# — those are resolved from the IDMapper at insert time and Salesforce will reject
# the record if they are wrong. Pre-validation only checks non-lookup fields.
REQUIRED_FIELDS: Dict[str, List[str]] = {
    "ProductCatalog":          ["Name"],
    "ProductCategory":         ["Name"],
    "ProductCategoryProduct":  [],             # ProductId+CatalogId are lookups — skip
    "Pricebook2":              ["Name"],
    "Product2":                ["Name"],
    "ProductSellingModel":     ["Name", "SellingModelType", "PricingTermUnit"],
    "PriceAdjustmentSchedule": ["Name", "AdjustmentType"],
    "PriceAdjustmentTier":     ["AdjustmentValue"],    # Schedule ID = lookup
    "CostBook":                ["Name"],
    "CostBookEntry":           [],             # Product2Id = lookup
    "ProductComponentGroup":   ["Name"],       # ParentProductId = lookup — removed
    "ProductRelatedComponent": [],             # both fields are lookups
    "PricebookEntry":          [],   # Pricebook2Id+Product2Id = lookups; UnitPrice has default=0
    "Quote":                   ["Name"],
    "QuoteLineGroup":          ["Name"],       # QuoteId = lookup
    "QuoteLineItem":           ["Quantity", "UnitPrice"],  # QuoteId = lookup
    # AccountId removed from Order/Asset: uses lookup="Account" → None when Account
    # not migrated → omitted from payload. Order/Asset can insert without AccountId.
    "Order":                   ["EffectiveDate", "Status"],
    "OrderItem":               ["Quantity", "UnitPrice"],  # OrderId+PBEId = lookups
    "Asset":                   ["Name", "Status", "Quantity"],
    "ServiceContract":         ["Name"],
    "ContractLineItem":        [],             # ServiceContractId+Product2Id = lookups
}


class RCALoader:

    def __init__(self, target_conn: OrgConnection,
                 id_resolver: IDResolver,
                 migration_logger: MigrationLogger,
                 config: Dict,
                 transformer=None,
                 extracted: Optional[Dict] = None,
                 session_id: str = ""):
        self.conn        = target_conn
        self.r           = id_resolver
        self.m           = id_resolver.m
        self.mlog        = migration_logger
        self.batch_size  = config.get("migration", {}).get("batch_size", 200)
        self.dry_run     = config.get("migration", {}).get("dry_run", False)
        self.resume      = config.get("migration", {}).get("resume", False)
        self.transformer = transformer
        self.extracted   = extracted or {}
        self.session_id  = session_id
        self.bulk        = BulkAPIEngine(target_conn, data_dir="data")

        # Cache which objects exist in target
        self._target_cache: Dict[str, bool] = {}

    # ══════════════════════════════════════════════════════════════════════════
    # PUBLIC ENTRY POINT
    # ══════════════════════════════════════════════════════════════════════════

    def load_all(self, transformed: Dict[str, List]) -> bool:
        logger.info("=" * 65)
        logger.info("PHASE 3: LOADING INTO RCA TARGET ORG")
        if self.dry_run:
            logger.info("  DRY RUN — no records will be inserted")
        logger.info("=" * 65)

        # ── Build dynamic load order from dependency graph ─────────────
        # Use ALL objects declared in OBJECT_DEPENDENCIES as the node set,
        # filtered to only those available in the target org.
        # Do NOT restrict to transformed.keys() — pass-2 objects (PricebookEntry,
        # QuoteLineItem, OrderItem, etc.) are absent from transformed intentionally
        # (they are built in retransform_pass2) but must still appear in the graph
        # so the topological sort produces a complete, correct load order.
        available_rca = {obj for obj in OBJECT_DEPENDENCIES.keys()
                         if self._in_target(obj)}
        graph  = DependencyGraph(OBJECT_DEPENDENCIES, available_rca)
        passes = graph.split_passes()
        logger.info(f"\n{graph.describe()}\n")

        all_ok = True

        # ── PASS 1: Roots and parents ──────────────────────────────────
        logger.info("\n── PASS 1: Inserting parent objects ──")
        for sobject in passes["pass1"]:
            # ProductCategory is special: rebuilt after ProductCatalog IDs registered
            if sobject == "ProductCategory":
                records = self._rebuild_product_categories()
            else:
                records = transformed.get(sobject, [])

            ok = self._load_object(sobject, records)
            all_ok = all_ok and ok

        # ── PASS 2: JIT (just-in-time) transform + load ─────────────────────
        # Each pass-2 object is RE-TRANSFORMED immediately before it is inserted,
        # using whatever parent IDs are registered in the mapper AT THAT MOMENT.
        #
        # Why JIT instead of a single upfront batch?
        # Pass-2 objects have a dependency CHAIN within Pass 2 itself:
        #   Pricebook2 → PricebookEntry ← Product2        (Pass 1 parents)
        #   Quote → QuoteLineItem ← PricebookEntry        (PBE from earlier in Pass 2)
        #   Order → OrderItem    ← PricebookEntry
        #
        # Batch approach fails: when QuoteLineItem transforms, Quote IDs and
        # PricebookEntry IDs are not yet inserted → lookups → None → skipped.
        # JIT approach: PricebookEntry inserts first, its IDs register, THEN
        # QuoteLineItem transforms and all lookups resolve correctly.
        #
        # RCA object → CPQ source object for JIT transform.
        # Objects absent from this map are pass-throughs (already in `transformed`).
        JIT_TRANSFORM_MAP = {
            # Must run BEFORE ProductComponentGroup — links Product2 to PSM.
            # RCA requires ProductSellingModelOption before ProductComponentGroup.
            "ProductSellingModelOption": "_ProductSellingModelOption",
            # PricebookEntry is handled specially below:
            #   Step 1: auto-insert standard PBEs (required by Salesforce before custom)
            #   Step 2: insert the 159 custom PBEs from CPQ source
            "PricebookEntry":            "PricebookEntry",
            "ProductComponentGroup":     "SBQQ__ProductFeature__c",
            "PriceAdjustmentTier":       "SBQQ__DiscountTier__c",
            "CostBookEntry":             "SBQQ__Cost__c",
            "ProductRelatedComponent":   "SBQQ__ProductOption__c",
            "QuoteLineGroup":            "SBQQ__QuoteLineGroup__c",
            "QuoteLineItem":             "SBQQ__QuoteLine__c",
            "OrderItem":                 "OrderItem",
            "ProductCategoryProduct":    "_ProductCategoryProduct",
            "ContractLineItem":          "_ContractLineItem",
        }

        # RCA object → list of parent RCA objects that MUST have IDs in the mapper.
        # If any parent has zero mapped IDs, skip this child with a clear warning
        # instead of sending null-ID records to Salesforce (→ REQUIRED_FIELD_MISSING).
        PARENT_GUARDS: Dict[str, List[str]] = {
            "ProductSellingModelOption": ["Product2"],
            "PricebookEntry":            ["Pricebook2", "Product2"],
            # ProductComponentGroup requires PSMO so Product2 has a selling model assigned
            "ProductComponentGroup":     ["Product2", "ProductSellingModelOption"],
            "ProductRelatedComponent":   ["Product2", "ProductComponentGroup"],
            "QuoteLineItem":             ["Quote", "PricebookEntry"],
            "OrderItem":                 ["Order", "PricebookEntry"],
            "ContractLineItem":          ["ServiceContract", "Product2"],
            "ProductCategoryProduct":    ["ProductCategory", "Product2"],
            "ProductCategory":           ["ProductCatalog"],
            "QuoteLineGroup":            ["Quote"],
        }

        logger.info("\n── PASS 2: JIT transform + load (per-object, dependency order) ──")

        for sobject in passes["pass2"]:
            # ── Parent guard: skip if required parents have no IDs ────────────
            required_parents = PARENT_GUARDS.get(sobject, [])
            missing_parents = [
                p for p in required_parents
                if not self.r.m.summary().get(p, 0)  # 0 IDs registered for this parent
            ]
            if missing_parents:
                logger.warning(
                    f"  [guard] Skipping {sobject} — parent(s) have no mapped IDs "
                    f"(likely failed to insert): {', '.join(missing_parents)}")
                continue
            # ProductCategory: built by loader special method
            if sobject == "ProductCategory":
                records = self._rebuild_product_categories()
                ok = self._load_object(sobject, records)
                all_ok = all_ok and ok
                continue

            # PricebookEntry: two-step JIT — standard PBEs first, then custom PBEs.
            # Salesforce rule: a custom PricebookEntry CANNOT be created until a
            # Standard PricebookEntry exists for that Product2 in the standard pricebook.
            # Error if skipped: STANDARD_PRICE_NOT_DEFINED.
            if sobject == "PricebookEntry" and self.transformer and self.extracted:
                # Step 1: auto-generate and insert standard PricebookEntries
                logger.info("  [jit] Generating standard PricebookEntries (required before custom)...")
                std_recs = self.transformer.retransform_object(
                    "_StandardPricebookEntry", self.extracted)
                if std_recs:
                    logger.info(f"  [jit] ✓ StandardPricebookEntry: {len(std_recs)} records")
                    ok = self._load_object("PricebookEntry", std_recs)   # inserts into PricebookEntry object
                    all_ok = all_ok and ok
                else:
                    logger.info("  [jit] ○ StandardPricebookEntry: 0 records (already exist or no products)")

                # Step 2: JIT transform and insert custom PricebookEntries
                logger.info("  [jit] PricebookEntry → PricebookEntry (custom)...")
                records = self.transformer.retransform_object("PricebookEntry", self.extracted)
                count = len(records)
                if count:
                    logger.info(f"  [jit] ✓ PricebookEntry: {count} records")
                else:
                    logger.info("  [jit] ○ PricebookEntry: 0 records")
                ok = self._load_object(sobject, records)
                all_ok = all_ok and ok
                continue

            # JIT: re-transform this object NOW with current IDMapper state
            if self.transformer and self.extracted and sobject in JIT_TRANSFORM_MAP:
                cpq_obj = JIT_TRANSFORM_MAP[sobject]
                logger.info(f"  [jit] {cpq_obj} → {sobject}...")
                records = self.transformer.retransform_object(cpq_obj, self.extracted)
                count = len(records)
                if count:
                    logger.info(f"  [jit] ✓ {sobject}: {count} records")
                else:
                    logger.info(f"  [jit] ○ {sobject}: 0 records")
            else:
                # Pass-through: use already-transformed records
                records = transformed.get(sobject, [])

            ok = self._load_object(sobject, records)
            all_ok = all_ok and ok

        # ── POST-LOAD: deferred relationship repair ────────────────────
        if not self.dry_run and self.r.pending_patches() > 0:
            logger.info(f"\n── POST-LOAD: Repairing {self.r.pending_patches()} deferred patches ──")
            repair_result = self.r.repair_deferred(self.conn)
            logger.info(f"  Repair: {repair_result}")

        logger.info("\n" + "=" * 65)
        logger.info("LOAD COMPLETE")
        logger.info("=" * 65)
        return all_ok

    # ══════════════════════════════════════════════════════════════════════════
    # OBJECT LOAD
    # ══════════════════════════════════════════════════════════════════════════

    def _load_object(self, sobject: str, records: List[Dict]) -> bool:
        if not records:
            logger.info(f"  ○ {sobject}: no records — skipping")
            return True

        if not self._in_target(sobject):
            logger.info(f"  ✗ {sobject}: not in target org — skipping")
            return True

        logger.info(f"\n  ── {sobject} ({len(records)} records) ──")

        # Resume mode: skip records whose source IDs are already mapped
        if self.resume:
            before = len(records)
            records = [r for r in records
                       if not self.r.resolve(sobject, r.get("_source_id"))]
            skipped = before - len(records)
            if skipped:
                logger.info(f"  [resume] {sobject}: skipped {skipped} already-migrated records")
            if not records:
                logger.info(f"  [resume] {sobject}: all records already migrated — skipping")
                return True

        # Pre-validate
        records = self._validate(sobject, records)
        if not records:
            logger.warning(f"  No valid records for {sobject} after validation")
            return True

        if self.dry_run:
            for i, r in enumerate(records):
                src = r.get("_source_id")
                if src:
                    self.r.register(sobject, src, f"DRYRUN_{sobject}_{i:08d}")
            self.mlog.record(sobject, len(records), len(records), 0)
            logger.info(f"  [DRY RUN] Would insert {len(records)} {sobject}")
            return True

        # Separate source IDs from payload
        source_ids = [r.get("_source_id") for r in records]
        clean_recs = [
            {k: v for k, v in r.items() if not k.startswith("_") and v is not None}
            for r in records
        ]

        # Apply target field filter
        clean_recs = self.conn.filter_for_insert(sobject, clean_recs)

        try:
            result = self.bulk.insert(sobject, clean_recs, session_id=self.session_id)

            # Register IDs immediately.
            # Use "record_index" from the REST engine to align source_ids[i]
            # with each sf__Id correctly even when some records failed
            # (allOrNone=False → success list is a subset, not index-aligned).
            # Fallback: sequential index — safe when 0 failures in the batch.
            success_list = result.get("success", [])
            pairs = []
            for seq_i, res in enumerate(success_list):
                tgt_id = res.get("sf__Id") or res.get("id")
                rec_idx = res.get("record_index")   # embedded by REST engine
                if rec_idx is not None and rec_idx < len(source_ids):
                    src_id = source_ids[rec_idx]    # precise index alignment
                elif seq_i < len(source_ids):
                    src_id = source_ids[seq_i]      # sequential fallback
                else:
                    src_id = None
                if src_id and tgt_id:
                    pairs.append((src_id, tgt_id))

            if pairs:
                self.r.register_batch(sobject, pairs)

            # Post-insert PATCH for deferred fields (e.g. PCG.ParentProductId).
            # Some RCA fields cannot be set at INSERT time but accept PATCH.
            # _apply_map stores them as "_patch_{field}" in the record.
            # We PATCH each successfully-inserted record with those fields now.
            patch_fields_by_src: Dict[str, Dict] = {}
            for r in records:
                src = r.get("_source_id")
                patches = {k[7:]: v for k, v in r.items()
                           if k.startswith("_patch_") and v is not None}
                if src and patches:
                    patch_fields_by_src[src] = patches

            if patch_fields_by_src:
                patched_ok, patched_fail = 0, 0
                for seq_i, res in enumerate(success_list):
                    rec_idx = res.get("record_index")
                    src_idx = rec_idx if rec_idx is not None else seq_i
                    if src_idx >= len(source_ids):
                        continue
                    src_id = source_ids[src_idx]
                    tgt_id = res.get("sf__Id") or res.get("id")
                    if not src_id or not tgt_id:
                        continue
                    patches = patch_fields_by_src.get(src_id, {})
                    if not patches:
                        continue
                    ok = self.conn.patch_record(sobject, tgt_id, patches)
                    if ok:
                        patched_ok += 1
                        logger.debug(
                            f"  [patch] {sobject} {tgt_id[:12]}: "
                            f"patched {list(patches.keys())}")
                    else:
                        patched_fail += 1
                        logger.warning(
                            f"  [patch] FAILED patching {sobject} {tgt_id[:12]}: "
                            f"{list(patches.keys())}")
                if patched_ok or patched_fail:
                    logger.info(
                        f"  [patch] {sobject}: {patched_ok} records patched"
                        f"{f', {patched_fail} failed' if patched_fail else ''}")
            elif success_list:
                logger.warning(
                    f"  [loader] {sobject}: {len(success_list)} records "
                    f"inserted but 0 ID pairs registered — "
                    f"child objects that depend on this may be skipped")

            # Log to session
            failed_list = result.get("failed", [])
            self.mlog.record(
                sobject, len(records),
                result["success_count"], result["failed_count"],
                errors=[str(f.get("sf__Error", f))[:200] for f in failed_list[:5]],
                error_breakdown=result.get("error_breakdown"))

            pct = result["success_count"] / len(records) * 100 if records else 0
            logger.info(
                f"  Result: {result['success_count']}/{len(records)} "
                f"({pct:.0f}%) | {result['failed_count']} failed")

            return result["failed_count"] == 0

        except Exception as e:
            logger.error(f"  Critical error loading {sobject}: {e}", exc_info=True)
            self.mlog.record(sobject, len(records), 0, len(records), [str(e)[:200]])
            return False

    # ══════════════════════════════════════════════════════════════════════════
    # HELPERS
    # ══════════════════════════════════════════════════════════════════════════

    def _in_target(self, sobject: str) -> bool:
        if sobject not in self._target_cache:
            exists = self.conn.object_exists(sobject)
            self._target_cache[sobject] = exists
            if not exists:
                logger.warning(f"  [guard] {sobject} not in target org")
        return self._target_cache[sobject]

    def _validate(self, sobject: str, records: List[Dict]) -> List[Dict]:
        required = REQUIRED_FIELDS.get(sobject, [])
        valid, invalid = [], 0

        for rec in records:
            errors = []
            for f in required:
                # Use explicit None/empty check — not `not val` — so that
                # numeric 0, 0.0, and False are valid (e.g. UnitPrice=0 on
                # standard-price PricebookEntries must not be blocked).
                val = rec.get(f)
                if val is None or val == "":
                    errors.append(f"missing '{f}'")
            try:
                size = len(json.dumps(rec, default=str).encode())
                if size > MAX_RECORD_BYTES:
                    errors.append(f"too large ({size}b)")
            except Exception:
                pass

            if errors:
                invalid += 1
                logger.debug(f"  [validate] {sobject}: {'; '.join(errors)}")
            else:
                valid.append(rec)

        if invalid:
            logger.warning(
                f"  [validate] {sobject}: {invalid}/{len(records)} "
                f"records failed pre-validation")
        return valid

    def _rebuild_product_categories(self) -> List[Dict]:
        """Rebuild ProductCategory after ProductCatalog IDs are registered."""
        if not self.transformer:
            return []
        products = self.extracted.get("Product2", [])
        logger.info(
            f"  Re-building ProductCategory with real CatalogIds "
            f"(from {len(products)} products)...")
        return self.transformer._build_product_categories_from_products(products)

    def retry_failures(self, sobject: str) -> bool:
        """Retry from saved failure file."""
        fail_dir = "data/failed"
        # Find most recent failure file for this object
        candidates = [
            f for f in os.listdir(fail_dir)
            if f.startswith(f"{sobject}_") and f.endswith("_failed.json")
        ] if os.path.isdir(fail_dir) else []

        if not candidates:
            logger.info(f"  No failure file for {sobject}")
            return True

        path = os.path.join(fail_dir, sorted(candidates)[-1])
        with open(path) as f:
            data = json.load(f)

        records = data.get("records", data) if isinstance(data, dict) else data
        if not isinstance(records, list):
            logger.warning(f"  Unexpected failure file format: {path}")
            return False

        logger.info(f"  Retrying {len(records)} {sobject} records from {path}")
        return self._load_object(sobject, records)
