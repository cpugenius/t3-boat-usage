"""Read Boat through its command line tool and work out what deserves a warning.

Read-only: it runs only `boat` commands that list things. Python 3.9+, standard library only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
from typing import Any

# Boat's `list` does not give a price. These are its dollars per hour as of December 2026.
HOURLY_RATES = {
    "small": 0.018,
    "default": 0.036,
    "medium": 0.036,
    "large": 0.072,
    "xlarge": 0.200,
}
DEFAULT_VM_HOUR_DOLLARS = 0.036
ACTIVE_STATES = {"init", "provisioning", "provisioned", "cloning", "ready", "idle", "running"}


def find_boat_binary() -> str | None:
    """Locate the boat command. A service gets a short PATH, so `install` passes on the place it found."""
    found = shutil.which(os.environ.get("T3_BOAT_BIN") or "boat") or shutil.which("boat")
    if found:
        return found
    home = os.path.expanduser("~")
    for candidate in (
        os.path.join(home, ".local", "bin", "boat"),
        os.path.join(home, ".ascii", "bin", "boat"),
        "/opt/homebrew/bin/boat",
        "/usr/local/bin/boat",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def parse_iso(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def run_boat_json(binary: str, args: list[str], timeout: int) -> tuple[Any | None, str | None]:
    """Run `boat --no-update <args> --json` and parse JSON output."""
    cmd = [binary, "--no-update", *args, "--json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout}s running {' '.join(args)}"
    except OSError as exc:
        return None, f"failed to run {binary}: {exc}"

    raw = (proc.stdout or "").strip()
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    msg = parsed.get("message") or parsed.get("error")
                    if isinstance(msg, dict):
                        msg = msg.get("message") or msg.get("code")
                    if msg:
                        return None, str(msg)
            except ValueError:
                pass
        return None, err or raw or f"boat {' '.join(args)} exited {proc.returncode}"

    if not raw:
        return {}, None
    try:
        return json.loads(raw), None
    except ValueError:
        # Handle JSONL by taking the last valid JSON object line.
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line), None
            except ValueError:
                continue
        return None, f"could not parse JSON from boat {' '.join(args)}"


def as_list(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in keys:
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def is_ci_sandbox(sandbox: dict[str, Any]) -> bool:
    name = str(sandbox.get("name") or "")
    if name.startswith("ci-"):
        return True
    if sandbox.get("ci") is True:
        return True
    labels = sandbox.get("labels")
    if isinstance(labels, dict):
        ci_label = labels.get("ci")
        if ci_label is True or (isinstance(ci_label, str) and ci_label.lower() in ("true", "1", "github")):
            return True
    return False


def wake_time(sandbox: dict[str, Any]) -> dt.datetime | None:
    """Return current wake start when reported; never fall back to createdAt."""
    for field in ("awakeSince", "startedAt", "hydratedAt"):
        ts = parse_iso(sandbox.get(field))
        if ts is not None:
            return ts
    return None


def evaluate(
    *,
    sandboxes_raw: Any,
    limits_raw: Any,
    ci_raw: Any | None = None,
    now: dt.datetime | None = None,
    max_hours: float = 2.0,
    warn_credit: float = 5.0,
) -> dict[str, Any]:
    """Turn `boat list`, `boat limits`, and `boat ci` output into running VMs, credit, and warnings."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)

    warnings: list[str] = []

    # --- 1. Running sandboxes ---
    sandboxes = as_list(sandboxes_raw, "sandboxes", "items", "data")
    running_items: list[dict[str, Any]] = []
    for sb in sandboxes:
        state = str(sb.get("state") or "unknown").lower()
        if state not in ACTIVE_STATES and state != "error":
            continue
        sb_id = str(sb.get("id") or "unknown")
        name = str(sb.get("name") or sb_id)
        size = str(sb.get("type") or sb.get("machineClass") or "default").lower()
        rate = HOURLY_RATES.get(size, DEFAULT_VM_HOUR_DOLLARS)
        ci_box = is_ci_sandbox(sb)
        health = str(sb.get("health") or "ok").lower()
        awake_at = wake_time(sb)
        uptime_hours = round((now - awake_at).total_seconds() / 3600.0, 2) if awake_at else None
        archive_after = parse_iso(sb.get("archiveAfter") or sb.get("autoStopAt"))
        auto_stop_in_hours = round((archive_after - now).total_seconds() / 3600.0, 2) if archive_after else None

        item = {
            "id": sb_id,
            "name": name,
            "state": state,
            "type": size,
            "hourlyRate": rate,
            "isCi": ci_box,
        }
        running_items.append(item)

        if state == "error":
            err_msg = sb.get("error") or "unknown error"
            warnings.append(f"sandbox {sb_id} ({name}) is in error state: {err_msg}")
            continue
        if health == "degraded":
            reason = sb.get("healthReason") or sb.get("healthCode") or "degraded"
            warnings.append(f"sandbox {sb_id} ({name}) is degraded: {reason}")
        if not ci_box:
            if archive_after is None:
                uptime_str = f"{uptime_hours:.1f}h" if uptime_hours is not None else "unknown uptime"
                warnings.append(
                    f"running sandbox {sb_id} ({name}, {size}, ${rate:.3f}/h) has auto-stop disabled ({uptime_str})"
                )
            elif uptime_hours is not None and uptime_hours >= max_hours:
                warnings.append(
                    f"running sandbox {sb_id} ({name}, {size}, ${rate:.3f}/h) has been up {uptime_hours:.1f}h "
                    f"(auto-stop in {max(auto_stop_in_hours or 0.0, 0.0):.1f}h)"
                )

    # --- 2. Credit, wallet, and plan limits ---
    credit: dict[str, Any] = {}
    if isinstance(limits_raw, dict):
        overage = limits_raw.get("overagePrices") if isinstance(limits_raw.get("overagePrices"), dict) else {}
        vm_hour_dollars = num(overage.get("vmHourDollars")) or DEFAULT_VM_HOUR_DOLLARS

        plan_inc = limits_raw.get("planIncluded") if isinstance(limits_raw.get("planIncluded"), dict) else {}
        vm_hours_rem = num(plan_inc.get("vmHoursRemaining"))
        included_dollars_rem = round(vm_hours_rem * vm_hour_dollars, 2) if vm_hours_rem is not None else None

        wallet = limits_raw.get("wallet") if isinstance(limits_raw.get("wallet"), dict) else {}
        wallet_dollars = num(wallet.get("balanceDollars"))

        can_start = limits_raw.get("canStart")
        billing_status = str(limits_raw.get("billingStatus") or "").lower()
        sub_status = str(limits_raw.get("subscriptionStatus") or "").lower()
        past_due = (
            limits_raw.get("pastDue") is True
            or billing_status == "past_due"
            or sub_status == "past_due"
        )

        credit = {
            "includedDollarsRemaining": included_dollars_rem,
            "walletDollars": round(wallet_dollars, 2) if wallet_dollars is not None else None,
        }

        if past_due:
            warnings.append("Boat billing payment is past due")
        if can_start is False:
            warnings.append("Boat reports canStart=false (plan inactive, limit hit, or out of credit)")
        if wallet_dollars is not None and wallet_dollars < 0:
            warnings.append(f"Boat wallet balance is negative (${wallet_dollars:.2f})")
        elif included_dollars_rem is not None and included_dollars_rem + (wallet_dollars or 0.0) < warn_credit:
            warnings.append(
                f"Boat remaining credit is low: ${included_dollars_rem + (wallet_dollars or 0.0):.2f} "
                f"(plan ${included_dollars_rem:.2f} + wallet ${wallet_dollars or 0.0:.2f})"
            )

    # --- 3. CI jobs ---
    if isinstance(ci_raw, dict):
        seen_problem_repos: set[tuple[str, str]] = set()
        for job in as_list(ci_raw, "jobs"):
            state = str(job.get("state") or "").lower()
            if state not in ("refused", "paused"):  # a job that ran and failed is only counted, in the 7-day line
                continue
            repo = str(job.get("repo") or "unknown")
            job_name = str(job.get("jobName") or job.get("id") or "job")
            err = str(job.get("error") or state)
            # Only flag recent problems (within 24h) or undated entries.
            queued_at = parse_iso(job.get("queuedAt") or job.get("finishedAt"))
            if queued_at is not None and (now - queued_at).total_seconds() > 86400:
                continue
            dedup_key = (repo, f"{state}:{err}")
            if dedup_key in seen_problem_repos:
                continue
            seen_problem_repos.add(dedup_key)
            warnings.append(f"Boat CI job {state} in {repo} ({job_name}): {err}")

    return {
        "runningSandboxes": running_items,
        "credit": credit,
        "warnings": warnings,
    }
