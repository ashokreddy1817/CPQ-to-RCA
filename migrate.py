"""
CPQ → RCA Migration Orchestrator  |  v3 — Full Engine Edition
==============================================================
Wires together all engine components:
  - DependencyGraph   (dynamic load order)
  - CANONICAL_MAP     (configurable field mapping)
  - BulkAPIEngine     (robust insert with error classification)
  - IDResolver        (cross-object resolution + deferred patching)
  - CPQExtractor      (delta mode, schema-safe)
  - CPQtoRCATransformer (canonical-driven, resume-aware)
  - RCALoader         (graph-ordered, post-load repair)
  - MigrationLogger   (structured session logs)

New CLI flags:
  --delta-since YYYY-MM-DDTHH:MM:SSZ   incremental migration
  --resume                              skip already-migrated records
  --repair-deferred                     patch deferred relationships only
  --list-objects                        show schema and exit
  --skip-objects OBJ1 OBJ2             manually exclude objects
"""
import argparse, json, logging, os, subprocess, sys, yaml
from datetime import datetime

from engine.connection import SalesforceAuthManager, OrgConnection
from engine.extractor import CPQExtractor
from engine.health_checker import CPQHealthChecker
from engine.transformer import CPQtoRCATransformer
from engine.loader import RCALoader
from engine.dependency_graph import DependencyGraph
from engine.id_resolver import IDResolver
from engine.session_logger import MigrationLogger
from engine.mapping import OBJECT_DEPENDENCIES

# Legacy id_mapper shim (IDMapper still used by IDResolver internally)
from utils.id_mapper import IDMapper


# ── Config ────────────────────────────────────────────────────────────────────

def load_config(path: str = "config/config.yaml") -> dict:
    if not os.path.exists(path):
        print(f"Config not found: {path}")
        sys.exit(1)
    with open(path) as f:
        config = yaml.safe_load(f)
    m = config.setdefault("migration", {})
    m.setdefault("batch_size",   200)
    m.setdefault("api_version",  "59.0")
    m.setdefault("dry_run",      False)
    m.setdefault("scope", [
        "products_and_pricing",
        "quotes_and_quote_lines",
        "orders_and_order_items",
        "subscriptions_and_assets",
    ])
    return config


# ── Pre-flight ────────────────────────────────────────────────────────────────

def preflight_schema(target_conn: OrgConnection,
                     extractor: CPQExtractor,
                     skip_objects: list) -> dict:
    """
    Detect which RCA objects are available in the target org.
    Returns {object_name: bool}.
    """
    logger = logging.getLogger("migrator.preflight")
    logger.info("\n── Pre-flight: RCA object availability ──")
    target_objects = extractor._detect_rca_objects(target_conn)

    # Apply manual skip overrides
    for obj in (skip_objects or []):
        target_objects[obj] = False
        logger.info(f"  [CLI] Manually skipping: {obj}")

    available = [k for k, v in target_objects.items() if v]
    missing   = [k for k, v in target_objects.items() if not v]
    logger.info(f"  Available ({len(available)}): {', '.join(available)}")
    if missing:
        logger.info(f"  Skipping ({len(missing)}): {', '.join(missing)}")
    return target_objects


# ── Main ──────────────────────────────────────────────────────────────────────

