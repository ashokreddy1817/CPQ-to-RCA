"""
ID Mapping Engine
=================
Tracks CPQ (source) Salesforce IDs → RCA (target) Salesforce IDs.

Critical: every child record must reference the NEW target ID, not the
old source ID. This class persists all mappings to disk so migrations
can be safely resumed after interruption.
"""
import json, logging, os
from typing import Optional, Dict, List

logger = logging.getLogger(__name__)


class IDMapper:
    """
    Tracks source_id → target_id mappings across all objects.

    Example:
        CPQ Product ID:   01t5e000003XXXXX  →  RCA Product2 ID: 01t5e000004YYYYY
        CPQ Pricebook ID: 01s5e000001AAAAA  →  RCA Pricebook2 ID: 01s5e000002BBBBB
    """

    def __init__(self, session_id: str, data_dir: str = "data"):
        self.session_id = session_id
        self.data_dir   = data_dir
        self._map: Dict[str, Dict[str, str]] = {}
        self._file = os.path.join(data_dir, "id_map.json")   # shared across sessions
        self._load()

    def register(self, obj_type: str, source_id: str, target_id: str):
        """Register a source → target ID mapping."""
        self._map.setdefault(obj_type, {})[source_id] = target_id

    def register_bulk(self, obj_type: str, source_ids: List[str],
                      results: List[Dict]):
        """Register IDs from bulk insert results."""
        for i, result in enumerate(results):
            target_id = result.get("sf__Id") or result.get("id")
            source_id = source_ids[i] if i < len(source_ids) else None
            if source_id and target_id:
                self.register(obj_type, source_id, target_id)
        self._save()
        logger.info(f"  Registered {len(results)} {obj_type} ID mappings")

    def resolve(self, obj_type: str, source_id: str,
                field: str = "") -> Optional[str]:
        """Get target ID for a source ID. Warns if not found."""
        if not source_id:
            return None
        target = self._map.get(obj_type, {}).get(source_id)
        if not target:
            logger.warning(
                f"  Unresolved {obj_type} ID: {source_id}"
                + (f" [{field}]" if field else ""))
        return target

    def get(self, obj_type: str, source_id: str) -> Optional[str]:
        """Silent get — no warning if not found."""
        return self._map.get(obj_type, {}).get(source_id)

    def summary(self) -> Dict[str, int]:
        """Return count of mapped IDs per object type."""
        return {k: len(v) for k, v in self._map.items()}

    def _save(self):
        """Persist map to disk for resumability."""
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self._file, "w") as f:
            json.dump(self._map, f, indent=2)

    def _load(self):
        """Load existing map from disk if resuming a migration."""
        if os.path.exists(self._file):
            try:
                with open(self._file) as f:
                    self._map = json.load(f)
                total = sum(len(v) for v in self._map.values())
                if total:
                    logger.info(f"Resumed ID map: {total} existing mappings loaded")
            except Exception as e:
                logger.warning(f"Could not load ID map: {e}")
                self._map = {}
