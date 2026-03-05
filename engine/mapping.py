"""
Canonical Mapping Layer  —  CPQ → RCA
======================================
Every field, object, value-map, and dependency is declared here as data.
No field names are hardcoded in transformer.py — everything flows through
these dicts.

Relationship hierarchy migrated:
  Account → Opportunity → Quote → QuoteLineGroup → QuoteLineItem
                                → Order → OrderItem
  Product2 → PricebookEntry (std + custom)
           → ProductSellingModel / ProductSellingModelOption
           → ProductComponentGroup (bundles) → ProductRelatedComponent
           → ProductCategory / ProductCategoryProduct
"""
from typing import Dict, List, Any

# ── Picklist value maps ────────────────────────────────────────────────────────

VALUE_MAPS: Dict[str, Dict[str, str]] = {
    "quote_status": {
        "Draft":      "Draft",
        "In Review":  "Needs Review",
        "Approved":   "Presented",
        "Presented":  "Presented",
        "Rejected":   "Denied",
        "Contracted": "Accepted",
        "Closed":     "Accepted",
    },
    "selling_model_type": {
        "Renewable":  "TermDefined",
        "Evergreen":  "Evergreen",
        "One-Time":   "OneTime",
        "Recurring":  "TermDefined",
    },
    "pricing_term_unit": {
        "Monthly":    "Monthly",
        "Quarterly":  "Quarterly",
        "Annual":     "Annual",
        "Semiannual": "SemiAnnual",
        "Weekly":     "Weekly",
        "Evergreen":  "Monthly",
    },
    "discount_unit": {
        "Amount":     "DiscountAmount",
        "Percentage": "DiscountPercent",
    },
    "asset_status": {
        "Installed":   "Installed",
        "Purchased":   "Purchased",
        "Shipped":     "Shipped",
        "Registered":  "Registered",
        "Obsolete":    "Obsolete",
    },
    "billing_frequency": {
        "Monthly":    "Monthly",
        "Quarterly":  "Quarterly",
        "Annual":     "Annual",
        "Semiannual": "SemiAnnual",
        "Weekly":     "Weekly",
    },
    "charge_type": {
        "Recurring":  "Recurring",
        "One-Time":   "OneTime",
        "Usage":      "Usage",
    },
}


def apply_value_map(map_name: str, value: Any, default: Any = None) -> Any:
    """Look up value in named map; return default if not found."""
    if value is None:
        return default
    result = VALUE_MAPS.get(map_name, {}).get(str(value))
    return result if result is not None else default


# ── Object dependency declarations ────────────────────────────────────────────
OBJECT_DEPENDENCIES: Dict[str, List[str]] = {
    "Account":                    [],
    "Pricebook2":                 [],
    "Product2":                   [],
    "ProductSellingModel":        [],
    "PriceAdjustmentSchedule":    [],
    "CostBook":                   [],
    "ProductCatalog":             [],
    "Opportunity":                ["Account"],
    "ProductCategory":            ["ProductCatalog"],
    "ProductSellingModelOption":  ["Product2", "ProductSellingModel"],
    "ProductComponentGroup":      ["Product2", "ProductSellingModelOption"],
    "Quote":                      ["Account", "Opportunity", "Pricebook2"],
    "Order":                      ["Account", "Pricebook2"],
    "Asset":                      ["Product2", "Account"],
    "ServiceContract":            ["Account"],
    "PricebookEntry":             ["Pricebook2", "Product2", "ProductSellingModelOption"],
    "PriceAdjustmentTier":        ["PriceAdjustmentSchedule"],
    "CostBookEntry":              ["CostBook", "Product2"],
    "ProductRelatedComponent":    ["Product2", "ProductComponentGroup"],
    "ProductCategoryProduct":     ["ProductCategory", "Product2"],
    "QuoteLineGroup":             ["Quote"],
    "QuoteLineItem":              ["Quote", "QuoteLineGroup", "PricebookEntry", "Product2"],
    "OrderItem":                  ["Order", "PricebookEntry", "Product2"],
    "ContractLineItem":           ["ServiceContract", "Product2"],
}