def run_migration(args):
    # SF CLI check
    r = subprocess.run("sf --version", shell=True, capture_output=True)
    if r.returncode != 0:
        print("Install SF CLI: https://developer.salesforce.com/tools/salesforcecli")
        sys.exit(1)

    config     = load_config()
    session_id = datetime.now().strftime("%Y%m%d_%H%M%S")

    if args.dry_run:
        config["migration"]["dry_run"] = True
    if getattr(args, 'resume', False):
        config["migration"]["resume"] = True

    delta_since = getattr(args, "delta_since", None)
    resume      = getattr(args, "resume",      False)

    # Session logger (also configures root logging handlers)
    mig_logger = MigrationLogger(
        session_id = session_id,
        log_dir    = config.get("logging", {}).get("log_dir", "logs"),
        level      = config.get("logging", {}).get("level",   "INFO"),
    )
    logger = logging.getLogger("migrator.main")
    logger.info("=" * 70)
    logger.info("CPQ → RCA MIGRATION  |  v3 Full Engine")
    logger.info(f"Session  : {session_id}")
    logger.info(f"Dry Run  : {config['migration']['dry_run']}")
    logger.info(f"Delta    : {delta_since or 'off (full extract)'}")
    logger.info(f"Resume   : {resume}")
    logger.info("=" * 70)

    # ID infrastructure
    id_mapper   = IDMapper(session_id=session_id, data_dir="data")
    id_resolver = IDResolver(id_mapper, data_dir="data")

    auth_manager = SalesforceAuthManager(config)
    scope        = config["migration"]["scope"]

    # ── CLI shortcuts ─────────────────────────────────────────────────────
    if args.authorize:
        auth_manager.authorize_orgs()
        return

    if args.verify_connections:
        src, tgt = auth_manager.verify_connections()
        logger.info(f"Source: {src.instance_url}")
        logger.info(f"Target: {tgt.instance_url}  ✓")
        return

    # ── Connect ───────────────────────────────────────────────────────────
    logger.info("\nConnecting to SOURCE org (CPQ)...")
    try:
        source_conn = auth_manager.connect_source()
    except RuntimeError:
        auth_manager.authorize_orgs()
        source_conn = auth_manager.connect_source()

    logger.info("\nConnecting to TARGET org (RCA)...")
    try:
        target_conn = auth_manager.connect_target()
    except RuntimeError:
        subprocess.run(
            f"sf org login web --alias {auth_manager.TARGET_ALIAS}", shell=True)
        target_conn = auth_manager.connect_target()

    # Build extractor (needed for RCA schema detection even in load-only mode)
    extractor = CPQExtractor(
        source_conn = source_conn,
        data_dir    = "data/raw",
        scope       = scope,
        delta_since = delta_since,
    )

    # ── --list-objects ────────────────────────────────────────────────────
    if args.list_objects:
        logger.info("\n── SOURCE org CPQ objects ──")
        for obj in ["Product2", "Pricebook2", "PricebookEntry",
                    "SBQQ__Quote__c", "SBQQ__QuoteLine__c", "SBQQ__QuoteLineGroup__c",
                    "SBQQ__DiscountSchedule__c", "SBQQ__ProductFeature__c",
                    "Order", "OrderItem", "Asset"]:
            exists = source_conn.object_exists(obj)
            logger.info(f"  {'✓' if exists else '✗'} {obj}")
        logger.info("\n── TARGET org RCA objects ──")
        rca_objs = extractor._detect_rca_objects(target_conn)
        for obj, exists in rca_objs.items():
            logger.info(f"  {'✓' if exists else '✗'} {obj}")
        logger.info("\n── Dependency Graph ──")
        available = {o for o, e in rca_objs.items() if e}
        graph = DependencyGraph(OBJECT_DEPENDENCIES, available)
        logger.info(graph.describe())
        return

    # ── --repair-deferred: post-load relationship repair only ─────────────
    if args.repair_deferred:
        logger.info(f"\nRepairing {id_resolver.pending_patches()} deferred patches...")
        result = id_resolver.repair_deferred(target_conn)
        logger.info(f"Result: {result}")
        return

    # -- --health-check: pre-migration orphan analysis ------------------
    if getattr(args, 'health_check', False):
        checker = CPQHealthChecker(source_conn, session_id=session_id)
        summary = checker.run_all()
        if summary.get('fails', 0) > 0 and not getattr(args, 'force', False):
            logger.error(
                f"  {summary['fails']} FAIL checks. Fix issues before migrating, "
                f"or use --force to continue anyway.")
            return
        if not getattr(args, 'force', False):
            logger.info("  Health check complete — exiting (use --force to continue).")
            return

    # ── Pre-flight ────────────────────────────────────────────────────────
    target_objects = preflight_schema(
        target_conn, extractor, getattr(args, "skip_objects", []))

    # ── EXTRACT ───────────────────────────────────────────────────────────
    if args.phase in (None, "extract", "all"):
        extracted = extractor.extract_all()
    else:
        logger.info("Loading extracted data from data/raw/...")
        extracted = _load_json_dir("data/raw")

    if args.phase == "extract":
        logger.info("Extract-only — done.")
        return

    # ── TRANSFORM ─────────────────────────────────────────────────────────
    transformer = CPQtoRCATransformer(
        id_resolver    = id_resolver,
        data_dir       = "data/transformed",
        target_conn    = target_conn,
        target_objects = target_objects,
        delta_since    = delta_since,
        resume         = resume,
    )

    if args.phase in (None, "transform", "all"):
        transformed = transformer.transform_all(extracted)
    else:
        logger.info("Loading transformed data from data/transformed/...")
        transformed = _load_json_dir("data/transformed")

    if args.phase == "transform":
        logger.info("Transform-only — done.")
        return

    # ── LOAD ──────────────────────────────────────────────────────────────
    if args.phase in (None, "load", "all"):
        loader = RCALoader(
            target_conn      = target_conn,
            id_resolver      = id_resolver,
            migration_logger = mig_logger,
            config           = config,
            transformer      = transformer,
            extracted        = extracted,
            session_id       = session_id,
        )

        if args.retry_failures:
            objects_to_retry = getattr(args, "retry_object", []) or []
            if not objects_to_retry:
                logger.error("--retry-failures requires --retry-object <ObjectName>")
                sys.exit(1)
            for obj in objects_to_retry:
                logger.info(f"\nRetrying {obj}...")
                loader.retry_failures(obj)
        else:
            loader.load_all(transformed)

    # ── Summary ───────────────────────────────────────────────────────────
    mig_logger.print_summary()

    logger.info("\nID Resolver summary:")
    for k, v in id_resolver.summary().items():
        logger.info(f"  {k}: {v}")

    logger.info("\nID Mapper summary:")
    for obj, count in id_mapper.summary().items():
        logger.info(f"  {obj:<35} {count} mappings")


