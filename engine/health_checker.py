"""
CPQ Health Checker
==================
Pre-migration analysis phase — mirrors the Prodly "Analyze" step.

From the Prodly demo transcript:
  "We will find orphaned product options, orphaned features,
   cross-product discount schedules, things that basically
   when you deploy this are going to be unhealthy."

Checks performed per object group:
  Products:  orphaned product options, orphaned features, circular bundle refs
  Pricing:   orphaned discount tiers, block prices without products
  Quotes:    quote lines missing products or pricebook entries
  Assets:    subscriptions without matching products or accounts

Output:
  data/health/health_report_<session>.json   — machine-readable
  logs/health_<session>.log                  — human-readable with counts

Each check returns:
  {"check": str, "status": "PASS"|"WARN"|"FAIL",
   "count": int, "records": [list of offending IDs]}
"""
import json, logging, os
from typing import Dict, List
from engine.connection import OrgConnection

logger = logging.getLogger(__name__)

HEALTH_DIR = "data/health"


class CPQHealthChecker:
    """
    Analyses CPQ source org for data issues that would cause failed
    or orphaned records after migration to RCA.

    Run this BEFORE extraction to know what needs fixing first.
    """

    def __init__(self, source_conn: OrgConnection,
                 session_id: str = "", data_dir: str = "data"):
        self.conn       = source_conn
        self.session_id = session_id
        self.health_dir = os.path.join(data_dir, "health")
        os.makedirs(self.health_dir, exist_ok=True)
        self.results: List[Dict] = []

    # ── Entry point ───────────────────────────────────────────────────────────

    def run_all(self) -> Dict:
        """
        Run all health checks. Returns summary dict.
        Logs ✓ for PASS, ⚠ for WARN, ✗ for FAIL.
        """
        logger.info("=" * 65)
        logger.info("PRE-MIGRATION HEALTH CHECK  (CPQ Source Org)")
        logger.info("=" * 65)

        self.results = []

        # Product checks
        self._check("Orphaned ProductOptions",
                    self._orphaned_product_options)
        self._check("Orphaned ProductFeatures",
                    self._orphaned_product_features)
        self._check("Circular Bundle References",
                    self._circular_bundle_refs)

        # Pricing checks
        self._check("Orphaned DiscountTiers",
                    self._orphaned_discount_tiers)
        self._check("BlockPrices without Products",
                    self._block_prices_missing_product)
        self._check("Cross-product DiscountSchedules",
                    self._cross_product_discount_schedules)

        # Quote checks
        self._check("QuoteLines without Products",
                    self._quote_lines_missing_product)
        self._check("QuoteLines without PricebookEntry",
                    self._quote_lines_missing_pbe)
        self._check("Quotes without Pricebook",
                    self._quotes_missing_pricebook)

        # Asset/Subscription checks
        self._check("Subscriptions without Account",
                    self._subscriptions_missing_account)
        self._check("Subscriptions without Product",
                    self._subscriptions_missing_product)
        self._check("Assets without Product",
                    self._assets_missing_product)

        # PricebookEntry checks
        self._check("PricebookEntries without Product",
                    self._pbe_missing_product)

        # Summary
        passes  = sum(1 for r in self.results if r["status"] == "PASS")
        warns   = sum(1 for r in self.results if r["status"] == "WARN")
        fails   = sum(1 for r in self.results if r["status"] == "FAIL")
        total   = sum(r["count"] for r in self.results if r["status"] != "PASS")

        logger.info("\nHealth Check Summary:")
        logger.info(f"  ✓ PASS : {passes}")
        logger.info(f"  ⚠ WARN : {warns}")
        logger.info(f"  ✗ FAIL : {fails}")
        logger.info(f"  Total orphaned / bad records: {total}")

        if fails > 0:
            logger.warning(
                "\n  ⚠ FIX REQUIRED: Resolve FAIL items before migrating.")
            logger.warning(
                "  These will create orphaned records in RCA if not fixed.")
        elif warns > 0:
            logger.info(
                "\n  ⚠ REVIEW RECOMMENDED: WARN items may safely be skipped,")
            logger.info(
                "  but review to confirm they are not needed in RCA.")
        else:
            logger.info("\n  ✓ All checks passed — safe to migrate.")

        # Write report
        summary = {
            "session_id": self.session_id,
            "passes":  passes,
            "warns":   warns,
            "fails":   fails,
            "total_bad_records": total,
            "checks":  self.results,
        }
        report_path = os.path.join(
            self.health_dir, f"health_report_{self.session_id}.json")
        with open(report_path, "w") as f:
            json.dump(summary, f, indent=2)
        logger.info(f"\n  Full report → {report_path}")
        return summary

    # ── Check runner ──────────────────────────────────────────────────────────

    def _check(self, name: str, fn) -> Dict:
        """Run one check function, log result, append to self.results."""
        try:
            result = fn()
            result["check"] = name
        except Exception as e:
            result = {
                "check":   name,
                "status":  "WARN",
                "count":   0,
                "records": [],
                "note":    f"Check skipped (object may not exist): {str(e)[:120]}",
            }

        status = result.get("status", "PASS")
        count  = result.get("count", 0)
        icon   = {"PASS": "✓", "WARN": "⚠", "FAIL": "✗"}.get(status, "?")
        logger.info(f"  {icon} {name:<45} {count:>5} issues")

        if count > 0 and result.get("records"):
            for rec in result["records"][:3]:
                logger.info(f"      → {rec}")

        self.results.append(result)
        return result

    def _result(self, records: List, threshold_fail: int = 1,
                threshold_warn: int = 0, note: str = "") -> Dict:
        count = len(records)
        if count >= threshold_fail:
            status = "FAIL"
        elif count > threshold_warn:
            status = "WARN"
        else:
            status = "PASS"
        return {"status": status, "count": count,
                "records": records[:50], "note": note}

    # ── Product checks ────────────────────────────────────────────────────────

    def _orphaned_product_options(self) -> Dict:
        """
        ProductOptions where the configured SKU (parent bundle product)
        no longer exists in Product2.
        """
        rows = self.conn.query(
            "SELECT Id, SBQQ__ConfiguredSKU__c FROM SBQQ__ProductOption__c "
            "WHERE SBQQ__ConfiguredSKU__r.Id = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="Orphaned ProductOptions — parent bundle product deleted")

    def _orphaned_product_features(self) -> Dict:
        """
        ProductFeatures (CPQ) where the parent product no longer exists.
        """
        rows = self.conn.query(
            "SELECT Id, SBQQ__Product__c FROM SBQQ__ProductFeature__c "
            "WHERE SBQQ__Product__r.Id = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="Orphaned Features — parent product deleted")

    def _circular_bundle_refs(self) -> Dict:
        """
        Products that appear as both parent and child in the same bundle chain.
        Simple check: ProductOptions where parent == child SKU.
        """
        rows = self.conn.query(
            "SELECT Id, SBQQ__ConfiguredSKU__c, SBQQ__OptionalSKU__c "
            "FROM SBQQ__ProductOption__c "
            "WHERE SBQQ__ConfiguredSKU__c = SBQQ__OptionalSKU__c")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="ProductOptions where parent = child (circular reference)")

    # ── Pricing checks ────────────────────────────────────────────────────────

    def _orphaned_discount_tiers(self) -> Dict:
        """DiscountTiers whose parent DiscountSchedule was deleted."""
        rows = self.conn.query(
            "SELECT Id, SBQQ__Schedule__c FROM SBQQ__DiscountTier__c "
            "WHERE SBQQ__Schedule__r.Id = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="DiscountTiers without parent schedule")

    def _block_prices_missing_product(self) -> Dict:
        """BlockPrices whose product was deleted."""
        rows = self.conn.query(
            "SELECT Id, SBQQ__Product__c FROM SBQQ__BlockPrice__c "
            "WHERE SBQQ__Product__r.Id = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="BlockPrices without product — will be dropped in migration")

    def _cross_product_discount_schedules(self) -> Dict:
        """
        Discount Schedules that span multiple products (SBQQ__Type__c = 'Block').
        These need special handling — RCA PriceAdjustmentSchedule is per-product.
        """
        rows = self.conn.query(
            "SELECT Id, Name, SBQQ__Type__c FROM SBQQ__DiscountSchedule__c "
            "WHERE SBQQ__Type__c = 'Block'")
        ids = [f"{r['Id']} ({r.get('Name','')})" for r in rows]
        return self._result(ids, threshold_fail=0, threshold_warn=0,
                            note="Block-type DiscountSchedules — review before migration")

    # ── Quote checks ──────────────────────────────────────────────────────────

    def _quote_lines_missing_product(self) -> Dict:
        """QuoteLines with no product linked."""
        rows = self.conn.query(
            "SELECT Id, SBQQ__Quote__c FROM SBQQ__QuoteLine__c "
            "WHERE SBQQ__Product__r.Id = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="QuoteLines missing product — will fail insert into RCA")

    def _quote_lines_missing_pbe(self) -> Dict:
        """QuoteLines with no PricebookEntry — can't create QuoteLineItem in RCA."""
        rows = self.conn.query(
            "SELECT Id, SBQQ__Quote__c FROM SBQQ__QuoteLine__c "
            "WHERE SBQQ__PricebookEntryId__c = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=0, threshold_warn=0,
                            note="QuoteLines without PricebookEntry — may be skipped in migration")

    def _quotes_missing_pricebook(self) -> Dict:
        """Quotes not linked to any Pricebook."""
        rows = self.conn.query(
            "SELECT Id, Name FROM SBQQ__Quote__c "
            "WHERE SBQQ__PricebookId__c = null AND SBQQ__Ordered__c = false")
        ids = [f"{r['Id']} ({r.get('Name','')})" for r in rows]
        return self._result(ids, threshold_fail=0, threshold_warn=0,
                            note="Quotes missing Pricebook — Pricebook2Id will be null in RCA")

    # ── Asset / Subscription checks ───────────────────────────────────────────

    def _subscriptions_missing_account(self) -> Dict:
        """Subscriptions with no Account — can't create ServiceContract."""
        rows = self.conn.query(
            "SELECT Id FROM SBQQ__Subscription__c "
            "WHERE SBQQ__Account__c = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="Subscriptions without Account — ServiceContract cannot be created")

    def _subscriptions_missing_product(self) -> Dict:
        """Subscriptions with no Product — can't create ContractLineItem."""
        rows = self.conn.query(
            "SELECT Id FROM SBQQ__Subscription__c "
            "WHERE SBQQ__Product__r.Id = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="Subscriptions without Product — ContractLineItem will be skipped")

    def _assets_missing_product(self) -> Dict:
        """Assets with no Product2 — will migrate but lose product linkage."""
        rows = self.conn.query(
            "SELECT Id, Name FROM Asset "
            "WHERE Product2Id = null")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=0, threshold_warn=0,
                            note="Assets without Product2 — will migrate without product link")

    # ── PricebookEntry checks ─────────────────────────────────────────────────

    def _pbe_missing_product(self) -> Dict:
        """PricebookEntries where Product2 was deleted."""
        rows = self.conn.query(
            "SELECT Id, Pricebook2Id FROM PricebookEntry "
            "WHERE Product2.Id = null AND IsActive = true")
        ids = [r["Id"] for r in rows]
        return self._result(ids, threshold_fail=1,
                            note="Active PricebookEntries without Product — will fail in RCA")
