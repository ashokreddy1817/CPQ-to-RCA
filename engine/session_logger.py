"""
Structured Session Logger
=========================
Writes structured logs to:
  logs/session_YYYYMMDD_HHMMSS.log   — full human-readable log
  data/failed/<Object>_<session>_failed.json
  data/success/<Object>_<session>_success.json

Tracks per-object stats for final summary table.
"""
import json, logging, os
from datetime import datetime
from typing import Dict, List, Optional


class MigrationLogger:
    """
    Structured logger that captures per-object migration stats
    and writes a session summary at the end.
    """

    def __init__(self, session_id: str, log_dir: str = "logs", level: str = "INFO"):
        self.session_id = session_id
        self.log_dir    = log_dir
        self.records: Dict[str, Dict] = {}   # per-object stats
        self._start     = datetime.now()

        os.makedirs(log_dir, exist_ok=True)

        # File handler — structured log per session
        log_path = os.path.join(log_dir, f"session_{session_id}.log")
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setLevel(getattr(logging, level.upper(), logging.INFO))
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"))

        # Console handler
        ch = logging.StreamHandler()
        ch.setLevel(getattr(logging, level.upper(), logging.INFO))
        ch.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)-8s] %(message)s",
            datefmt="%H:%M:%S"))

        root = logging.getLogger()
        root.setLevel(logging.DEBUG)   # capture everything; handlers filter
        # Avoid duplicate handlers on re-import
        if not any(isinstance(h, logging.FileHandler) and h.baseFilename == log_path
                   for h in root.handlers):
            root.addHandler(fh)
        if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
                   for h in root.handlers):
            root.addHandler(ch)

        self._logger = logging.getLogger("migrator.session")
        self._logger.info(f"Session {session_id} started — log: {log_path}")

    def record(self, sobject: str, total: int, success: int, failed: int,
               errors: Optional[List[str]] = None,
               error_breakdown: Optional[Dict] = None):
        """Record migration outcome for one object."""
        self.records[sobject] = {
            "total":           total,
            "success":         success,
            "failed":          failed,
            "success_pct":     round(success / total * 100, 1) if total else 0,
            "errors":          (errors or [])[:10],
            "error_breakdown": error_breakdown or {},
            "timestamp":       datetime.now().isoformat(),
        }

    def print_summary(self):
        """Print a formatted migration summary table to log."""
        elapsed = (datetime.now() - self._start).seconds
        total_rec = sum(v["total"]   for v in self.records.values())
        total_ok  = sum(v["success"] for v in self.records.values())
        total_err = sum(v["failed"]  for v in self.records.values())

        self._logger.info("")
        self._logger.info("=" * 75)
        self._logger.info(f"  MIGRATION SUMMARY  —  Session: {self.session_id}")
        self._logger.info(f"  Elapsed: {elapsed}s  |  "
                          f"Total: {total_rec}  ✓ {total_ok}  ✗ {total_err}")
        self._logger.info("=" * 75)
        self._logger.info(
            f"  {'Object':<35} {'Total':>7} {'Success':>8} {'Failed':>7} {'%OK':>6}")
        self._logger.info("  " + "-" * 65)

        for obj, stats in self.records.items():
            pct = f"{stats['success_pct']:.0f}%"
            ok  = "✓" if stats["failed"] == 0 else "⚠" if stats["success"] else "✗"
            self._logger.info(
                f"  {ok} {obj:<33} {stats['total']:>7} "
                f"{stats['success']:>8} {stats['failed']:>7} {pct:>6}")

            # Show error breakdown if any
            if stats.get("error_breakdown"):
                for cls, items in stats["error_breakdown"].items():
                    self._logger.info(f"      └─ {cls}: {len(items)}")

        self._logger.info("=" * 75)

        # Write machine-readable summary
        summary_path = os.path.join(self.log_dir, f"summary_{self.session_id}.json")
        with open(summary_path, "w") as f:
            json.dump({
                "session_id": self.session_id,
                "started":    self._start.isoformat(),
                "elapsed_s":  elapsed,
                "totals":     {"total": total_rec, "success": total_ok, "failed": total_err},
                "objects":    self.records,
            }, f, indent=2)
        self._logger.info(f"  Summary → {summary_path}")
