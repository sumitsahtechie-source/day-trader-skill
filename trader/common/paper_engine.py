
import fcntl
import json
import math
import os
import tempfile
from pathlib import Path
from datetime import datetime, timezone


class PaperExecutionError(Exception):
    pass


def execute(config_path, ledger_path, order, *,
            risk_passed_today, explicit_yes, allow_once):

    # Strict approval gates
    if not all(x is True for x in (
        risk_passed_today, explicit_yes, allow_once
    )):
        raise PaperExecutionError("All three approval gates must be True")

    # Validate order structure
    if not isinstance(order, dict):
        raise PaperExecutionError("Order must be a dictionary")

    approval_id = str(order.get("approval_id", "")).strip()
    symbol = str(order.get("symbol", "")).strip().upper()
    side = str(order.get("side", "")).strip().lower()

    raw_qty = order.get("qty")

    if isinstance(raw_qty, bool):
        raise PaperExecutionError("Boolean quantity is invalid")

    try:
        qty = float(raw_qty)
    except (TypeError, ValueError, OverflowError):
        raise PaperExecutionError("Invalid quantity")

    if not math.isfinite(qty) or qty <= 0:
        raise PaperExecutionError("Quantity must be finite and positive")

    if not approval_id or not symbol:
        raise PaperExecutionError("Approval ID and symbol required")

    if side not in ("buy", "sell"):
        raise PaperExecutionError("Invalid order side")

    # Validate configuration
    try:
        cfg = json.loads(Path(config_path).read_text())
    except (OSError, ValueError) as exc:
        raise PaperExecutionError("Cannot read valid configuration") from exc

    if not isinstance(cfg, dict):
        raise PaperExecutionError("Invalid configuration structure")

    if cfg.get("paper") is not True:
        raise PaperExecutionError("Paper mode is mandatory")

    if cfg.get("live_enabled") is not False:
        raise PaperExecutionError("Live execution must remain disabled")

    for key in ("market", "broker", "currency"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            raise PaperExecutionError("Missing configuration: " + key)

    path = Path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Separate lock file serializes ledger read-check-write operations.
    lock_path = path.with_suffix(path.suffix + ".lock")

    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)

        temp_name = None

        try:
            if path.exists():
                try:
                    ledger = json.loads(path.read_text())
                except (OSError, ValueError) as exc:
                    raise PaperExecutionError("Ledger is corrupted") from exc
            else:
                ledger = {"orders": []}

            if not isinstance(ledger, dict):
                raise PaperExecutionError("Invalid ledger structure")

            orders = ledger.get("orders")

            if not isinstance(orders, list):
                raise PaperExecutionError("Invalid ledger orders")

            if any(
                not isinstance(item, dict)
                for item in orders
            ):
                raise PaperExecutionError("Invalid existing order record")

            if any(
                item.get("approval_id") == approval_id
                for item in orders
            ):
                raise PaperExecutionError("Approval already consumed")

            record = {
                "approval_id": approval_id,
                "market": cfg["market"],
                "broker": cfg["broker"],
                "currency": cfg["currency"],
                "symbol": symbol,
                "side": side,
                "qty": qty,
                "status": "SIMULATED",
                "paper": True,
                "created_at": datetime.now(timezone.utc).isoformat()
            }

            ledger["orders"].append(record)

            fd, temp_name = tempfile.mkstemp(
                prefix=path.name + ".",
                suffix=".tmp",
                dir=str(path.parent)
            )

            with os.fdopen(fd, "w") as temp:
                json.dump(ledger, temp, indent=2, allow_nan=False)
                temp.write("\n")
                temp.flush()
                os.fsync(temp.fileno())

            os.replace(temp_name, path)
            temp_name = None

            return record

        except PaperExecutionError:
            raise
        except (OSError, ValueError, TypeError) as exc:
            raise PaperExecutionError("Paper ledger operation failed") from exc
        finally:
            if temp_name and os.path.exists(temp_name):
                os.unlink(temp_name)

            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