# ── Canonical field map ────────────────────────────────────────────────────────
CANONICAL_MAP: Dict[str, Dict] = {

    # ── Account → Account ────────────────────────────────────────────────────
    "Account": {
        "rca_object": "Account",
        "pass": 1,
        "fields": {
            "Id":                 {"target": "_source_id",       "required": True},
            "Name":               {"target": "Name",              "required": True},
            "Type":               {"target": "Type",              "required": False},
            "Industry":           {"target": "Industry",          "required": False},
            "BillingStreet":      {"target": "BillingStreet",     "required": False},
            "BillingCity":        {"target": "BillingCity",       "required": False},
            "BillingState":       {"target": "BillingState",      "required": False},
            "BillingPostalCode":  {"target": "BillingPostalCode", "required": False},
            "BillingCountry":     {"target": "BillingCountry",    "required": False},
            "Phone":              {"target": "Phone",             "required": False},
            "Website":            {"target": "Website",           "required": False},
            "Description":        {"target": "Description",       "required": False},
            "NumberOfEmployees":  {"target": "NumberOfEmployees", "required": False},
            "AnnualRevenue":      {"target": "AnnualRevenue",     "required": False},
        },
    },

    # ── Opportunity → Opportunity ─────────────────────────────────────────────
    "Opportunity": {
        "rca_object": "Opportunity",
        "pass": 1,
        "fields": {
            "Id":           {"target": "_source_id", "required": True},
            "Name":         {"target": "Name",        "required": True},
            "AccountId":    {"target": "AccountId",   "required": False, "lookup": "Account"},
            "StageName":    {"target": "StageName",   "required": True,  "default": "Prospecting"},
            "CloseDate":    {"target": "CloseDate",   "required": True},
            "Amount":       {"target": "Amount",      "required": False},
            "Description":  {"target": "Description", "required": False},
            "Type":         {"target": "Type",        "required": False},
            "LeadSource":   {"target": "LeadSource",  "required": False},
            "Probability":  {"target": "Probability", "required": False},
        },
    },

    # ── Pricebook2 → Pricebook2 ───────────────────────────────────────────────
    "Pricebook2": {
        "rca_object": "Pricebook2",
        "pass": 1,
        "filter": {"IsStandard": True},   # skip Standard pricebook; mapped separately
        "fields": {
            "Id":          {"target": "_source_id", "required": True},
            "Name":        {"target": "Name",        "required": True},
            "Description": {"target": "Description", "required": False},
            "IsActive":    {"target": "IsActive",    "required": False, "default": True},
        },
    },

    # ── Product2 → Product2 ───────────────────────────────────────────────────
    "Product2": {
        "rca_object": "Product2",
        "pass": 1,
        "fields": {
            "Id":                    {"target": "_source_id",           "required": True},
            "Name":                  {"target": "Name",                  "required": True},
            "ProductCode":           {"target": "ProductCode",           "required": False},
            "Description":           {"target": "Description",           "required": False},
            "Family":                {"target": "Family",                "required": False},
            "IsActive":              {"target": "IsActive",              "required": False, "default": True},
            "QuantityUnitOfMeasure": {"target": "QuantityUnitOfMeasure", "required": False},
        },
    },

    # ── SBQQ__DiscountSchedule__c → PriceAdjustmentSchedule ─────────────────
    "SBQQ__DiscountSchedule__c": {
        "rca_object": "PriceAdjustmentSchedule",
        "pass": 1,
        "fields": {
            "Id":                    {"target": "_source_id",    "required": True},
            "Name":                  {"target": "Name",           "required": True},
            "SBQQ__DiscountUnit__c": {"target": "AdjustmentType","required": False,
                                     "transform": "discount_unit","default": "DiscountPercent"},
        },
        "static_fields": {"Status": "Active"},
    },

    # ── SBQQ__Quote__c → Quote ────────────────────────────────────────────────
    # Pricebook2Id forced to STANDARD_PRICEBOOK so QuoteLineItem PBEs always match.
    # OpportunityId tries SBQQ__Opportunity__c first, falls back to SBQQ__Opportunity2__c.
    "SBQQ__Quote__c": {
        "rca_object": "Quote",
        "pass": 1,
        "fields": {
            "Id":                        {"target": "_source_id",         "required": True},
            "Name":                      {"target": "Name",               "required": True},
            "SBQQ__Account__c":          {"target": "AccountId",          "required": False,
                                         "lookup": "Account"},
            "SBQQ__Opportunity__c":      {"target": "OpportunityId",      "required": False,
                                         "lookup": "Opportunity"},
            "SBQQ__Opportunity2__c":     {"target": "_alt_OpportunityId", "required": False,
                                         "lookup": "Opportunity"},
            "SBQQ__PricebookId__c":      {"target": "Pricebook2Id",       "required": False,
                                         "lookup": "Pricebook2",
                                         "key_override": "STANDARD_PRICEBOOK"},
            "SBQQ__Status__c":           {"target": "Status",             "required": False,
                                         "transform": "quote_status", "default": "Draft"},
            "SBQQ__ExpirationDate__c":   {"target": "ExpirationDate",     "required": False},
            "SBQQ__TotalAmount__c":      {"target": "GrandTotal",         "required": False},
            "SBQQ__NetAmount__c":        {"target": "TotalPrice",         "required": False},
            "SBQQ__StartDate__c":        {"target": "StartDate",          "required": False},
            "SBQQ__EndDate__c":          {"target": "EndDate",            "required": False},
            "SBQQ__PaymentTerms__c":     {"target": "PaymentTerm",        "required": False},
            "SBQQ__Notes__c":            {"target": "Description",        "required": False},
            "CurrencyIsoCode":           {"target": "CurrencyIsoCode",    "required": False},
        },
    },

    # ── Order → Order ─────────────────────────────────────────────────────────
    # Pricebook2Id forced to STANDARD_PRICEBOOK so OrderItem PBEs always match.
    # SBQQ__Quote__c used to derive OpportunityId via the quote-opportunity bridge.
    "Order": {
        "rca_object": "Order",
        "pass": 1,
        "fields": {
            "Id":                {"target": "_source_id",       "required": True},
            "AccountId":         {"target": "AccountId",        "required": False,
                                 "lookup": "Account"},
            "Pricebook2Id":      {"target": "Pricebook2Id",     "required": False,
                                 "lookup": "Pricebook2",
                                 "key_override": "STANDARD_PRICEBOOK"},
            # Derive OpportunityId from the CPQ Quote linked to this Order.
            # lookup_via_quote_opportunity: resolve SBQQ__Quote__c → Quote → OpportunityId.
            "SBQQ__Quote__c":    {"target": "OpportunityId",    "required": False,
                                 "lookup_via_quote_opportunity": True},
            "EffectiveDate":     {"target": "EffectiveDate",    "required": True},
            "EndDate":           {"target": "EndDate",          "required": False},
            "Description":       {"target": "Description",      "required": False},
            "BillingStreet":     {"target": "BillingStreet",    "required": False},
            "BillingCity":       {"target": "BillingCity",      "required": False},
            "BillingState":      {"target": "BillingState",     "required": False},
            "BillingPostalCode": {"target": "BillingPostalCode","required": False},
            "BillingCountry":    {"target": "BillingCountry",   "required": False},
        },
        "static_fields": {"Status": "Draft"},
    },

    # ── Asset → Asset ─────────────────────────────────────────────────────────
    "Asset": {
        "rca_object": "Asset",
        "pass": 1,
        "fields": {
            "Id":           {"target": "_source_id",  "required": True},
            "Name":         {"target": "Name",         "required": True},
            "AccountId":    {"target": "AccountId",    "required": False, "lookup": "Account"},
            "Product2Id":   {"target": "Product2Id",   "required": False, "lookup": "Product2"},
            "ProductCode":  {"target": "ProductCode",  "required": False},
            "Status":       {"target": "Status",       "required": False, "default": "Installed"},
            "Quantity":     {"target": "Quantity",     "required": False, "default": 1},
            "Price":        {"target": "Price",        "required": False},
            "PurchaseDate": {"target": "PurchaseDate", "required": False},
            "InstallDate":  {"target": "InstallDate",  "required": False},
            "UsageEndDate": {"target": "UsageEndDate", "required": False},
            "Description":  {"target": "Description",  "required": False},
            "SerialNumber": {"target": "SerialNumber", "required": False},
        },
    },

    # ── SBQQ__DiscountTier__c → PriceAdjustmentTier ──────────────────────────
    "SBQQ__DiscountTier__c": {
        "rca_object": "PriceAdjustmentTier",
        "pass": 2,
        "fields": {
            "Id":                  {"target": "_source_id",                "required": True},
            "SBQQ__Schedule__c":   {"target": "PriceAdjustmentScheduleId", "required": True,
                                   "lookup": "PriceAdjustmentSchedule"},
            "SBQQ__LowerBound__c": {"target": "LowerBound",               "required": False},
            "SBQQ__UpperBound__c": {"target": "UpperBound",               "required": False},
            "SBQQ__Discount__c":   {"target": "AdjustmentValue",          "required": False},
            "SBQQ__Price__c":      {"target": "_fallback_AdjustmentValue", "required": False},
        },
        "static_fields": {"AdjustmentType": "DiscountPercent"},
    },

    # ── SBQQ__ProductFeature__c → ProductComponentGroup ─────────────────────
    # ParentProductId required at INSERT (not deferrable). Sequence default=1 avoids
    # REQUIRED_FIELD_MISSING on RCA orgs that treat Sequence as mandatory.
    "SBQQ__ProductFeature__c": {
        "rca_object": "ProductComponentGroup",
        "pass": 2,
        "fields": {
            "Id":             {"target": "_source_id",    "required": True},
            "Name":           {"target": "Name",           "required": True},
            "SBQQ__Product__c": {"target": "ParentProductId","required": True,
                               "lookup": "Product2"},
            "SBQQ__Number__c": {"target": "Sequence",      "required": False, "default": 1},
        },
    },

    # ── SBQQ__ProductOption__c → ProductRelatedComponent ─────────────────────
    "SBQQ__ProductOption__c": {
        "rca_object": "ProductRelatedComponent",
        "pass": 2,
        "fields": {
            "Id":                     {"target": "_source_id",              "required": True},
            "SBQQ__ConfiguredSKU__c": {"target": "ParentProductId",         "required": True,
                                      "lookup": "Product2"},
            "SBQQ__OptionalSKU__c":   {"target": "ChildProductId",          "required": True,
                                      "lookup": "Product2"},
            "SBQQ__Feature__c":       {"target": "ProductComponentGroupId", "required": False,
                                      "lookup": "ProductComponentGroup"},
            "SBQQ__Quantity__c":      {"target": "Quantity",                "required": False, "default": 1},
            "SBQQ__Selected__c":      {"target": "IsDefaultOption",         "required": False, "default": False},
            "SBQQ__Required__c":      {"target": "IsRequired",              "required": False, "default": False},
        },
    },

    # ── SBQQ__Cost__c → CostBookEntry ─────────────────────────────────────────
    "SBQQ__Cost__c": {
        "rca_object": "CostBookEntry",
        "pass": 2,
        "fields": {
            "Id":               {"target": "_source_id", "required": True},
            "SBQQ__Product__c": {"target": "Product2Id", "required": True, "lookup": "Product2"},
            "SBQQ__UnitCost__c":{"target": "UnitCost",   "required": False},
        },
        "static_fields": {"IsActive": True},
        "synthetic_lookups": {"CostBookId": ("CostBook", "COSTBOOK_DEFAULT")},
    },

    # ── SBQQ__QuoteLineGroup__c → QuoteLineGroup ─────────────────────────────
    "SBQQ__QuoteLineGroup__c": {
        "rca_object": "QuoteLineGroup",
        "pass": 2,
        "fields": {
            "Id":                   {"target": "_source_id", "required": True},
            "Name":                 {"target": "Name",        "required": True},
            "SBQQ__Quote__c":       {"target": "QuoteId",     "required": True, "lookup": "Quote"},
            "SBQQ__Number__c":      {"target": "GroupOrder",  "required": False},
            "SBQQ__Description__c": {"target": "Description", "required": False},
        },
    },

    # ── SBQQ__QuoteLine__c → QuoteLineItem ───────────────────────────────────
    # PricebookEntryId resolved via lookup_via_product_direct using SBQQ__Product__c,
    # guaranteeing it matches Quote.Pricebook2Id (both use the standard pricebook).
    "SBQQ__QuoteLine__c": {
        "rca_object": "QuoteLineItem",
        "pass": 2,
        "fields": {
            "Id":                        {"target": "_source_id",         "required": True},
            "SBQQ__Quote__c":            {"target": "QuoteId",            "required": True,
                                         "lookup": "Quote"},
            "SBQQ__Product__c":          {"target": "Product2Id",         "required": False,
                                         "lookup": "Product2"},
            # Standard PBE via product direct — no PBE chain needed
            "SBQQ__PricebookEntryId__c": {"target": "PricebookEntryId",   "required": False,
                                         "lookup": "PricebookEntry",
                                         "lookup_via_product_direct": "SBQQ__Product__c"},
            "SBQQ__Group__c":            {"target": "QuoteLineGroupId",   "required": False,
                                         "lookup": "QuoteLineGroup"},
            "SBQQ__Quantity__c":         {"target": "Quantity",           "required": False, "default": 1},
            "SBQQ__CustomerPrice__c":    {"target": "UnitPrice",          "required": False},
            "SBQQ__NetPrice__c":         {"target": "_fallback_UnitPrice", "required": False},
            "SBQQ__ListPrice__c":        {"target": "ListPrice",          "required": False},
            "SBQQ__Discount__c":         {"target": "Discount",           "required": False},
            "SBQQ__Number__c":           {"target": "SortOrder",          "required": False},
            "SBQQ__StartDate__c":        {"target": "StartDate",          "required": False},
            "SBQQ__EndDate__c":          {"target": "EndDate",            "required": False},
            "SBQQ__Description__c":      {"target": "Description",        "required": False},
            "SBQQ__BillingFrequency__c": {"target": "BillingFrequency",   "required": False,
                                         "transform": "billing_frequency"},
            "SBQQ__ChargeType__c":       {"target": "ChargeType",         "required": False,
                                         "transform": "charge_type"},
            "SBQQ__SubscriptionTerm__c": {"target": "SubscriptionTerm",   "required": False},
            "CurrencyIsoCode":           {"target": "CurrencyIsoCode",    "required": False},
        },
    },

    # ── OrderItem → OrderItem ─────────────────────────────────────────────────
    # PricebookEntryId resolved via Product2Id direct lookup — guaranteed to
    # use the standard PBE matching Order.Pricebook2Id.
    "OrderItem": {
        "rca_object": "OrderItem",
        "pass": 2,
        "fields": {
            "Id":               {"target": "_source_id",       "required": True},
            "OrderId":          {"target": "OrderId",          "required": True,
                                "lookup": "Order"},
            # Standard PBE resolved from Product2Id on this same record
            "PricebookEntryId": {"target": "PricebookEntryId", "required": False,
                                "lookup": "PricebookEntry",
                                "lookup_via_product_direct": "Product2Id"},
            "Product2Id":       {"target": "Product2Id",       "required": False,
                                "lookup": "Product2"},
            "Quantity":         {"target": "Quantity",         "required": True, "default": 1},
            "UnitPrice":        {"target": "UnitPrice",        "required": True, "default": 0},
            # ListPrice intentionally OMITTED — Salesforce auto-populates it
            # from PricebookEntry.UnitPrice. Sending any value risks
            # FIELD_INTEGRITY_EXCEPTION: "must equal related PricebookEntry".
            "ServiceDate":      {"target": "ServiceDate",      "required": False},
            "EndDate":          {"target": "EndDate",          "required": False},
            "Description":      {"target": "Description",      "required": False},
        },
    },

    # ── PricebookEntry → PricebookEntry ───────────────────────────────────────
    "PricebookEntry": {
        "rca_object": "PricebookEntry",
        "pass": 2,
        "fields": {
            "Id":               {"target": "_source_id",      "required": True},
            "Pricebook2Id":     {"target": "Pricebook2Id",    "required": False,
                                "lookup": "Pricebook2"},
            "Product2Id":       {"target": "Product2Id",      "required": False,
                                "lookup": "Product2"},
            "UnitPrice":        {"target": "UnitPrice",       "required": False, "default": 0},
            "IsActive":         {"target": "IsActive",        "required": False, "default": True},
            "UseStandardPrice": {"target": "UseStandardPrice","required": False, "default": False},
            "CurrencyIsoCode":  {"target": "CurrencyIsoCode", "required": False},
        },
    },
}
