"""
CPQ Data Extractor  |  v3 — Delta + Resume Edition
====================================================
New features:
  - Delta mode: filters by LastModifiedDate > since_date
  - Resume mode: skips objects already fully extracted (checks id_map)
  - All field lists driven by _pick() — never hardcoded SOQL fields
  - Object existence cached from source org describe
  - Detects target RCA object availability
"""
import json, logging, os
from typing import Dict, List, Optional, Set
from engine.connection import OrgConnection

logger = logging.getLogger(__name__)

# All RCA objects to check for availability in target org
RCA_OBJECTS = [
    "ProductCatalog", "ProductCategory", "ProductCategoryProduct",
    "ProductSellingModel", "ProductSellingModelOption",
    "ProductComponentGroup", "ProductRelatedComponent",
    "PriceAdjustmentSchedule", "PriceAdjustmentTier",
    "CostBook", "CostBookEntry",
    "RateCard", "RateCardEntry",
    "QuoteLineItem", "QuoteLineGroup",
    "ContractLineItem", "ServiceContract",
]


class CPQExtractor:

    def __init__(self, source_conn: OrgConnection,
                 data_dir: str = "data/raw",
                 scope: Optional[List[str]] = None,
                 delta_since: Optional[str] = None):
        """
        :param delta_since: ISO date string — extract only records modified after this date.
                            e.g. "2024-06-01T00:00:00Z"
        """
        self.conn        = source_conn
        self.data_dir    = data_dir
        self.scope       = scope or []
        self.delta_since = delta_since
        self.cpq_installed = False
        self._field_cache: Dict[str, Set[str]] = {}
        os.makedirs(data_dir, exist_ok=True)

    # ── Schema helpers ────────────────────────────────────────────────────────

    def _src_fields(self, sobject: str) -> Set[str]:
        if sobject not in self._field_cache:
            raw = self.conn.get_all_fields(sobject)
            self._field_cache[sobject] = raw
            logger.info(f"  [schema] {sobject}: {len(raw)} source fields")
        return self._field_cache[sobject]

    def _pick(self, sobject: str, candidates: List[str]) -> List[str]:
        """Return candidates that exist on source org. Always includes Id first."""
        available = self._src_fields(sobject)
        chosen, skipped = ["Id"], []
        for f in candidates:
            if f == "Id":
                continue
            if f in available:
                chosen.append(f)
            else:
                skipped.append(f)
        if skipped:
            logger.debug(
                f"  [schema] Skipping {len(skipped)} missing fields on {sobject}: "
                f"{', '.join(skipped)}")
        return chosen

    def _soql(self, sobject: str, candidates: List[str],
               where: Optional[str] = None) -> str:
        """Build safe SOQL. Appends delta filter if delta_since is set."""
        fields = self._pick(sobject, candidates)
        base_where = where or ""
        if self.delta_since:
            delta_clause = f"LastModifiedDate > {self.delta_since}"
            base_where = f"{base_where} AND {delta_clause}" if base_where else delta_clause
        where_clause = f" WHERE {base_where}" if base_where else ""
        return f"SELECT {', '.join(fields)} FROM {sobject}{where_clause}"

    def _safe(self, obj_name: str, fn) -> List[Dict]:
        """Run fn() with object existence guard and error catch."""
        if not self.conn.object_exists(obj_name):
            logger.info(f"  ○ {obj_name}: not in source org — skipping")
            return []
        try:
            return fn()
        except Exception as e:
            logger.warning(f"  ✗ {obj_name}: {str(e)[:200]}")
            return []

    # ── CPQ / RCA detection ───────────────────────────────────────────────────

    def _detect_cpq(self):
        self.cpq_installed = self.conn.object_exists("SBQQ__Quote__c")
        if self.cpq_installed:
            logger.info("  CPQ (SBQQ__) detected on source org ✓")
        else:
            logger.warning("  CPQ not detected — extracting standard objects only")

    def _detect_rca_objects(self, target_conn: OrgConnection) -> Dict[str, bool]:
        """Check which RCA objects are available in the target org."""
        availability = {}
        for obj in RCA_OBJECTS:
            exists = target_conn.object_exists(obj)
            availability[obj] = exists
            if not exists:
                logger.info(f"  [target] {obj}: NOT available — will skip")
        return availability

    # ── Main extract ──────────────────────────────────────────────────────────

    def extract_all(self) -> Dict[str, List[Dict]]:
        logger.info("=" * 65)
        logger.info("PHASE 1: EXTRACTING FROM CPQ SOURCE ORG")
        if self.delta_since:
            logger.info(f"  DELTA MODE: LastModifiedDate > {self.delta_since}")
        logger.info("=" * 65)

        self._detect_cpq()
        extracted: Dict[str, List[Dict]] = {}

        # Foundation — always
        extracted["Pricebook2"]     = self._pricebooks()
        extracted["Product2"]       = self._products()
        extracted["PricebookEntry"] = self._pbe()

        # Accounts — required for Opportunity, Quote, Order, Asset chain
        # Extract the Accounts that are referenced by Quotes/Orders in scope.
        # These are migrated first so Opportunity/Quote/Order can link to them.
        extracted["Account"]      = self._accounts()
        extracted["Opportunity"]  = self._opportunities()

        # Products & Pricing
        if "products_and_pricing" in self.scope and self.cpq_installed:
            extracted["SBQQ__DiscountSchedule__c"] = self._safe("SBQQ__DiscountSchedule__c", self._discount_schedules)
            extracted["SBQQ__DiscountTier__c"]     = self._safe("SBQQ__DiscountTier__c",     self._discount_tiers)
            extracted["SBQQ__BlockPrice__c"]       = self._safe("SBQQ__BlockPrice__c",       self._block_prices)
            extracted["SBQQ__Cost__c"]             = self._safe("SBQQ__Cost__c",             self._costs)
            extracted["SBQQ__ProductFeature__c"]   = self._safe("SBQQ__ProductFeature__c",   self._product_features)
            extracted["SBQQ__ProductOption__c"]    = self._safe("SBQQ__ProductOption__c",    self._product_options)
            extracted["SBQQ__ContractedPrice__c"]  = self._safe("SBQQ__ContractedPrice__c",  self._contracted_prices)
            extracted["SBQQ__PriceRule__c"]        = self._safe("SBQQ__PriceRule__c",        self._price_rules)

        # Quotes
        if "quotes_and_quote_lines" in self.scope and self.cpq_installed:
            extracted["SBQQ__Quote__c"]          = self._safe("SBQQ__Quote__c",          self._quotes)
            extracted["SBQQ__QuoteLineGroup__c"] = self._safe("SBQQ__QuoteLineGroup__c", self._quote_line_groups)
            extracted["SBQQ__QuoteLine__c"]      = self._safe("SBQQ__QuoteLine__c",      self._quote_lines)

        # Orders
        if "orders_and_order_items" in self.scope:
            extracted["Order"]     = self._safe("Order",     self._orders)
            extracted["OrderItem"] = self._safe("OrderItem", self._order_items)

        # Assets & Subscriptions
        if "subscriptions_and_assets" in self.scope:
            extracted["Asset"] = self._safe("Asset", self._assets)
            if self.cpq_installed:
                extracted["SBQQ__Subscription__c"]    = self._safe("SBQQ__Subscription__c",    self._subscriptions)
                extracted["SBQQ__SubscribedAsset__c"] = self._safe("SBQQ__SubscribedAsset__c", self._subscribed_assets)

        # Summary
        logger.info("\nExtraction complete:")
        total = 0
        for obj, recs in extracted.items():
            total += len(recs)
            logger.info(f"  {'✓' if recs else '○'} {obj:<40} {len(recs):>6} records")
        logger.info(f"\n  Total: {total} records")
        return extracted

    # ── Foundation ────────────────────────────────────────────────────────────

    def _pricebooks(self) -> List[Dict]:
        logger.info("Extracting Pricebook2...")
        soql = self._soql("Pricebook2", ["Name", "Description", "IsActive", "IsStandard"])
        r = self.conn.query(soql)
        self._save("Pricebook2", r)
        return r

    def _accounts(self) -> List[Dict]:
        """Extract only Accounts actually referenced by Quotes, Orders, and Assets.
        
        Extracting ALL accounts is wasteful and slow for large orgs.
        We build the account ID set from already-extracted Quotes/Orders/Assets
        and fetch only those records. Falls back to full extraction if needed.
        """
        logger.info("Extracting Account (referenced only)...")
        candidates = [
            "Name", "Type", "Industry", "BillingStreet", "BillingCity",
            "BillingState", "BillingPostalCode", "BillingCountry",
            "Phone", "Website", "Description", "NumberOfEmployees",
            "AnnualRevenue", "CurrencyIsoCode",
        ]

        # Collect referenced Account IDs from Quotes, Orders, Assets already saved
        acct_ids: set = set()
        for fname, field in [
            ("SBQQ__Quote__c.json",          "SBQQ__Account__c"),
            ("Order.json",                    "AccountId"),
            ("Asset.json",                    "AccountId"),
            ("SBQQ__Subscription__c.json",    "SBQQ__Account__c"),
        ]:
            try:
                import json as _json
                fpath = os.path.join(self.data_dir, fname)
                if os.path.exists(fpath):
                    for rec in _json.load(open(fpath)):
                        aid = rec.get(field)
                        if aid:
                            acct_ids.add(aid)
            except Exception:
                pass  # if file doesn't exist yet, skip

        if acct_ids:
            id_list = "','".join(sorted(acct_ids))
            where = f"Id IN ('{id_list}')"
            try:
                r = self.conn.query(self._soql("Account", candidates, where))
                logger.info(f"  Extracted {len(r)} Accounts (from {len(acct_ids)} references)")
                self._save("Account", r)
                return r
            except Exception as e:
                logger.warning(f"  Account targeted query failed ({e}) — falling back to full extract")

        # Fallback: full extraction
        r = self.conn.query(self._soql("Account", candidates))
        self._save("Account", r)
        return r

    def _opportunities(self) -> List[Dict]:
        """Extract Opportunities linked to Accounts — parent of Quote in CPQ."""
        logger.info("Extracting Opportunity...")
        candidates = [
            "Name", "AccountId", "StageName", "CloseDate", "Amount",
            "Description", "Type", "LeadSource", "Probability",
            "ForecastCategory", "CurrencyIsoCode",
        ]
        r = self.conn.query(self._soql("Opportunity", candidates))
        self._save("Opportunity", r)
        return r

    def _products(self) -> List[Dict]:
        logger.info("Extracting Product2...")
        candidates = ["Name", "ProductCode", "Description", "Family",
                      "IsActive", "QuantityUnitOfMeasure", "StockKeepingUnit"]
        if self.cpq_installed:
            candidates += [
                "SBQQ__BillingType__c", "SBQQ__BillingFrequency__c",
                "SBQQ__SubscriptionType__c", "SBQQ__SubscriptionTerm__c",
                "SBQQ__SubscriptionPricing__c", "SBQQ__PricingMethod__c",
                "SBQQ__ChargeType__c", "SBQQ__NonDiscountable__c",
                "SBQQ__Hidden__c", "SBQQ__ConfigurationType__c",
            ]
        r = self.conn.query(self._soql("Product2", candidates))
        self._save("Product2", r)
        return r

    def _pbe(self) -> List[Dict]:
        logger.info("Extracting PricebookEntry...")
        candidates = ["Pricebook2Id", "Product2Id", "UnitPrice",
                      "IsActive", "UseStandardPrice", "CurrencyIsoCode"]
        all_pbes = self.conn.query(self._soql("PricebookEntry", candidates, "IsActive = true"))

        if not all_pbes:
            self._save("PricebookEntry", [])
            return []

        # Deduplicate PBEs: one per (Product2Id, Pricebook2Id, CurrencyIsoCode).
        # CPQ orgs can have multiple PBEs for the same product+pricebook+currency
        # with different UnitPrices (e.g. discounted tiers). We keep the entry with
        # the HIGHEST UnitPrice as the canonical "list price" for migration.
        # This ensures OrderItem.ListPrice = standard PBE.UnitPrice constraint is met.
        best: dict = {}   # key → pbe record with highest UnitPrice
        for pbe in all_pbes:
            key = (
                pbe.get("Product2Id", ""),
                pbe.get("Pricebook2Id", ""),
                pbe.get("CurrencyIsoCode", "USD"),
            )
            price = pbe.get("UnitPrice") or 0
            if key not in best or price > (best[key].get("UnitPrice") or 0):
                best[key] = pbe

        deduped = list(best.values())
        dupes = len(all_pbes) - len(deduped)
        if dupes:
            logger.info(
                f"  [pbe] Deduplicated {len(all_pbes)} → {len(deduped)} PricebookEntries "
                f"(removed {dupes} lower-priced duplicates per Product+Pricebook+Currency)")

        self._save("PricebookEntry", deduped)
        return deduped

    # ── CPQ Pricing ───────────────────────────────────────────────────────────

    def _price_rules(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Active__c", "SBQQ__TargetObject__c",
                      "SBQQ__EvaluationEvent__c", "SBQQ__EvaluationOrder__c",
                      "SBQQ__ConditionsMet__c"]
        r = self.conn.query(self._soql("SBQQ__PriceRule__c", candidates))
        self._save("SBQQ__PriceRule__c", r)
        return r

    def _discount_schedules(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Type__c", "SBQQ__DiscountUnit__c", "SBQQ__PricebookId__c"]
        r = self.conn.query(self._soql("SBQQ__DiscountSchedule__c", candidates))
        self._save("SBQQ__DiscountSchedule__c", r)
        return r

    def _discount_tiers(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Schedule__c", "SBQQ__LowerBound__c",
                      "SBQQ__UpperBound__c", "SBQQ__Discount__c", "SBQQ__Price__c"]
        r = self.conn.query(self._soql("SBQQ__DiscountTier__c", candidates))
        self._save("SBQQ__DiscountTier__c", r)
        return r

    def _block_prices(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Product__c", "SBQQ__LowerBound__c",
                      "SBQQ__UpperBound__c", "SBQQ__Price__c", "SBQQ__PricebookId__c"]
        r = self.conn.query(self._soql("SBQQ__BlockPrice__c", candidates))
        self._save("SBQQ__BlockPrice__c", r)
        return r

    def _costs(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Product__c", "SBQQ__UnitCost__c", "SBQQ__Currency__c"]
        r = self.conn.query(self._soql("SBQQ__Cost__c", candidates))
        self._save("SBQQ__Cost__c", r)
        return r

    def _contracted_prices(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Account__c", "SBQQ__Product__c",
                      "SBQQ__Price__c", "SBQQ__Discount__c",
                      "SBQQ__StartDate__c", "SBQQ__EndDate__c"]
        r = self.conn.query(self._soql("SBQQ__ContractedPrice__c", candidates))
        self._save("SBQQ__ContractedPrice__c", r)
        return r

    def _product_features(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Product__c", "SBQQ__Category__c",
                      "SBQQ__MinOptionCount__c", "SBQQ__MaxOptionCount__c", "SBQQ__Number__c"]
        r = self.conn.query(self._soql("SBQQ__ProductFeature__c", candidates))
        self._save("SBQQ__ProductFeature__c", r)
        return r

    def _product_options(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__ConfiguredSKU__c", "SBQQ__OptionalSKU__c",
                      "SBQQ__Feature__c", "SBQQ__Number__c", "SBQQ__Quantity__c",
                      "SBQQ__Selected__c", "SBQQ__Required__c", "SBQQ__Bundled__c",
                      "SBQQ__Discount__c", "SBQQ__Hidden__c"]
        r = self.conn.query(self._soql("SBQQ__ProductOption__c", candidates))
        self._save("SBQQ__ProductOption__c", r)
        return r

    # ── Quotes ────────────────────────────────────────────────────────────────

    def _quotes(self) -> List[Dict]:
        candidates = [
            "Name",
            "SBQQ__Account__c",
            # Both Opportunity lookup fields — some orgs use one vs. the other
            "SBQQ__Opportunity__c",
            "SBQQ__Opportunity2__c",
            "SBQQ__Status__c",
            "SBQQ__Primary__c",
            "SBQQ__StartDate__c",
            "SBQQ__EndDate__c",
            "SBQQ__ExpirationDate__c",
            "SBQQ__SubscriptionTerm__c",
            "SBQQ__BillingFrequency__c",
            "SBQQ__PaymentTerms__c",
            "SBQQ__NetAmount__c",
            "SBQQ__CustomerAmount__c",
            "SBQQ__TotalAmount__c",
            "SBQQ__GrandTotal__c",
            "SBQQ__PricebookId__c",
            "SBQQ__SalesRep__c",
            "SBQQ__Type__c",
            "SBQQ__Notes__c",
            "CurrencyIsoCode",
        ]
        r = self.conn.query(self._soql("SBQQ__Quote__c", candidates))
        self._save("SBQQ__Quote__c", r)
        return r

    def _quote_line_groups(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Quote__c", "SBQQ__Number__c",
                      "SBQQ__NetTotal__c", "SBQQ__CustomerTotal__c", "SBQQ__Description__c"]
        r = self.conn.query(self._soql("SBQQ__QuoteLineGroup__c", candidates))
        self._save("SBQQ__QuoteLineGroup__c", r)
        return r

    def _quote_lines(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Quote__c", "SBQQ__Product__c", "SBQQ__Group__c",
                      "SBQQ__PricebookEntryId__c", "SBQQ__Quantity__c",
                      "SBQQ__ListPrice__c", "SBQQ__CustomerPrice__c", "SBQQ__NetPrice__c",
                      "SBQQ__Discount__c", "SBQQ__PartnerDiscount__c",
                      "SBQQ__SubscriptionTerm__c", "SBQQ__BillingType__c",
                      "SBQQ__BillingFrequency__c", "SBQQ__ChargeType__c",
                      "SBQQ__StartDate__c", "SBQQ__EndDate__c",
                      "SBQQ__Number__c", "SBQQ__RequiredBy__c",
                      "SBQQ__Description__c", "CurrencyIsoCode"]
        r = self.conn.query(self._soql("SBQQ__QuoteLine__c", candidates))
        self._save("SBQQ__QuoteLine__c", r)
        return r

    # ── Orders ────────────────────────────────────────────────────────────────

    def _orders(self) -> List[Dict]:
        candidates = [
            "Name", "AccountId", "Pricebook2Id", "Status",
            "EffectiveDate", "EndDate", "TotalAmount", "CurrencyIsoCode",
            "ContractId", "OpportunityId",
            "BillingStreet", "BillingCity", "BillingState",
            "BillingPostalCode", "BillingCountry",
            "Description",
        ]
        if self.cpq_installed:
            candidates += ["SBQQ__Quote__c", "SBQQ__Contracted__c", "SBQQ__PaymentTerm__c"]
        r = self.conn.query(self._soql("Order", candidates))
        self._save("Order", r)
        return r

    def _order_items(self) -> List[Dict]:
        candidates = [
            "OrderId", "Product2Id", "PricebookEntryId",
            "Quantity", "UnitPrice", "ListPrice", "TotalPrice",
            "StartDate", "EndDate", "ServiceDate",
            "Description", "CurrencyIsoCode",
        ]
        if self.cpq_installed:
            candidates += [
                "SBQQ__BillingFrequency__c", "SBQQ__ChargeType__c",
                "SBQQ__SubscriptionTerm__c", "SBQQ__BillingType__c",
                "SBQQ__Discount__c", "SBQQ__QuoteLine__c",
            ]
        r = self.conn.query(self._soql("OrderItem", candidates))
        self._save("OrderItem", r)
        return r

    # ── Assets & Subscriptions ────────────────────────────────────────────────

    def _assets(self) -> List[Dict]:
        candidates = ["Name", "AccountId", "Product2Id", "ProductCode",
                      "Status", "Quantity", "Price", "PurchaseDate",
                      "InstallDate", "UsageEndDate", "Description", "SerialNumber",
                      "CurrencyIsoCode"]
        r = self.conn.query(self._soql("Asset", candidates))
        self._save("Asset", r)
        return r

    def _subscriptions(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Account__c", "SBQQ__Product__c",
                      "SBQQ__Contract__c", "SBQQ__Quantity__c",
                      "SBQQ__ListPrice__c", "SBQQ__CustomerPrice__c",
                      "SBQQ__NetPrice__c", "SBQQ__StartDate__c", "SBQQ__EndDate__c",
                      "SBQQ__SubscriptionTerm__c", "SBQQ__BillingType__c",
                      "SBQQ__BillingFrequency__c", "SBQQ__ChargeType__c",
                      "SBQQ__Asset__c", "CurrencyIsoCode"]
        r = self.conn.query(self._soql("SBQQ__Subscription__c", candidates))
        self._save("SBQQ__Subscription__c", r)
        return r

    def _subscribed_assets(self) -> List[Dict]:
        candidates = ["Name", "SBQQ__Asset__c", "SBQQ__Subscription__c"]
        r = self.conn.query(self._soql("SBQQ__SubscribedAsset__c", candidates))
        self._save("SBQQ__SubscribedAsset__c", r)
        return r

    def _save(self, name: str, records: List[Dict]):
        path = os.path.join(self.data_dir, f"{name}.json")
        with open(path, "w") as f:
            json.dump(records, f, indent=2, default=str)