# ── Utilities ─────────────────────────────────────────────────────────────────

def _load_json_dir(directory: str) -> dict:
    """Load all *.json files from a directory into a dict keyed by filename stem."""
    result = {}
    if os.path.isdir(directory):
        for fn in sorted(os.listdir(directory)):
            if fn.endswith(".json"):
                with open(os.path.join(directory, fn)) as f:
                    result[fn.replace(".json", "")] = json.load(f)
    logging.getLogger("migrator.main").info(
        f"  Loaded {len(result)} datasets from {directory}")
    return result


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    print("\n==== CPQ → RCA MIGRATION  |  v3 Full Engine ====\n")

    p = argparse.ArgumentParser(description="Migrate Salesforce CPQ → Revenue Cloud (RCA)")

    p.add_argument("--phase",
                   choices=["extract", "transform", "load", "all"],
                   help="Run only this phase (default: all)")
    p.add_argument("--dry-run",
                   action="store_true",
                   help="Simulate migration — no records inserted")
    p.add_argument("--authorize",
                   action="store_true",
                   help="Authorize both orgs via browser and exit")
    p.add_argument("--verify-connections",
                   action="store_true",
                   help="Test both org connections and exit")
    p.add_argument("--list-objects",
                   action="store_true",
                   help="Show available objects + dependency graph and exit")
    p.add_argument("--delta-since",
                   metavar="YYYY-MM-DDTHH:MM:SSZ",
                   help="Extract only records modified after this date (incremental)")
    p.add_argument("--resume",
                   action="store_true",
                   help="Skip records already present in id_map (safe restart)")
    p.add_argument("--repair-deferred",
                   action="store_true",
                   help="Run post-load deferred relationship repair only")
    p.add_argument("--skip-objects",
                   nargs="+",
                   metavar="OBJECT",
                   help="Manually exclude these RCA objects from this run")
    p.add_argument("--retry-failures",
                   action="store_true",
                   help="Retry failed records from previous run")
    p.add_argument("--retry-object",
                   nargs="+",
                   metavar="OBJECT",
                   help="Objects to retry (with --retry-failures)")

    p.add_argument("--health-check",
                   action="store_true",
                   help="Run pre-migration CPQ health check (orphan detection) and exit")
    p.add_argument("--force",
                   action="store_true",
                   help="Continue migration even if health check finds FAIL issues")

    args = p.parse_args()

    try:
        run_migration(args)
    except KeyboardInterrupt:
        print("\nAborted.")
        sys.exit(0)
    except Exception as e:
        logging.getLogger("migrator").error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
