"""
Advanced ID Resolution Engine
==============================
Cross-object relationship resolver with three strategies:

  1. Eager resolution   — ID resolved immediately during transform (standard case)
  2. Deferred patching  — ID not yet available; stored as placeholder, patched post-load
  3. Post-load repair   — After all objects loaded, sweep for any remaining placeholders

Integrates with IDMapper for source→target ID tracking.
Persists deferred patches to data/deferred_patches.json for resume support.
"""
import json, logging, os
from typing import Dict, List, Optional, Tuple, Any
from utils.id_mapper import IDMapper

logger = logging.getLogger(__name__)

DEFERRED_PLACEHOLDER_PREFIX = "__DEFERRED__"
PATCH_FILE = "data/deferred_patches.json"


class IDResolver:
    """
    Resolves CPQ source IDs to RCA target IDs.

    Usage:
        resolver = IDResolver(id_mapper)

        # During transform:
        target_id = resolver.resolve("Product2", source_id)
        # Returns None if not yet mapped — caller should defer or skip

        # After Pass 1 insert (with new target IDs):
        resolver.register_batch("Product2", [(src_id, tgt_id), ...])

        # Post-load repair:
        resolver.repair_deferred(target_conn)
    """

    def __init__(self, id_mapper: IDMapper, data_dir: str = "data"):
        self.m             = id_mapper
        self.data_dir      = data_dir
        self._patch_file   = os.path.join(data_dir, "deferred_patches.json")
        self._deferred: List[Dict] = []   # [{sobject, record_id, field, source_id}]
        self._load_deferred()

    def resolve(self, sobject: str, source_id: Optional[str],
                default: Any = None) -> Optional[str]:
        """
        Attempt to resolve source_id to its target ID.
        Returns target ID if mapped, else default (typically None).
        """
        if not source_id:
            return default
        return self.m.get(sobject, source_id) or default

    def resolve_required(self, sobject: str, source_id: Optional[str],
                          record_context: str = "") -> Optional[str]:
        """
        Resolve a required lookup field.
        Logs a warning if unmapped but does NOT raise — caller decides to skip.
        """
        if not source_id:
            logger.debug(f"  [resolver] {sobject} lookup: source_id is None {record_context}")
            return None
        result = self.m.get(sobject, source_id)
        if not result:
            logger.debug(
                f"  [resolver] {sobject} {source_id[:15]}... not yet mapped {record_context}")
        return result

    def register(self, sobject: str, source_id: str, target_id: str):
        """Register a single ID mapping."""
        self.m.register(sobject, source_id, target_id)

    def register_batch(self, sobject: str, pairs: List[Tuple[str, str]]):
        """Register multiple (source_id, target_id) pairs at once."""
        for src, tgt in pairs:
            if src and tgt:
                self.m.register(sobject, src, tgt)
        if pairs:
            self.m._save()
            logger.info(f"  [resolver] Registered {len(pairs)} {sobject} ID mappings")

    def defer_patch(self, sobject: str, record_id: str,
                    field: str, source_id: str):
        """
        Record that field on record_id needs to be patched with
        the target ID of source_id (which isn't mapped yet).
        """
        entry = {
            "sobject":    sobject,
            "record_id":  record_id,
            "field":      field,
            "source_id":  source_id,
            "resolved":   False,
        }
        self._deferred.append(entry)
        self._save_deferred()
        logger.debug(
            f"  [resolver] Deferred: {sobject}.{field} "
            f"on {record_id[:12]} → lookup {source_id[:12]}")

    def pending_patches(self) -> int:
        """Return count of unresolved deferred patches."""
        return sum(1 for p in self._deferred if not p.get("resolved"))

    def repair_deferred(self, target_conn) -> Dict[str, int]:
        """
        Post-load repair phase.
        For each deferred patch:
          1. Look up target ID from mapper
          2. If found → PATCH the record via REST API
          3. Mark resolved

        Returns {"patched": N, "still_pending": M}
        """
        pending = [p for p in self._deferred if not p.get("resolved")]
        if not pending:
            logger.info("  [resolver] No deferred patches to repair")
            return {"patched": 0, "still_pending": 0}

        logger.info(f"  [resolver] Repairing {len(pending)} deferred patches...")
        patched = 0
        still_pending = 0

        for patch in pending:
            sobject   = patch["sobject"]
            record_id = patch["record_id"]
            field     = patch["field"]
            source_id = patch["source_id"]

            target_id = self.m.get(sobject, source_id)
            if not target_id:
                logger.warning(
                    f"  [resolver] Cannot repair: {sobject} {source_id[:15]} still unmapped")
                still_pending += 1
                continue

            # PATCH the record
            try:
                resp = target_conn.patch_record(sobject, record_id, {field: target_id})
                if resp:
                    patch["resolved"] = True
                    patched += 1
                    logger.debug(
                        f"  [resolver] Patched {sobject} {record_id[:12]}.{field} → {target_id[:12]}")
                else:
                    still_pending += 1
            except Exception as e:
                logger.error(f"  [resolver] Patch failed for {sobject} {record_id}: {e}")
                still_pending += 1

        self._save_deferred()
        logger.info(
            f"  [resolver] Repair complete: {patched} patched, {still_pending} still pending")
        return {"patched": patched, "still_pending": still_pending}

    def _load_deferred(self):
        """Load persisted deferred patches from disk (for resume support)."""
        if os.path.exists(self._patch_file):
            try:
                with open(self._patch_file) as f:
                    self._deferred = json.load(f)
                pending = self.pending_patches()
                if pending:
                    logger.info(
                        f"  [resolver] Loaded {pending} pending patches from {self._patch_file}")
            except Exception as e:
                logger.warning(f"  [resolver] Could not load deferred patches: {e}")
                self._deferred = []
        else:
            self._deferred = []

    def _save_deferred(self):
        """Persist deferred patches to disk."""
        os.makedirs(self.data_dir, exist_ok=True)
        try:
            with open(self._patch_file, "w") as f:
                json.dump(self._deferred, f, indent=2)
        except Exception as e:
            logger.warning(f"  [resolver] Could not save deferred patches: {e}")

    def summary(self) -> Dict:
        return {
            "total_deferred":    len(self._deferred),
            "resolved":          sum(1 for p in self._deferred if p.get("resolved")),
            "still_pending":     self.pending_patches(),
        }
