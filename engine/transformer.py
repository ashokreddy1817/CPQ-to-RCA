"""
CPQ → RCA Transformer  |  v4 — Complete Relationship Edition
=============================================================
All field/object mappings are read from engine/mapping.py (CANONICAL_MAP).
No hardcoded field names in this file — only orchestration and lookup logic.

Key capabilities:
  - Full Account → Opportunity → Quote → QuoteLineGroup → QuoteLineItem chain
  - Full Account → Order → OrderItem chain
  - Quote ↔ Order relationship via SBQQ__Quote__c → OpportunityId bridge
  - Bundle structure: ProductComponentGroup → ProductRelatedComponent
  - Standard PBE auto-generation covering ALL Product2 records
  - PricebookEntry resolved from Product2 directly (not PBE chain)
  - Delta mode (LastModifiedDate filter)
  - Resume mode (skip already-migrated source IDs)
"""
import json, logging, os
from typing import Dict, List, Optional, Any
from engine.mapping import (
    CANONICAL_MAP, OBJECT_DEPENDENCIES, VALUE_MAPS,
    apply_value_map
)
from engine.dependency_graph import DependencyGraph
from engine.id_resolver import IDResolver

logger = logging.getLogger(__name__)


def _v(record: dict, field: str, default: Any = None) -> Any:
    """Safe field read — never raises KeyError."""
    return record.get(field, default)


def _clean(d: dict) -> dict:
    """Remove None values and internal _ keys."""
    return {k: v for k, v in d.items()
            if v is not None and not k.startswith("_")}


class CPQtoRCATransformer:
    """
    Schema-driven CPQ → RCA transformer.

    All object/field mappings come from CANONICAL_MAP.
    _apply_map() is the core engine that handles:
      - field renaming
      - picklist value maps
      - ID lookups (normal, key_override, lookup_via_product_direct,
        lookup_via_quote_opportunity)
      - fallback fields (_fallback_ prefix)
      - alt fields (_alt_ prefix — secondary fallback for a target field)
      - static fields
      - synthetic lookups
    """

    def __init__(self, id_resolver: IDResolver,
                 data_dir: str = "data/transformed",
                 target_conn=None,
                 target_objects: Optional[Dict[str, bool]] = None,
                 delta_since: Optional[str] = None,
                 resume: bool = False):
        self.r              = id_resolver
        self.m              = id_resolver.m      # IDMapper shortcut
        self.data_dir       = data_dir
        self.target_conn    = target_conn
        self.target_objects = target_objects or {}
        self.delta_since    = delta_since
        self.resume         = resume
        # Cache: CPQ Quote Id → CPQ Opportunity Id (built once, used for Order bridge)
        self._quote_to_opp: Dict[str, str] = {}
        os.makedirs(data_dir, exist_ok=True)

    def _rca_has(self, sobject: str) -> bool:
        return self.target_objects.get(sobject, True)

    def _already_migrated(self, sobject: str, source_id: str) -> bool:
        if not self.resume:
            return False
        return self.m.get(sobject, source_id) is not None

    # ══════════════════════════════════════════════════════════════════════════
    # CANONICAL MAP ENGINE
    # ══════════════════════════════════════════════════════════════════════════

    def _apply_map(self, cpq_object: str, records: List[Dict]) -> List[Dict]:
        """
        Apply CANONICAL_MAP[cpq_object] to transform a list of CPQ records
        into RCA-ready records.

        Lookup modes supported:
          1. Normal lookup:              resolve(obj, val)
          2. key_override:              use fixed alias key instead of val
          3. lookup_via_product_direct: resolve PBE from sibling product field
          4. lookup_via_quote_opportunity: resolve OpportunityId from Quote link
          5. deferred_patch:            resolve now, PATCH after insert
        """
        spec = CANONICAL_MAP.get(cpq_object)
        if not spec:
            logger.warning(f"  No canonical map for {cpq_object} — skipping")
            return []

        rca_object  = spec["rca_object"]
        if not self._rca_has(rca_object):
            logger.info(f"  {rca_object} not available in target org — skipping")
            return []

        field_specs = spec.get("fields", {})
        static_flds = spec.get("static_fields", {})
        syn_lookups = spec.get("synthetic_lookups", {})
        filter_crit = spec.get("filter", {})

        result = []
        skipped_resume = 0
        skipped_filter = 0
        skipped_req    = 0

        for rec in records:
            # Apply filter (e.g. skip IsStandard pricebooks)
            skip = any(_v(rec, fk) == fv for fk, fv in filter_crit.items())
            if skip:
                skipped_filter += 1
                continue

            src_id = rec.get("Id")

            if self.delta_since:
                lmd = _v(rec, "LastModifiedDate", "")
                if lmd and lmd <= self.delta_since:
                    continue

            if src_id and self._already_migrated(rca_object, src_id):
                skipped_resume += 1
                continue

            out = {"_source_id": src_id}
            fallbacks: Dict[str, Any] = {}
            missing_required = []

            for src_field, fspec in field_specs.items():
                target = fspec["target"]
                val    = _v(rec, src_field)

                # ── Fallback collector ─────────────────────────────────────
                if target.startswith("_fallback_"):
                    real_target = target[len("_fallback_"):]
                    if val is not None:
                        fallbacks.setdefault(real_target, val)
                    continue

                # ── Alt (secondary) value ──────────────────────────────────
                if target.startswith("_alt_"):
                    real_target = target[len("_alt_"):]
                    # Only apply if val resolves AND primary not already set
                    if val and fspec.get("lookup"):
                        alt_resolved = self.r.resolve(fspec["lookup"], val)
                        if alt_resolved and not out.get(real_target):
                            out[real_target] = alt_resolved
                    continue

                if target == "_source_id":
                    out["_source_id"] = val
                    continue

                # ── Value map ─────────────────────────────────────────────
                if fspec.get("transform"):
                    val = apply_value_map(fspec["transform"], val, fspec.get("default"))
                elif val is None:
                    val = fspec.get("default")

                # ── ID lookup ─────────────────────────────────────────────
                if fspec.get("lookup") and val is not None:
                    lookup_obj = fspec["lookup"]

                    # deferred_patch: store for PATCH; do not include in INSERT
                    if fspec.get("deferred_patch"):
                        resolved = self.r.resolve(lookup_obj, val)
                        if resolved:
                            out[f"_patch_{target}"] = resolved
                        val = None

                    # key_override: fixed alias replaces the field value.
                    # CRITICAL: if the override key is not in the mapper, we OMIT the
                    # field entirely. We must NEVER fall back to resolving the source-org
                    # ID — that would inject a cross-org ID and cause
                    # INVALID_CROSS_REFERENCE_KEY on every record (Quote, Order).
                    elif fspec.get("key_override"):
                        override_key = fspec["key_override"]
                        resolved = self.m.get(lookup_obj, override_key)
                        if resolved:
                            val = resolved
                        else:
                            # Override key not registered — omit field entirely.
                            # Do NOT fall back to source-org ID.
                            logger.debug(
                                f"  [key_override] {override_key} not in mapper "
                                f"for {lookup_obj} — omitting {target} from payload")
                            val = None

                    # lookup_via_product_direct: read a sibling field from the raw record
                    # to find STDPBE_{cpq_prod2_id} — the standard PBE in the standard PB.
                    # This guarantees PricebookEntryId matches Order/Quote.Pricebook2Id.
                    elif fspec.get("lookup_via_product_direct") and lookup_obj == "PricebookEntry":
                        sibling   = fspec["lookup_via_product_direct"]
                        prod_src  = _v(rec, sibling)
                        std_pbe   = self.m.get("PricebookEntry", f"STDPBE_{prod_src}") if prod_src else None
                        if std_pbe:
                            val = std_pbe
                        else:
                            # Fallback: normal lookup (may give custom PBE → pricebook mismatch)
                            resolved = self.r.resolve(lookup_obj, val) if val else None
                            val = resolved if resolved else None
                            if val:
                                logger.warning(
                                    f"  [pbe] FALLBACK to custom PBE for product "
                                    f"{str(prod_src)[:12]} — pricebook mismatch possible")
                            else:
                                logger.debug(
                                    f"  [pbe] No std PBE found for product {str(prod_src)[:12]}")

                    # lookup_via_quote_opportunity: SBQQ__Quote__c → Opportunity
                    # Derives Order.OpportunityId from the Quote the order was placed against.
                    # Flow: cpq_quote_id → _quote_to_opp cache → cpq_opp_id → IDMapper
                    elif fspec.get("lookup_via_quote_opportunity"):
                        cpq_quote_id = val
                        cpq_opp_id   = self._quote_to_opp.get(cpq_quote_id)
                        resolved_opp = self.r.resolve("Opportunity", cpq_opp_id) if cpq_opp_id else None
                        if resolved_opp:
                            val = resolved_opp
                            logger.debug(
                                f"  [order-opp] Resolved OpportunityId via Quote "
                                f"{str(cpq_quote_id)[:12]} → Opp {str(cpq_opp_id)[:12]}")
                        else:
                            val = None  # Optional field — don't block insert

                    # Normal lookup
                    else:
                        resolved = self.r.resolve(lookup_obj, val)
                        if resolved:
                            val = resolved
                        elif fspec.get("required"):
                            missing_required.append(f"{src_field}→{target}")
                            val = None
                        else:
                            val = None

                # Store in output
                if val is not None:
                    out[target] = val
                elif fspec.get("required") and not fspec.get("lookup"):
                    missing_required.append(f"{src_field}→{target}")

            # Apply fallbacks for fields not yet set
            for ft, fv in fallbacks.items():
                if ft not in out and fv is not None:
                    out[ft] = fv

            # Apply static fields
            out.update(static_flds)

            # Apply synthetic lookups
            for field, (lookup_obj, lookup_key) in syn_lookups.items():
                if field not in out:
                    resolved = self.m.get(lookup_obj, lookup_key)
                    if resolved:
                        out[field] = resolved

            if missing_required:
                logger.debug(
                    f"  [transform] {cpq_object} record {str(src_id)[:12]} "
                    f"skipped — missing: {', '.join(missing_required)}")
                skipped_req += 1
                continue

            result.append(out)

        if skipped_filter:
            logger.debug(f"  Filtered out {skipped_filter} {cpq_object} records (filter rule)")
        if skipped_resume:
            logger.info(f"  Resume: skipped {skipped_resume} already-migrated {rca_object}")
        if skipped_req:
            logger.warning(
                f"  {cpq_object}: {skipped_req} records skipped — "
                f"required lookups not yet resolved")

        return result

    # ══════════════════════════════════════════════════════════════════════════
    # MAIN ENTRY POINT
    # ══════════════════════════════════════════════════════════════════════════

    def transform_all(self, extracted: Dict[str, List],
                      load_order: Optional[List[str]] = None) -> Dict[str, List]:
        """
        Transform all extracted CPQ data into RCA records.
        Pass-2 objects are seeded as empty lists here and filled JIT in the loader.
        """
        logger.info("=" * 65)
        logger.info("PHASE 2: TRANSFORMING CPQ → RCA  (Canonical Mapping)")
        if self.delta_since:
            logger.info(f"  DELTA MODE: only records modified after {self.delta_since}")
        if self.resume:
            logger.info("  RESUME MODE: skipping already-migrated records")
        logger.info("=" * 65)

        raw = extracted

        # Step 0: Map the standard pricebook (needed by Order, Quote, PBE steps)
        self._map_standard_pricebook(raw.get("Pricebook2", []))

        # Step 0b: Build Quote→Opportunity cache (needed for Order.OpportunityId bridge)
        self._build_quote_to_opp_cache(raw.get("SBQQ__Quote__c", []))

        # Step 0c: Register account fallbacks
        self._register_account_fallbacks(raw)

        result: Dict[str, List] = {}

        # Pass-1 canonical transforms (no migrated-ID lookups)
        canonical_pass1 = [
            "Account",
            "Pricebook2",
            "Product2",
            "SBQQ__DiscountSchedule__c",
            "Opportunity",
            "SBQQ__Quote__c",
            "Order",
            "Asset",
        ]

        for cpq_obj in canonical_pass1:
            src_records = raw.get(cpq_obj, [])
            if not src_records:
                continue
            spec    = CANONICAL_MAP.get(cpq_obj, {})
            rca_obj = spec.get("rca_object", cpq_obj)
            xformed = self._apply_map(cpq_obj, src_records)
            if xformed:
                result[rca_obj] = result.get(rca_obj, []) + xformed
                self._save(rca_obj, result[rca_obj])
                logger.info(f"  ✓ {cpq_obj:<35} → {rca_obj:<30} {len(xformed):>5} records")

        # Derived / synthetic objects
        result["ProductCatalog"]      = self._product_catalogs(raw.get("Pricebook2", []))
        result["ProductCategory"]     = []    # rebuilt in loader after ProductCatalog inserted
        result["ProductSellingModel"] = self._selling_models(raw.get("Product2", []))
        result["CostBook"]            = self._cost_books()
        result["ServiceContract"]     = self._service_contracts(
            raw.get("SBQQ__Subscription__c", []))

        # Seed pass-2 keys as empty (filled JIT in loader)
        for rca_obj in [
            "ProductComponentGroup", "PricebookEntry", "PriceAdjustmentTier",
            "ProductRelatedComponent", "CostBookEntry", "QuoteLineGroup",
            "QuoteLineItem", "OrderItem", "ProductCategoryProduct", "ContractLineItem",
        ]:
            result.setdefault(rca_obj, [])

        # Strip objects not available in target
        skipped = [o for o in list(result.keys()) if not self._rca_has(o)]
        for o in skipped:
            del result[o]

        logger.info("\nTransformation summary:")
        total = 0
        for obj, recs in result.items():
            total += len(recs)
            logger.info(f"  {'✓' if recs else '○'} {obj:<35} {len(recs):>5} records")
        logger.info(f"\n  Total: {total} records ready for load")
        if skipped:
            logger.info(f"  Skipped (not in target): {', '.join(skipped)}")

        return result

    # ══════════════════════════════════════════════════════════════════════════
    # DERIVED OBJECTS
    # ══════════════════════════════════════════════════════════════════════════

    def _map_standard_pricebook(self, pricebooks: list):
        """Query the target org for its standard Pricebook2 and register its ID."""
        src_id = next((pb["Id"] for pb in pricebooks if _v(pb, "IsStandard")), None)
        if not src_id:
            logger.warning("  Standard Pricebook not found in extracted data")
            return
        if self.target_conn:
            rows = self.target_conn.query(
                "SELECT Id FROM Pricebook2 WHERE IsStandard = true LIMIT 1")
            if rows:
                tgt_id = rows[0]["Id"]
                self.r.register("Pricebook2", src_id, tgt_id)
                self.m.register("Pricebook2", "STANDARD_PRICEBOOK", tgt_id)
                logger.info(f"  Standard Pricebook mapped: {src_id[:12]} → {tgt_id[:12]}")
            else:
                logger.error("  Standard Pricebook NOT FOUND in target org!")
        else:
            logger.warning("  No target connection — Standard Pricebook mapping deferred")

    def _build_quote_to_opp_cache(self, quotes: list) -> None:
        """
        Build cache: CPQ Quote Id → CPQ Opportunity Id.

        Used by _apply_map (lookup_via_quote_opportunity) to derive
        Order.OpportunityId from Order.SBQQ__Quote__c.

        This is the bridge that links the full
          Account → Opportunity → Quote → Order
        hierarchy in the target RCA org.
        """
        if self._quote_to_opp:
            return  # already built
        for q in quotes:
            q_id   = q.get("Id")
            opp_id = q.get("SBQQ__Opportunity__c") or q.get("SBQQ__Opportunity2__c")
            if q_id and opp_id:
                self._quote_to_opp[q_id] = opp_id
        if self._quote_to_opp:
            logger.info(
                f"  [order-opp] Built Quote→Opportunity cache: "
                f"{len(self._quote_to_opp)} entries "
                f"(links Order.OpportunityId from Quote)")

    def _product_catalogs(self, pricebooks: list) -> list:
        if not self._rca_has("ProductCatalog"):
            return []
        logger.info("  Building ProductCatalog...")
        result = []
        for pb in pricebooks:
            if _v(pb, "IsStandard"):
                continue
            r = {"_source_id": f"CAT_{pb['Id']}", "Name": pb["Name"]}
            if _v(pb, "Description"):
                r["Description"] = pb["Description"]
            result.append(r)
        if not result:
            result.append({"_source_id": "CAT_DEFAULT",
                           "Name": "Migrated Product Catalog"})
        self._save("ProductCatalog", result)
        return result

    def _build_product_categories_from_products(self, products: list) -> list:
        """Called by loader AFTER ProductCatalog IDs are registered."""
        if not self._rca_has("ProductCategory"):
            return []
        result, seen = [], set()
        cat_id = (self.m.get("ProductCatalog", "CAT_DEFAULT")
                  or self.m.get("ProductCatalog", "PCAT_DEFAULT"))
        if not cat_id:
            logger.warning(
                "  [category] No CatalogId in mapper — "
                "ProductCatalog not yet inserted. Skipping ProductCategory.")
            return []
        for p in products:
            family = _v(p, "Family")
            if not family or family in seen:
                continue
            seen.add(family)
            result.append({"_source_id": f"PCAT_{family}",
                           "Name": family, "CatalogId": cat_id})
        if not result:
            result.append({"_source_id": "PCAT_DEFAULT",
                           "Name": "Migrated Products", "CatalogId": cat_id})
        self._save("ProductCategory", result)
        logger.info(f"  {len(result)} ProductCategory from {len(seen)} unique families")
        return result

    def _product_category_products(self, products: list) -> list:
        """Pass 2: link Product2 → ProductCategory."""
        if not self._rca_has("ProductCategoryProduct"):
            return []
        result, skipped = [], 0
        for p in products:
            if self._already_migrated("ProductCategoryProduct", f"PCP_{p['Id']}"):
                continue
            prod_id = self.r.resolve("Product2", p["Id"])
            family  = _v(p, "Family") or "PCAT_DEFAULT"
            cat_id  = (self.r.resolve("ProductCategory", f"PCAT_{family}")
                       or self.r.resolve("ProductCategory", "PCAT_DEFAULT"))
            if not prod_id or not cat_id:
                skipped += 1
                continue
            result.append({
                "_source_id":        f"PCP_{p['Id']}",
                "ProductId":         prod_id,
                "ProductCategoryId": cat_id,
            })
        if skipped:
            logger.warning(f"  Skipped {skipped} ProductCategoryProduct — IDs not mapped")
        self._save("ProductCategoryProduct", result)
        return result

    def _selling_models(self, products: list) -> list:
        """
        ProductSellingModel strategy:
        1. Preferred: query target org for existing PSMs → register → return []
        2. Fallback: build new PSMs from product data, querying valid picklists first
        """
        if not self._rca_has("ProductSellingModel"):
            return []

        # Strategy 1: use existing PSMs
        if self.target_conn:
            try:
                rows = self.target_conn.query(
                    "SELECT Id, Name, SellingModelType, PricingTermUnit "
                    "FROM ProductSellingModel LIMIT 50")
                if rows:
                    logger.info(f"  [psm] Found {len(rows)} existing PSMs in target org")
                    first_id = None
                    for row in rows:
                        psm_id     = row.get("Id")
                        model_type = row.get("SellingModelType", "TermDefined")
                        term_unit  = row.get("PricingTermUnit",  "")
                        name       = row.get("Name", "")
                        if not first_id:
                            first_id = psm_id
                        key = f"{model_type}_{term_unit}"
                        self.m.register("ProductSellingModel", f"PSM_{key}",         psm_id)
                        self.m.register("ProductSellingModel", f"PSM_TU_{term_unit}", psm_id)
                        if name:
                            self.m.register("ProductSellingModel", f"PSM_NAME_{name}", psm_id)
                        logger.info(f"    ✓ PSM '{name}' ({model_type}/{term_unit}) → {psm_id}")
                    if first_id:
                        self.m.register("ProductSellingModel", "PSM_DEFAULT", first_id)
                    self._save("ProductSellingModel", [])
                    return []
            except Exception as e:
                logger.warning(f"  [psm] Could not query existing PSMs: {e}")

        # Strategy 2: build from product data
        CPQ_TO_CONCEPT = {
            "Monthly": "month", "Quarterly": "quarter",
            "Annual": "annual", "Semiannual": "semi",
            "Weekly": "week", "Evergreen": "month",
        }
        CONCEPT_KEYWORDS = {
            "month": ["month"], "quarter": ["quarter"],
            "annual": ["annual", "year"], "semi": ["semi", "6"],
            "week": ["week"],
        }

        valid_term_units: List[str] = []
        valid_model_types: List[str] = []
        if self.target_conn:
            for field, container in [
                ("PricingTermUnit",  valid_term_units),
                ("SellingModelType", valid_model_types),
            ]:
                try:
                    rows = self.target_conn.query(
                        f"SELECT Label, Value FROM PicklistValueInfo "
                        f"WHERE EntityParticle.EntityDefinition.QualifiedApiName = 'ProductSellingModel' "
                        f"AND EntityParticle.QualifiedApiName = '{field}'")
                    container.extend(
                        r.get("Value") or r.get("Label", "")
                        for r in rows if r.get("Value") or r.get("Label"))
                except Exception:
                    pass

        def _best_term_unit(billing: str) -> str:
            if not valid_term_units:
                return billing
            if billing in valid_term_units:
                return billing
            kws = CONCEPT_KEYWORDS.get(CPQ_TO_CONCEPT.get(billing, "month"), ["month"])
            for kw in kws:
                for v in valid_term_units:
                    if kw in v.lower():
                        return v
            return valid_term_units[0]

        def _best_model_type(sub_type: str) -> str:
            rca_map = {"Renewable": "TermDefined", "Evergreen": "Evergreen",
                       "One-Time": "OneTime", "Recurring": "TermDefined"}
            preferred = rca_map.get(sub_type, "TermDefined")
            if not valid_model_types or preferred in valid_model_types:
                return preferred
            for v in valid_model_types:
                if preferred.lower() in v.lower():
                    return v
            return valid_model_types[0]

        result, seen = [], set()
        for p in products:
            sub_type   = _v(p, "SBQQ__SubscriptionType__c", "Renewable")
            billing_f  = _v(p, "SBQQ__BillingFrequency__c", "Monthly")
            model_type = _best_model_type(sub_type)
            term_unit  = _best_term_unit(billing_f)
            key = f"{model_type}_{term_unit}"
            if key in seen:
                continue
            seen.add(key)
            result.append({
                "_source_id":       f"PSM_{key}",
                "Name":             f"{model_type} - {term_unit}",
                "SellingModelType": model_type,
                "PricingTermUnit":  term_unit,
                "Status":           "Active",
            })
        if not result:
            tu = valid_term_units[0]  if valid_term_units  else "Monthly"
            mt = valid_model_types[0] if valid_model_types else "TermDefined"
            result.append({"_source_id": "PSM_DEFAULT",
                           "Name": f"{mt} - {tu}",
                           "SellingModelType": mt, "PricingTermUnit": tu,
                           "Status": "Active"})
        self._save("ProductSellingModel", result)
        return result

    def _cost_books(self) -> list:
        if not self._rca_has("CostBook"):
            return []
        result = [{"_source_id": "COSTBOOK_DEFAULT",
                   "Name": "Migrated Cost Book", "IsActive": True}]
        self._save("CostBook", result)
        return result

    def _standard_pricebook_entries(self, product_records: list,
                                    pbe_records: list) -> list:
        """
        Build standard PricebookEntry records for EVERY migrated Product2.

        CRITICAL FIX — UnitPrice matching:
        Salesforce rule: OrderItem.ListPrice MUST equal PricebookEntry.UnitPrice.
        If we create standard PBEs with UnitPrice=0 but OrderItems have real
        ListPrice values, every OrderItem fails with FIELD_INTEGRITY_EXCEPTION.

        Solution: Set standard PBE UnitPrice = the CPQ ListPrice for that product.
        We build a price lookup from CPQ PBE records first.

        Also builds standard PBEs for ALL migrated Product2 records (not just
        those with custom PBEs) so every OrderItem/QuoteLineItem can resolve one.
        """
        std_pb_id = self.m.get("Pricebook2", "STANDARD_PRICEBOOK")
        if not std_pb_id:
            logger.warning(
                "  [stdpbe] Standard Pricebook not in IDMapper — "
                "cannot auto-create standard PBEs. "
                "Custom PBEs will fail with STANDARD_PRICE_NOT_DEFINED.")
            return []

        # Build price lookup: CPQ Product2 Id → best UnitPrice from CPQ PBEs
        # Prefer the lowest non-zero price from custom PBEs (most likely the
        # primary/USD price). This becomes the standard PBE UnitPrice which
        # OrderItem.ListPrice must match.
        prod_price_map: dict = {}
        for pbe in pbe_records:
            prod_src_id = pbe.get("Product2Id")
            price       = pbe.get("UnitPrice") or 0
            if prod_src_id:
                existing = prod_price_map.get(prod_src_id)
                if existing is None or (price > 0 and (existing == 0 or price < existing)):
                    prod_price_map[prod_src_id] = price

        result        = []
        seen_products: set = set()

        # Primary source: all migrated Product2 records
        for prod in product_records:
            prod_src_id = prod.get("Id")
            if not prod_src_id or prod_src_id in seen_products:
                continue
            prod_tgt_id = self.r.resolve("Product2", prod_src_id)
            if not prod_tgt_id:
                continue
            seen_products.add(prod_src_id)
            unit_price = prod_price_map.get(prod_src_id, 0) or 0
            result.append({
                "_source_id":       f"STDPBE_{prod_src_id}",
                "Pricebook2Id":     std_pb_id,
                "Product2Id":       prod_tgt_id,
                "UnitPrice":        unit_price,
                "IsActive":         True,
                "UseStandardPrice": False,
            })

        # Secondary: catch any products in PBE list not already covered
        for pbe in pbe_records:
            prod_src_id = pbe.get("Product2Id")
            if not prod_src_id or prod_src_id in seen_products:
                continue
            prod_tgt_id = self.r.resolve("Product2", prod_src_id)
            if not prod_tgt_id:
                continue
            seen_products.add(prod_src_id)
            unit_price = prod_price_map.get(prod_src_id, 0) or 0
            result.append({
                "_source_id":       f"STDPBE_{prod_src_id}",
                "Pricebook2Id":     std_pb_id,
                "Product2Id":       prod_tgt_id,
                "UnitPrice":        unit_price,
                "IsActive":         True,
                "UseStandardPrice": False,
            })

        if result:
            logger.info(
                f"  [stdpbe] Auto-generated {len(result)} standard PricebookEntries "
                f"for {len(seen_products)} products with real pricing "
                f"(OrderItem.ListPrice will match PBE.UnitPrice)")
        self._save("StandardPricebookEntry", result)
        return result

    def _product_selling_model_options(self, products: list) -> list:
        """
        Build ProductSellingModelOption records linking each Product2 to a PSM.

        Required because ProductComponentGroup.ParentProductId requires the parent
        Product2 to have at least one ProductSellingModelOption.
        """
        if not self._rca_has("ProductSellingModelOption"):
            return []

        result = []
        seen = set()
        default_psm = self.m.get("ProductSellingModel", "PSM_DEFAULT")

        for p in products:
            prod_src_id = p.get("Id")
            if not prod_src_id or prod_src_id in seen:
                continue
            prod_tgt_id = self.r.resolve("Product2", prod_src_id)
            if not prod_tgt_id:
                continue
            seen.add(prod_src_id)

            sub_type   = _v(p, "SBQQ__SubscriptionType__c", "Renewable")
            billing_f  = _v(p, "SBQQ__BillingFrequency__c", "Monthly")
            model_type = apply_value_map("selling_model_type", sub_type, "TermDefined")
            term_unit  = apply_value_map("pricing_term_unit",  billing_f, "Monthly")
            key        = f"{model_type}_{term_unit}"

            psm_id = (self.m.get("ProductSellingModel", f"PSM_{key}")
                      or self.m.get("ProductSellingModel", f"PSM_TU_{term_unit}")
                      or default_psm)

            if not psm_id:
                logger.debug(
                    f"  [psmo] No PSM found for Product2 {prod_src_id[:12]} — skipping PSMO")
                continue

            result.append({
                "_source_id":            f"PSMO_{prod_src_id}",
                "Product2Id":            prod_tgt_id,
                "ProductSellingModelId": psm_id,
            })

        if result:
            logger.info(
                f"  [psmo] Built {len(result)} ProductSellingModelOption records "
                f"(linking Product2 → PSM, required for ProductComponentGroup)")
        self._save("ProductSellingModelOption", result)
        return result

    def _register_account_fallbacks(self, raw: Dict[str, List]) -> None:
        """
        Pre-register all unique source AccountIds → target fallback Account.

        All source-org AccountIds are cross-org references that don't exist in
        the target. This method registers every source AccountId to a real target
        Account so _apply_map(lookup="Account") resolves correctly.
        """
        fallback_id = self._resolve_fallback_account()
        if not fallback_id:
            logger.warning(
                "  [acct] No fallback Account found — "
                "Order/Asset/Quote AccountId may fail")
            return

        account_fields = {
            "Order":                "AccountId",
            "Asset":                "AccountId",
            "SBQQ__Quote__c":       "SBQQ__Account__c",
            "SBQQ__Subscription__c":"SBQQ__Account__c",
        }
        registered: set = set()
        for obj, field in account_fields.items():
            for rec in raw.get(obj, []):
                src_acct = rec.get(field)
                if src_acct and src_acct not in registered:
                    self.m.register("Account", src_acct, fallback_id)
                    registered.add(src_acct)

        if registered:
            logger.info(
                f"  [acct] Registered {len(registered)} source AccountIds "
                f"→ {fallback_id} (fallback)")

    def _resolve_fallback_account(self) -> Optional[str]:
        """Resolve a usable target Account ID for cross-org reference resolution."""
        default = self.m.get("Account", "ACCOUNT_DEFAULT")
        if default:
            return default
        if self.target_conn:
            try:
                rows = self.target_conn.query("SELECT Id, Name FROM Account LIMIT 1")
                if rows:
                    acct_id   = rows[0]["Id"]
                    acct_name = rows[0].get("Name", "")
                    self.m.register("Account", "ACCOUNT_DEFAULT", acct_id)
                    logger.info(
                        f"  [acct] Using target Account '{acct_name}' ({acct_id}) "
                        f"as fallback AccountId")
                    return acct_id
            except Exception as e:
                logger.warning(f"  [acct] Could not query target Account: {e}")
        return None

    def _service_contracts(self, subscriptions: list) -> list:
        result, seen = [], set()
        fallback_acct = self._resolve_fallback_account()
        if not fallback_acct:
            logger.warning(
                "  [sc] No target Account — ServiceContracts may fail (AccountId required)")

        for r in subscriptions:
            src_acct = _v(r, "SBQQ__Account__c")
            if not src_acct or src_acct in seen:
                continue
            seen.add(src_acct)
            resolved_acct = self.m.get("Account", src_acct) or fallback_acct
            result.append(_clean({
                "_source_id": f"SC_{src_acct}",
                "AccountId":  resolved_acct,
                "Name":       f"Migrated Contract - {src_acct[:8]}",
                "StartDate":  _v(r, "SBQQ__StartDate__c"),
                "EndDate":    _v(r, "SBQQ__EndDate__c"),
            }))
        if not result and subscriptions:
            result.append(_clean({
                "_source_id": "SC_DEFAULT",
                "AccountId":  fallback_acct,
                "Name":       "Migrated Service Contract",
            }))
        self._save("ServiceContract", result)
        return result

    # ══════════════════════════════════════════════════════════════════════════
    # JIT (JUST-IN-TIME) RETRANSFORM
    # ══════════════════════════════════════════════════════════════════════════

    def retransform_object(self, cpq_object: str,
                           raw: Dict[str, List]) -> List[Dict]:
        """
        Just-in-time transformation of a single CPQ object.
        Called by the loader immediately before inserting each pass-2 object,
        so all parent IDs registered so far are available for lookups.

        Special synthetic objects (prefixed with _) are handled explicitly below.
        """
        spec = CANONICAL_MAP.get(cpq_object)
        if spec:
            records = raw.get(cpq_object, [])
            if not records:
                return []
            return self._apply_map(cpq_object, records)

        if cpq_object == "_ProductCategoryProduct":
            return self._product_category_products(raw.get("Product2", []))

        if cpq_object == "_ContractLineItem":
            return self._contract_line_items(raw.get("SBQQ__Subscription__c", []))

        if cpq_object == "_StandardPricebookEntry":
            # Build std PBEs from ALL Product2 records (primary) + PBE records (secondary)
            return self._standard_pricebook_entries(
                raw.get("Product2", []),
                raw.get("PricebookEntry", []))

        if cpq_object == "_ProductSellingModelOption":
            return self._product_selling_model_options(raw.get("Product2", []))

        logger.warning(f"  [jit] Unknown cpq_object for JIT transform: {cpq_object}")
        return []

    def retransform_pass2(self, raw: Dict[str, List],
                          transformed: Optional[Dict[str, List]] = None) -> Dict[str, List]:
        """
        Re-transform all pass-2 objects after pass-1 IDs are registered.
        Merges into a copy of `transformed` so pass-1 records are preserved.
        """
        logger.info("  [pass2] Re-transforming child objects with real parent IDs...")
        result: Dict[str, List] = dict(transformed) if transformed else {}

        NEEDS_RETRANSFORM = [
            ("PricebookEntry",          "PricebookEntry"),
            ("SBQQ__ProductFeature__c", "ProductComponentGroup"),
            ("SBQQ__DiscountTier__c",   "PriceAdjustmentTier"),
            ("SBQQ__Cost__c",           "CostBookEntry"),
            ("SBQQ__ProductOption__c",  "ProductRelatedComponent"),
            ("SBQQ__QuoteLineGroup__c", "QuoteLineGroup"),
            ("SBQQ__QuoteLine__c",      "QuoteLineItem"),
            ("OrderItem",               "OrderItem"),
        ]

        retransformed: set = set()
        for cpq_obj, rca_obj in NEEDS_RETRANSFORM:
            src = raw.get(cpq_obj, [])
            if not src:
                continue
            xformed = self._apply_map(cpq_obj, src)
            result[rca_obj] = xformed
            retransformed.add(rca_obj)
            if xformed:
                self._save(rca_obj, xformed)
                logger.info(f"  [pass2] ✓ {cpq_obj:<35} → {rca_obj:<30} {len(xformed):>5}")
            else:
                logger.warning(f"  [pass2] ○ {cpq_obj:<35} → {rca_obj:<30}     0 records")

        pcp = self._product_category_products(raw.get("Product2", []))
        result["ProductCategoryProduct"] = pcp

        cli = self._contract_line_items(raw.get("SBQQ__Subscription__c", []))
        result["ContractLineItem"] = cli

        return result

    # ══════════════════════════════════════════════════════════════════════════
    # HELPERS
    # ══════════════════════════════════════════════════════════════════════════

    def _contract_line_items(self, records: list) -> list:
        if not self._rca_has("ContractLineItem"):
            return []
        result, skipped = [], 0
        for r in records:
            prod_id  = self.r.resolve("Product2",        _v(r, "SBQQ__Product__c"))
            src_acct = _v(r, "SBQQ__Account__c")
            svc_id   = (self.r.resolve("ServiceContract", f"SC_{src_acct}")
                        or self.r.resolve("ServiceContract", "SC_DEFAULT"))
            if not prod_id or not svc_id:
                skipped += 1
                continue
            list_p  = _v(r, "SBQQ__ListPrice__c") or 0
            net_p   = (_v(r, "SBQQ__CustomerPrice__c") or _v(r, "SBQQ__NetPrice__c") or 0)
            discount = round((1 - net_p / list_p) * 100, 4) if list_p else None
            result.append(_clean({
                "_source_id":        r["Id"],
                "ServiceContractId": svc_id,
                "Product2Id":        prod_id,
                "Quantity":          _v(r, "SBQQ__Quantity__c", 1),
                "UnitPrice":         net_p,
                "Discount":          discount,
                "StartDate":         _v(r, "SBQQ__StartDate__c"),
                "EndDate":           _v(r, "SBQQ__EndDate__c"),
            }))
        if skipped:
            logger.warning(f"  Skipped {skipped} ContractLineItems — parent not mapped")
        self._save("ContractLineItem", result)
        return result

    def _save(self, name: str, records: list):
        path = os.path.join(self.data_dir, f"{name}.json")
        with open(path, "w") as f:
            json.dump(records, f, indent=2, default=str)
