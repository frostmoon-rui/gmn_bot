"""General-purpose tool execution, failure classification, reliable delivery state machine and recovery.

Implements WISH-004 (tool_recovery) and P1-2 reliable delivery semantics:
  - ToolCapability & ToolRegistry
  - TaskStep, StepCheckpoint & TaskPlanner
  - DeliveryState (pending/sending/confirmed/failed/unknown), DeliveryJournal & IdempotentDeliveryGuard
  - ExecutionContext (time/cost/attempt budgets, loop detection, checkpointing, delivery state map)
  - FailureClass & FailureClassifier (16 classes including DELIVERY_UNKNOWN, strict security boundaries)
  - RecoveryStrategy & RecoveryPlanner (experience-informed, bounded, zero boundary bypass)
  - ResultVerifier (rejects None/False/empty/non-zero retcode/unverified receipts)
  - RecoveryExperienceStore (bounded lazy anonymous SQLite outcome history)
  - RecoveryEngine (async orchestrator with checkpoint resume, verification and safe recovery)
"""
import asyncio
from contextlib import closing
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid


class FailureClass(str, Enum):
    NETWORK_TIMEOUT = "network_timeout"
    HTTP_429 = "http_429"
    HTTP_503 = "http_503"
    SERVICE_UNAVAILABLE = "service_unavailable"
    MODEL_NO_RESPONSE = "model_no_response"
    LOGIN_EXPIRED = "login_expired"
    PERMISSION_DENIED = "permission_denied"
    INVALID_INPUT = "invalid_input"
    MISSING_DATA = "missing_data"
    INCOMPLETE_OUTPUT = "incomplete_output"
    GOAL_MISMATCH = "goal_mismatch"
    DEVICE_OFFLINE = "device_offline"
    RESOURCE_UNREACHABLE = "resource_unreachable"
    MISSING_DEPENDENCY = "missing_dependency"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DELIVERY_UNKNOWN = "delivery_unknown"
    UNKNOWN = "unknown"


class RecoveryStrategy(str, Enum):
    BOUNDED_RETRY = "bounded_retry"
    SWITCH_MODEL = "switch_model"
    SWITCH_PROVIDER = "switch_provider"
    USE_LOCAL_CAPABILITY = "use_local_capability"
    USE_VALID_CACHE = "use_valid_cache"
    REFORMULATE_QUERY = "reformulate_query"
    DECOMPOSE_STEPS = "decompose_steps"
    RESUME_FROM_CHECKPOINT = "resume_from_checkpoint"
    ASK_MINIMAL_CLARIFICATION = "ask_minimal_clarification"
    REPORT_LIMITATION = "report_limitation"


class DeliveryState(str, Enum):
    PENDING = "pending"
    SENDING = "sending"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class DefiniteSendFailure(RuntimeError):
    """Explicit pre-send or server-rejected delivery failure; safe to release reservation and fall back."""

    delivery_failed_before_send = True


class DeliveryFailedError(DefiniteSendFailure):
    """Delivery transitioned cleanly to FAILED with zero confirmed sends."""


class DeliveryUncertainError(RuntimeError):
    """Delivery entered UNKNOWN state after wire submission; retries are blocked to avoid duplicates."""


@dataclass
class DeliveryRecord:
    token: str
    state: DeliveryState = DeliveryState.PENDING
    receipt: object = None
    message_id: str = ""
    detail: str = ""
    attempts: int = 0
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    token: str
    state: DeliveryState
    confirmed: bool
    receipt: object = None
    message_id: str = ""
    detail: str = ""
    deduplicated: bool = False
    shared_inflight: bool = False
    blocked_retry: bool = False


_NUMERIC_ID_RE = re.compile(r"^-?\d+$")
_PRE_SEND_NET_RE = re.compile(
    r"\b(?:connection is closed|not connected|connection refused|cannot connect|"
    r"no active websocket|missing voice destination|pre-send|before write)\b",
    re.I,
)


def _valid_message_id(value) -> str:
    if type(value) is bool or value is None:
        return ""
    if type(value) is int:
        return str(value) if value != 0 else ""
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and cleaned != "0" and _NUMERIC_ID_RE.fullmatch(cleaned):
            return cleaned
    return ""


def classify_delivery_receipt(receipt) -> tuple[DeliveryState, str, str]:
    """Verify OneBot/NapCat delivery receipt strictly via retcode, status, and message_id.

    Distinguishes verified NapCat delivery (CONFIRMED with real message_id) from:
      - empty/False/None/bare-bool/non-zero retcode/suppressed -> FAILED (safe to fall back)
      - ok/async envelope missing message_id -> UNKNOWN (cannot confirm, must not blindly resend)
    """
    if receipt is None or receipt is False:
        return DeliveryState.FAILED, "", "empty_or_false_receipt"
    if receipt is True:
        return DeliveryState.FAILED, "", "unverified_bool_receipt"
    if type(receipt) is int:
        msg_id = _valid_message_id(receipt)
        if msg_id:
            return DeliveryState.CONFIRMED, msg_id, "confirmed_numeric_receipt"
        return DeliveryState.FAILED, "", "zero_numeric_receipt"
    if isinstance(receipt, str):
        return DeliveryState.FAILED, "", "unverified_string_receipt"
    if isinstance(receipt, (list, tuple)):
        if not receipt:
            return DeliveryState.FAILED, "", "empty_receipt_list"
        # A receipt list is confirmed if any element is confirmed; if none confirmed and any is UNKNOWN, stay UNKNOWN.
        unknown_hit = None
        for item in receipt:
            st, mid, det = classify_delivery_receipt(item)
            if st == DeliveryState.CONFIRMED:
                return st, mid, det
            if st == DeliveryState.UNKNOWN and unknown_hit is None:
                unknown_hit = (st, mid, det)
        if unknown_hit is not None:
            return unknown_hit
        return DeliveryState.FAILED, "", "unconfirmed_receipt_list"
    if not isinstance(receipt, dict):
        return DeliveryState.FAILED, "", "unsupported_receipt_type"
    if not receipt:
        return DeliveryState.FAILED, "", "empty_receipt_dict"
    if str(receipt.get("status", "")).lower() == "async":
        return DeliveryState.UNKNOWN, "", "onebot_async_unconfirmed"
    if receipt.get("suppressed") is True:
        return DeliveryState.FAILED, "", "suppressed_by_policy"
    if "retcode" in receipt:
        rc = receipt.get("retcode")
        if type(rc) is not int or rc != 0:
            return DeliveryState.FAILED, "", f"onebot_nonzero_retcode:{rc}"
    status = receipt.get("status")
    if status is not None and str(status).lower() not in ("ok", "async"):
        return DeliveryState.FAILED, "", f"onebot_failed_status:{status}"

    # Extract message_id from OneBot data dict or full OneBot envelope.
    msg_id = _valid_message_id(receipt.get("message_id"))
    if not msg_id and isinstance(receipt.get("data"), dict):
        msg_id = _valid_message_id(receipt["data"].get("message_id"))
    if msg_id:
        return DeliveryState.CONFIRMED, msg_id, "onebot_confirmed"

    # Server returned status ok/async (or explicit retcode 0 without failed status) missing message_id -> UNKNOWN.
    if status is not None and str(status).lower() in ("ok", "async") and receipt.get("retcode", 0) == 0:
        return DeliveryState.UNKNOWN, "", "ack_without_message_id"
    if "retcode" in receipt and receipt.get("retcode") == 0 and status is None:
        return DeliveryState.UNKNOWN, "", "ack_without_message_id"
    return DeliveryState.FAILED, "", "missing_message_id_and_ack"


def build_delivery_token(
    channel: str,
    *,
    kind: str,
    target,
    event: dict | None = None,
    text: str = "",
    fallback_id: str = "",
) -> str:
    """Build a deterministic, bounded idempotency token preserving event identity across restarts."""
    event = event if isinstance(event, dict) else {}
    norm_text = " ".join(str(text or "").strip().split())
    text_hash = hashlib.sha256(norm_text.encode("utf-8")).hexdigest()[:16]
    event_id = ""
    for field_name in ("delivery_token", "message_id", "echo", "event_id"):
        val = event.get(field_name)
        if val is not None and str(val).strip():
            event_id = str(val).strip()[:48]
            break
    scope = f"{str(channel)[:24]}:{str(kind)[:12]}:{str(target)[:24]}"
    if event_id:
        return f"{scope}:ev:{event_id}:{text_hash}"
    req = str(fallback_id or uuid.uuid4().hex[:12])[:24]
    return f"{scope}:req:{req}:{text_hash}"


def classify_delivery_exception(exc: BaseException) -> tuple[DeliveryState, str]:
    """Distinguish definite pre-send/rejected failures (FAILED) from ambiguous mid-flight failures (UNKNOWN)."""
    if getattr(exc, "delivery_failed_before_send", False) is True:
        return DeliveryState.FAILED, f"definite_failure:{type(exc).__name__}"
    # OneBotActionRejected means NapCat explicitly rejected the action with non-zero retcode.
    if type(exc).__name__ == "OneBotActionRejected":
        return DeliveryState.FAILED, f"onebot_rejected:{exc}"
    if isinstance(exc, (PermissionError, ValueError, TypeError, FileNotFoundError)):
        return DeliveryState.FAILED, f"pre_send_error:{type(exc).__name__}"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, asyncio.CancelledError)):
        return DeliveryState.UNKNOWN, f"receipt_uncertain:{type(exc).__name__}"
    msg = str(exc or "")
    if isinstance(exc, (ConnectionError, OSError)) and _PRE_SEND_NET_RE.search(msg):
        return DeliveryState.FAILED, f"pre_send_connection_error:{type(exc).__name__}"
    # Any mid-flight connection drop or ambiguous post-write error is UNKNOWN (never duplicate-send!).
    return DeliveryState.UNKNOWN, f"post_write_uncertain:{type(exc).__name__}"


class DeliveryJournal:
    """Durable, bounded SQLite delivery state journal surviving abrupt process crashes/restarts.

    Any record left in SENDING when a process restarts is transitioned to UNKNOWN on recovery
    so in-flight side effects are NEVER blindly re-sent after a crash.
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS tool_delivery_journal(
        token TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        message_id TEXT NOT NULL DEFAULT '',
        detail TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    );
    """

    def __init__(self, db_path: Path | str | None = None, *, max_rows=1024):
        self.db_path = Path(db_path) if db_path else None
        self.max_rows = max_rows
        self._initialized = False
        self._recovered = False
        self._inflight: dict[str, asyncio.Future] = {}

    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        db.execute("PRAGMA busy_timeout=10000")
        return db

    def _ensure_db(self):
        if self.db_path is None or self._initialized:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            # Concurrent first opens can race before SQLite applies busy_timeout.
            for attempt in range(5):
                try:
                    db.execute("PRAGMA journal_mode=WAL").fetchone()
                    break
                except sqlite3.OperationalError as exc:
                    if attempt == 4 or getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    time.sleep(0.01 * (attempt + 1))
            db.executescript(self.SCHEMA)
        self._initialized = True

    def load(self, token: str) -> DeliveryRecord | None:
        if self.db_path is None or not self.db_path.is_file():
            return None
        self._ensure_db()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT token, state, message_id, detail, attempts, updated_at FROM tool_delivery_journal WHERE token=?",
                (token,),
            ).fetchone()
        if not row:
            return None
        return DeliveryRecord(
            token=row[0],
            state=DeliveryState(row[1]),
            message_id=row[2],
            detail=row[3],
            attempts=int(row[4]),
            updated_at=float(row[5]),
        )

    def claim(self, record: DeliveryRecord):
        """Return a blocking record or durably reserve this token before sending."""
        if self.db_path is None:
            return None
        self._ensure_db()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state,message_id,attempts FROM tool_delivery_journal WHERE token=?",
                (record.token,),
            ).fetchone()
            if row:
                state = DeliveryState(row[0])
                if state not in (DeliveryState.PENDING, DeliveryState.FAILED):
                    return DeliveryRecord(record.token, state, message_id=row[1], attempts=row[2])
                record.attempts = row[2] + 1
            db.execute(
                "INSERT OR REPLACE INTO tool_delivery_journal(token,state,attempts,updated_at) VALUES(?,?,?,?)",
                (record.token, DeliveryState.SENDING.value, record.attempts, record.updated_at),
            )
        return None

    def save(self, record: DeliveryRecord) -> None:
        if self.db_path is None:
            return
        self._ensure_db()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO tool_delivery_journal(token, state, message_id, detail, attempts, updated_at)
                   VALUES(?, ?, ?, ?, ?, ?)
                   ON CONFLICT(token) DO UPDATE SET
                     state=excluded.state,
                     message_id=excluded.message_id,
                     detail=excluded.detail,
                     attempts=excluded.attempts,
                     updated_at=excluded.updated_at""",
                (record.token, record.state.value, record.message_id, record.detail[:160],
                 int(record.attempts), float(record.updated_at)),
            )
            db.execute(
                """DELETE FROM tool_delivery_journal WHERE state != 'sending' AND rowid NOT IN (
                   SELECT rowid FROM tool_delivery_journal ORDER BY updated_at DESC LIMIT ?)""",
                (self.max_rows,),
            )

    def recover_incomplete(self, *, now: float | None = None) -> list[str]:
        """Transition any SENDING rows left behind by a crashed process into UNKNOWN."""
        self._recovered = True
        if self.db_path is None or not self.db_path.is_file():
            return []
        self._ensure_db()
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            stuck = [
                row[0]
                for row in db.execute(
                    "SELECT token FROM tool_delivery_journal WHERE state=?", (DeliveryState.SENDING.value,)
                ).fetchall()
            ]
            if stuck:
                db.execute(
                    """UPDATE tool_delivery_journal
                       SET state=?, detail='process_crashed_during_send', updated_at=?
                       WHERE state=?""",
                    (DeliveryState.UNKNOWN.value, ts, DeliveryState.SENDING.value),
                )
        return stuck


@dataclass(frozen=True, slots=True)
class ToolCapability:
    name: str
    category: str
    modalities: tuple[str, ...] = ("text",)
    cost_tier: str = "free"                 # free | low | medium | high
    estimated_cost_pts: float = 0.0
    idempotent: bool = True
    has_side_effect: bool = False
    requires_confirmation: bool = False
    local_capable: bool = False
    cache_capable: bool = False
    fallback_tools: tuple[str, ...] = ()
    alternate_providers: tuple[str, ...] = ()
    alternate_models: tuple[str, ...] = ()
    timeout_s: float = 20.0
    permission_scope: str = "public"        # public | whitelist | owner_only


class ToolRegistry:
    """Registry of host tool capabilities and safe fallback relationships."""

    def __init__(self):
        self._caps: dict[str, ToolCapability] = {}

    def register(self, cap: ToolCapability) -> None:
        self._caps[cap.name] = cap

    def get(self, name: str) -> ToolCapability | None:
        return self._caps.get(name)

    def all_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._caps))

    def find_by_category(self, category: str) -> list[ToolCapability]:
        return [cap for cap in self._caps.values() if cap.category == category]

    def alternatives_for(self, name: str, *, exclude=()) -> list[ToolCapability]:
        cap = self._caps.get(name)
        if cap is None:
            return []
        excluded = set(exclude) | {name}
        result = []
        for alt_name in cap.fallback_tools:
            alt = self._caps.get(alt_name)
            if alt is not None and alt.name not in excluded:
                result.append(alt)
        return result


def default_host_registry() -> ToolRegistry:
    """Build the default capability registry aligned with bot_actions.SCHEMAS."""
    reg = ToolRegistry()
    entries = (
        ToolCapability("search", "information", ("text",), "free", 0.0, True, False, False,
                       local_capable=True, cache_capable=True,
                       fallback_tools=("research",),
                       alternate_providers=("google", "duckduckgo", "bing", "wikipedia", "news"),
                       alternate_models=("gemini-helium", "gemini-4-hydrogen", "mimo-v2.6-flash"),
                       timeout_s=45.0),
        ToolCapability("research", "information", ("text",), "medium", 1.5, True, False, False,
                       local_capable=False, cache_capable=True,
                       fallback_tools=("search",),
                       alternate_providers=("google", "duckduckgo", "wikipedia"),
                       alternate_models=("gemini-4-neon", "gemini-helium", "mimo-v2.6-flash"),
                       timeout_s=90.0, permission_scope="whitelist"),
        ToolCapability("weather", "weather", ("text", "image"), "free", 0.0, True, False, False,
                       local_capable=False, cache_capable=True,
                       fallback_tools=("search",),
                       alternate_providers=("amap", "google", "open_meteo", "met_norway", "moji"),
                       timeout_s=30.0),
        ToolCapability("celestial_weather", "weather", ("text", "image"), "low", 0.2, True, False, False,
                       cache_capable=True, fallback_tools=("search",), timeout_s=45.0),
        ToolCapability("weather_map", "weather", ("image",), "free", 0.0, True, False, False,
                       cache_capable=True, fallback_tools=("weather",), timeout_s=30.0),
        ToolCapability("weather_chart", "weather", ("image",), "free", 0.0, True, False, False,
                       cache_capable=True, fallback_tools=("weather",), timeout_s=30.0),
        ToolCapability("map", "navigation", ("text", "image"), "free", 0.0, True, False, False,
                       cache_capable=True, fallback_tools=("search",),
                       alternate_providers=("amap", "google_maps"), timeout_s=30.0),
        ToolCapability("earthquake", "information", ("text",), "free", 0.0, True, False, False,
                       cache_capable=True, fallback_tools=("search",),
                       alternate_providers=("cenc", "sichuan_eew"), timeout_s=20.0),
        ToolCapability("play_music", "media", ("audio", "text"), "free", 0.0, True, False, False,
                       cache_capable=True, fallback_tools=("search",),
                       alternate_providers=("qq_music", "open_catalog"), timeout_s=30.0),
        ToolCapability("get_track", "media", ("audio",), "free", 0.0, True, False, False,
                       fallback_tools=("play_music",), timeout_s=30.0),
        ToolCapability("download_audio", "media", ("audio",), "free", 0.0, True, False, False,
                       fallback_tools=("search",), timeout_s=45.0),
        ToolCapability("separate_audio", "media", ("audio",), "free", 0.0, True, False, False,
                       local_capable=True, timeout_s=60.0),
        ToolCapability("video", "media", ("text",), "low", 0.2, True, False, False,
                       fallback_tools=("search",), timeout_s=60.0),
        ToolCapability("image", "generation", ("image",), "medium", 1.0, False, True, False,
                       alternate_models=("nano_banana",), timeout_s=45.0),
        ToolCapability("speak", "communication", ("audio", "text"), "free", 0.0, True, False, False,
                       local_capable=True, alternate_providers=("edge_tts", "text_reply"), timeout_s=20.0),
        ToolCapability("website", "information", ("image", "text"), "free", 0.0, True, False, False,
                       local_capable=True, cache_capable=True, fallback_tools=("search",), timeout_s=35.0),
        ToolCapability("food_map", "navigation", ("image", "text"), "free", 0.0, True, False, False,
                       cache_capable=True, fallback_tools=("map",), timeout_s=45.0),
        ToolCapability("community_map", "utility", ("image", "text"), "free", 0.0, True, False, False,
                       local_capable=True, timeout_s=30.0),
        ToolCapability("reminder", "reminder", ("text",), "free", 0.0, False, True, True,
                       local_capable=True, timeout_s=10.0),
        ToolCapability("reminders", "reminder", ("text",), "free", 0.0, True, False, False,
                       local_capable=True, timeout_s=10.0),
        ToolCapability("cancel_reminder", "reminder", ("text",), "free", 0.0, False, True, True,
                       local_capable=True, timeout_s=10.0),
        ToolCapability("help", "utility", ("text",), "free", 0.0, True, False, False, local_capable=True, timeout_s=5.0),
        ToolCapability("status", "utility", ("text",), "free", 0.0, True, False, False, local_capable=True, timeout_s=5.0),
        ToolCapability("sources", "utility", ("text",), "free", 0.0, True, False, False, local_capable=True, timeout_s=5.0),
        ToolCapability("sticker", "communication", ("image",), "free", 0.0, True, False, False, local_capable=True, timeout_s=10.0),
        ToolCapability("start_evolution", "governance", ("text",), "free", 0.0, False, True, True,
                       local_capable=True, timeout_s=15.0, permission_scope="owner_only"),
    )
    for cap in entries:
        reg.register(cap)
    return reg


@dataclass(frozen=True, slots=True)
class FailureDiagnosis:
    failure_class: FailureClass
    retryable: bool
    switch_provider_ok: bool
    switch_model_ok: bool
    use_cache_ok: bool
    use_local_ok: bool
    reformulate_ok: bool
    requires_user_input: bool
    security_boundary: bool
    summary: str
    delivery_uncertain: bool = False


class FailureClassifier:
    """Classify runtime tool/network/model/delivery/verifier failures into actionable diagnostics."""

    @staticmethod
    def classify(error=None, *, status_code=None, message="", verification_failure=None) -> FailureDiagnosis:
        if isinstance(error, DeliveryUncertainError) or verification_failure == FailureClass.DELIVERY_UNKNOWN:
            return FailureDiagnosis(
                failure_class=FailureClass.DELIVERY_UNKNOWN,
                retryable=False,
                switch_provider_ok=False,
                switch_model_ok=False,
                use_cache_ok=False,
                use_local_ok=False,
                reformulate_ok=False,
                requires_user_input=False,
                security_boundary=False,
                summary=str(error or message or "Delivery outcome uncertain; retry blocked to prevent duplicates"),
                delivery_uncertain=True,
            )

        if isinstance(error, (DeliveryFailedError, DefiniteSendFailure)):
            return FailureDiagnosis(
                failure_class=FailureClass.SERVICE_UNAVAILABLE,
                retryable=False,
                switch_provider_ok=True,
                switch_model_ok=False,
                use_cache_ok=False,
                use_local_ok=True,
                reformulate_ok=False,
                requires_user_input=False,
                security_boundary=False,
                summary=str(error or "Explicit send failure"),
                delivery_uncertain=False,
            )

        if verification_failure in (FailureClass.GOAL_MISMATCH, FailureClass.INCOMPLETE_OUTPUT, FailureClass.MISSING_DATA):
            return FailureDiagnosis(
                failure_class=verification_failure,
                retryable=True,
                switch_provider_ok=True,
                switch_model_ok=True,
                use_cache_ok=(verification_failure == FailureClass.MISSING_DATA),
                use_local_ok=False,
                reformulate_ok=True,
                requires_user_input=False,
                security_boundary=False,
                summary=f"Verifier rejected output ({verification_failure.value})",
            )

        code = status_code
        if code is None and error is not None:
            code = getattr(error, "code", None) or getattr(error, "status_code", None)
        err_name = type(error).__name__ if error is not None else ""
        text = " ".join(filter(None, [err_name, str(error or ""), str(message or "")])).lower()

        if "budget" in text or "paidbudgetexhausted" in text or "quota_exhausted" in text or "monthly limit" in text:
            return FailureDiagnosis(
                FailureClass.BUDGET_EXHAUSTED, False, False, False, True, True, False, False, False,
                "Paid or quota budget exhausted",
            )
        if isinstance(error, PermissionError) or code == 403 or re.search(
            r"\b(?:permission denied|forbidden|unauthorized scope|whitelist only|owner only|access control|blocked by policy)\b",
            text,
        ):
            return FailureDiagnosis(
                FailureClass.PERMISSION_DENIED, False, False, False, False, False, False, False, True,
                "Permission or policy boundary prohibits this action",
            )
        if code == 401 or re.search(r"\b(?:login expired|session expired|signed_out|re-?login|auth expired|token expired|unauthenticated)\b", text):
            return FailureDiagnosis(
                FailureClass.LOGIN_EXPIRED, False, True, False, True, False, False, True, True,
                "Account login or session has expired",
            )
        if code == 429 or re.search(r"\b(?:429|rate[_ -]?limit|too many requests|resource[_ -]?exhausted)\b", text):
            return FailureDiagnosis(
                FailureClass.HTTP_429, False, True, True, True, True, False, False, False,
                "Upstream rate limited (HTTP 429)",
            )
        if code == 503 or re.search(r"\b(?:503|service temporarily unavailable|overloaded)\b", text):
            return FailureDiagnosis(
                FailureClass.HTTP_503, True, True, True, True, True, False, False, False,
                "Upstream service unavailable (HTTP 503)",
            )
        if isinstance(error, (TimeoutError, asyncio.TimeoutError)) or re.search(r"\b(?:timed? ?out|deadline exceeded)\b", text):
            return FailureDiagnosis(
                FailureClass.NETWORK_TIMEOUT, True, True, True, True, True, False, False, False,
                "Network or operation timeout",
            )
        if isinstance(error, (ImportError, ModuleNotFoundError, FileNotFoundError)) or re.search(
            r"\b(?:missing dependency|executable missing|not installed|no module named|binary not found)\b", text
        ):
            return FailureDiagnosis(
                FailureClass.MISSING_DEPENDENCY, False, True, False, True, True, False, False, False,
                "Required local dependency or executable is missing",
            )
        if re.search(r"\b(?:offline|network is unreachable|no route to host|dns failed|name or service not known|nodename nor servname)\b", text):
            return FailureDiagnosis(
                FailureClass.DEVICE_OFFLINE, False, False, False, True, True, False, False, False,
                "Device or network appears offline",
            )
        if code in (404, 410) or re.search(r"\b(?:unreachable|connection refused|not found|404|410|bad gateway|502)\b", text):
            return FailureDiagnosis(
                FailureClass.RESOURCE_UNREACHABLE, False, True, False, True, True, True, False, False,
                "External resource unreachable",
            )
        if code in (500, 504) or re.search(r"\b(?:service unavailable|unavailable|upstream error|500|504|onebotactionrejected)\b", text):
            return FailureDiagnosis(
                FailureClass.SERVICE_UNAVAILABLE, True, True, True, True, True, False, False, False,
                "External service unavailable",
            )
        if re.search(r"\b(?:empty result|empty response|no model reply|model did not respond|blank answer)\b", text):
            return FailureDiagnosis(
                FailureClass.MODEL_NO_RESPONSE, True, False, True, True, True, True, False, False,
                "Model returned no usable response",
            )
        if isinstance(error, (ValueError, TypeError)) or code == 400 or re.search(
            r"\b(?:invalid input|bad request|malformed|invalid format|parse error|missing required)\b", text
        ):
            return FailureDiagnosis(
                FailureClass.INVALID_INPUT, False, False, False, False, False, True, True, False,
                "Input format invalid or ambiguous",
            )
        if re.search(r"\b(?:no data|zero_results|no results|missing data|not enough relevant evidence)\b", text):
            return FailureDiagnosis(
                FailureClass.MISSING_DATA, False, True, False, True, True, True, False, False,
                "Source returned no matching data",
            )
        if re.search(r"\b(?:incomplete|truncated|partial output)\b", text):
            return FailureDiagnosis(
                FailureClass.INCOMPLETE_OUTPUT, True, True, True, False, False, True, False, False,
                "Output was incomplete",
            )
        if re.search(r"\b(?:mismatch|off-topic|wrong location|wrong language)\b", text):
            return FailureDiagnosis(
                FailureClass.GOAL_MISMATCH, False, True, True, False, False, True, False, False,
                "Output did not match user goal",
            )
        return FailureDiagnosis(
            FailureClass.UNKNOWN, True, True, True, True, True, False, False, False,
            f"Unhandled failure ({err_name or 'unknown'})",
        )


@dataclass(frozen=True, slots=True)
class TaskStep:
    step_id: str
    tool: str
    args: dict = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    idempotent: bool = True
    has_side_effect: bool = False
    optional: bool = False


@dataclass(frozen=True, slots=True)
class StepCheckpoint:
    step_id: str
    tool: str
    output: object
    completed_at: float
    strategy_used: str = "primary"


@dataclass
class ExecutionContext:
    user_goal: str
    original_tool: str
    original_args: dict = field(default_factory=dict)
    chat_scope: tuple = ()
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    max_recoveries: int = 3
    time_budget_s: float = 45.0
    cost_budget_pts: float = 5.0
    side_effect_confirmed: bool = False
    clock: object = time.monotonic
    started_at: float = field(default=0.0)
    recoveries_used: int = 0
    cost_spent_pts: float = 0.0
    completed_steps: dict[str, StepCheckpoint] = field(default_factory=dict)
    attempted_signatures: set[tuple] = field(default_factory=set)
    deliveries: dict[str, DeliveryRecord] = field(default_factory=dict)
    trace: list[dict] = field(default_factory=list)

    def __post_init__(self):
        if self.started_at == 0.0:
            self.started_at = float(self.clock())

    def elapsed_s(self) -> float:
        return max(0.0, float(self.clock()) - self.started_at)

    def time_remaining_s(self) -> float:
        return max(0.0, self.time_budget_s - self.elapsed_s())

    def budget_remaining_pts(self) -> float:
        return max(0.0, self.cost_budget_pts - self.cost_spent_pts)

    def can_spend(self, pts: float) -> bool:
        return self.cost_spent_pts + max(0.0, float(pts)) <= self.cost_budget_pts + 1e-9

    def record_cost(self, pts: float) -> None:
        self.cost_spent_pts = round(max(0.0, self.cost_spent_pts + float(pts)), 4)

    def is_step_done(self, step_id: str) -> bool:
        return step_id in self.completed_steps

    def mark_step_done(self, step_id: str, tool: str, output, strategy_used="primary") -> None:
        self.completed_steps[step_id] = StepCheckpoint(
            step_id=step_id,
            tool=tool,
            output=output,
            completed_at=float(self.clock()),
            strategy_used=strategy_used,
        )

    @staticmethod
    def signature(step_id: str, tool: str, strategy: str, args: dict, *, provider="", model="") -> tuple:
        args_hash = hashlib.sha256(json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:12]
        return (step_id, tool, strategy, provider, model, args_hash)

    def has_attempted(self, sig: tuple) -> bool:
        return sig in self.attempted_signatures

    def record_attempt(self, sig: tuple) -> None:
        self.attempted_signatures.add(sig)

    def delivery_state(self, token: str) -> DeliveryState:
        rec = self.deliveries.get(token)
        return rec.state if rec else DeliveryState.PENDING

    def is_delivered(self, token: str) -> bool:
        return self.delivery_state(token) == DeliveryState.CONFIRMED


class IdempotentDeliveryGuard:
    """Reliable state-machine delivery guard (pending -> sending -> confirmed | failed | unknown).

    Guarantees:
      1. Reservation (SENDING) is NOT confirmation.
      2. CONFIRMED requires a verified receipt with real message_id (or custom verifier).
      3. Explicit pre-send / rejected failures transition to FAILED and safely release the slot.
      4. Timeout / post-write disconnect / ack-without-message_id transitions to UNKNOWN and blocks
         unconditional retries to prevent duplicate messages.
      5. Concurrent callers sharing the same token await one shared in-flight Future and receive the
         same DeliveryResult without duplicate execution.
      6. Optional DeliveryJournal persists SENDING intents across crashes so restarts see UNKNOWN.
    """

    def __init__(self, context: ExecutionContext, *, journal: DeliveryJournal | None = None):
        self.context = context
        self.journal = journal
        self._inflight: dict[str, asyncio.Future] = journal._inflight if journal is not None else {}
        if self.journal is not None and not getattr(self.journal, "_recovered", False):
            self.journal.recover_incomplete()

    def state_of(self, token: str) -> DeliveryState:
        rec = self.context.deliveries.get(token)
        if rec is not None:
            return rec.state
        if self.journal is not None:
            persisted = self.journal.load(token)
            if persisted is not None:
                self.context.deliveries[token] = persisted
                return persisted.state
        return DeliveryState.PENDING

    async def send_once(
        self,
        token: str,
        sender,
        *args,
        receipt_checker=classify_delivery_receipt,
        **kwargs,
    ) -> DeliveryResult:
        # 1. Concurrent callers share the exact same in-flight delivery attempt.
        existing_future = self._inflight.get(token)
        if existing_future is not None:
            shared = await asyncio.shield(existing_future)
            return DeliveryResult(
                token=token,
                state=shared.state,
                confirmed=shared.confirmed,
                receipt=shared.receipt,
                message_id=shared.message_id,
                detail=shared.detail,
                deduplicated=True,
                shared_inflight=True,
                blocked_retry=(shared.state == DeliveryState.UNKNOWN),
            )

        # 2. Consult in-memory + durable journal state.
        current_state = self.state_of(token)
        rec = self.context.deliveries.get(token)
        if current_state == DeliveryState.CONFIRMED and rec is not None:
            restored_receipt = rec.receipt
            if restored_receipt is None and rec.message_id:
                mid_val = int(rec.message_id) if rec.message_id.lstrip("-").isdigit() else rec.message_id
                restored_receipt = {"message_id": mid_val}
            return DeliveryResult(
                token=token,
                state=DeliveryState.CONFIRMED,
                confirmed=True,
                receipt=restored_receipt,
                message_id=rec.message_id,
                detail=rec.detail or "already_confirmed",
                deduplicated=True,
            )
        if current_state in (DeliveryState.UNKNOWN, DeliveryState.SENDING) and rec is not None:
            return DeliveryResult(
                token=token,
                state=DeliveryState.UNKNOWN,
                confirmed=False,
                receipt=rec.receipt,
                message_id=rec.message_id,
                detail=rec.detail or "previous_delivery_unknown",
                deduplicated=True,
                blocked_retry=True,
            )

        # 3. PENDING or FAILED -> safely transition to SENDING and persist intent BEFORE calling sender.
        now = float(self.context.clock())
        attempts = (rec.attempts if rec else 0) + 1
        rec = DeliveryRecord(
            token=token,
            state=DeliveryState.SENDING,
            attempts=attempts,
            updated_at=now,
        )
        if self.journal is not None:
            existing = self.journal.claim(rec)
            if existing is not None:
                confirmed = existing.state == DeliveryState.CONFIRMED
                return DeliveryResult(
                    token=token, state=DeliveryState.CONFIRMED if confirmed else DeliveryState.UNKNOWN,
                    confirmed=confirmed, message_id=existing.message_id, deduplicated=True,
                    receipt={"message_id": existing.message_id} if confirmed else None,
                    blocked_retry=not confirmed, detail="journal_already_claimed",
                )
        self.context.deliveries[token] = rec

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._inflight[token] = fut
        try:
            cancelled = None
            try:
                rec.receipt = await sender(*args, **kwargs)
                rec.state, rec.message_id, rec.detail = receipt_checker(rec.receipt)
            except (Exception, asyncio.CancelledError) as exc:
                rec.state, rec.detail = classify_delivery_exception(exc)
                if isinstance(exc, asyncio.CancelledError):
                    cancelled = exc
            rec.updated_at = float(self.context.clock())
            if self.journal is not None:
                try:
                    self.journal.save(rec)
                except sqlite3.Error:
                    # SENDING remains durable. Never retry a possibly delivered message.
                    rec.state, rec.detail = DeliveryState.UNKNOWN, "journal_commit_uncertain"
                    rec.receipt, rec.message_id = None, ""
            result = DeliveryResult(
                token=token, state=rec.state, confirmed=rec.state == DeliveryState.CONFIRMED,
                receipt=rec.receipt, message_id=rec.message_id, detail=rec.detail,
                deduplicated=False, blocked_retry=rec.state == DeliveryState.UNKNOWN,
            )
            fut.set_result(result)
            if cancelled is not None:
                raise cancelled
            return result
        finally:
            if not fut.done():
                rec.state = DeliveryState.UNKNOWN
                fut.set_result(DeliveryResult(token=token, state=rec.state, confirmed=False,
                                              blocked_retry=True, detail="delivery_interrupted"))
            if self._inflight.get(token) is fut:
                self._inflight.pop(token, None)


class TaskPlanner:
    """Build single-step or checkpointable multi-step plans from a user goal."""

    @staticmethod
    def single_step(tool: str, args: dict, registry: ToolRegistry) -> list[TaskStep]:
        cap = registry.get(tool)
        return [TaskStep(
            step_id="step_1",
            tool=tool,
            args=dict(args or {}),
            idempotent=cap.idempotent if cap else True,
            has_side_effect=cap.has_side_effect if cap else False,
        )]

    @staticmethod
    def multi_step(steps: list[TaskStep]) -> list[TaskStep]:
        return list(steps)

    @staticmethod
    def reformulate_args(tool: str, args: dict) -> dict | None:
        updated = dict(args or {})
        for field_name in ("query", "location", "body"):
            raw = updated.get(field_name)
            if isinstance(raw, str) and raw.strip():
                simplified = " ".join(re.findall(r"[A-Za-z0-9.+-]+|[\u4e00-\u9fff]{2,}", raw))[:120].strip()
                if simplified and simplified != raw.strip():
                    updated[field_name] = simplified
                    return updated
                if field_name == "query" and updated.get("mode") == "latest":
                    updated["mode"] = "web"
                    return updated
        return None


@dataclass(frozen=True, slots=True)
class VerificationOutcome:
    valid: bool
    failure_class: FailureClass | None = None
    reason: str = ""


class ResultVerifier:
    """Verify candidate tool/model output actually satisfies the goal before acceptance."""

    _INJECTED_TAGS = re.compile(r"\[(?:BOT_ACTION|SEARCH_REQUEST)\s*:", re.I)
    _EMPTY_ERROR_SENTINELS = re.compile(
        r"^(?:error|failed|timeout|temporarily unavailable|none|null|n/a|service unavailable)$", re.I
    )

    @classmethod
    def verify(cls, goal: str, tool: str, result, *, args=None, custom_check=None) -> VerificationOutcome:
        if result is None or result is False:
            return VerificationOutcome(False, FailureClass.INCOMPLETE_OUTPUT, "Result is None or False")
        if isinstance(result, DeliveryResult):
            if result.state == DeliveryState.CONFIRMED:
                return VerificationOutcome(True, None, "delivery_confirmed")
            if result.state == DeliveryState.UNKNOWN:
                return VerificationOutcome(False, FailureClass.DELIVERY_UNKNOWN, result.detail or "delivery_unknown")
            return VerificationOutcome(False, FailureClass.SERVICE_UNAVAILABLE, result.detail or "delivery_failed")
        if tool in ("speak", "sticker"):
            st, _, det = classify_delivery_receipt(result)
            if st == DeliveryState.CONFIRMED:
                return VerificationOutcome(True, None, det)
            if st == DeliveryState.UNKNOWN:
                return VerificationOutcome(False, FailureClass.DELIVERY_UNKNOWN, det)
            return VerificationOutcome(False, FailureClass.INCOMPLETE_OUTPUT, det)
        if isinstance(result, str):
            stripped = result.strip()
            if not stripped:
                return VerificationOutcome(False, FailureClass.INCOMPLETE_OUTPUT, "Result string is empty")
            if cls._EMPTY_ERROR_SENTINELS.fullmatch(stripped):
                return VerificationOutcome(False, FailureClass.SERVICE_UNAVAILABLE, "Result is an error sentinel")
            if cls._INJECTED_TAGS.search(stripped):
                return VerificationOutcome(False, FailureClass.GOAL_MISMATCH, "Result contains unparsed action tags")
        elif isinstance(result, dict):
            if not result:
                return VerificationOutcome(False, FailureClass.MISSING_DATA, "Result dict is empty")
            if "retcode" in result and (type(result.get("retcode")) is not int or result.get("retcode") != 0):
                return VerificationOutcome(False, FailureClass.SERVICE_UNAVAILABLE, f"Non-zero retcode: {result.get('retcode')}")
            if result.get("status") in ("failed", "error"):
                return VerificationOutcome(False, FailureClass.SERVICE_UNAVAILABLE, f"Failed status: {result.get('status')}")
            if result.get("error") and not result.get("pages") and not result.get("text") and not result.get("data"):
                return VerificationOutcome(False, FailureClass.SERVICE_UNAVAILABLE, str(result.get("error"))[:120])
            if tool == "search" and "pages" in result and not result.get("pages") and not result.get("answer"):
                return VerificationOutcome(False, FailureClass.MISSING_DATA, "Search returned zero pages")
        elif isinstance(result, (list, tuple)) and not result:
            return VerificationOutcome(False, FailureClass.MISSING_DATA, "Result sequence is empty")

        if callable(custom_check):
            checked = custom_check(goal, result, args or {})
            if isinstance(checked, VerificationOutcome):
                return checked
            if checked is False:
                return VerificationOutcome(False, FailureClass.GOAL_MISMATCH, "Custom verifier rejected output")
        return VerificationOutcome(True, None, "verified")


class RecoveryExperienceStore:
    """Bounded lazy anonymous SQLite store recording which recovery strategies succeed per (tool, failure_class)."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS tool_recovery_experience(
        tool TEXT NOT NULL,
        failure_class TEXT NOT NULL,
        strategy TEXT NOT NULL,
        successes INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0,
        avg_ms REAL NOT NULL DEFAULT 0.0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(tool, failure_class, strategy)
    );
    """

    def __init__(self, db_path: Path | str | None = None, *, max_rows=512):
        self.db_path = Path(db_path) if db_path else None
        self.max_rows = max_rows
        self._memory: dict[tuple[str, str, str], dict] = {}
        self._initialized = False

    def _ensure_db(self):
        if self.db_path is None or self._initialized:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(self.SCHEMA)
        self._initialized = True

    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        db.execute("PRAGMA busy_timeout=10000")
        return db

    def record(self, tool: str, failure_class: FailureClass | str, strategy: RecoveryStrategy | str,
               succeeded: bool, *, elapsed_ms: float = 0.0, now: float | None = None) -> None:
        fc = failure_class.value if isinstance(failure_class, FailureClass) else str(failure_class)
        st = strategy.value if isinstance(strategy, RecoveryStrategy) else str(strategy)
        ts = time.time() if now is None else float(now)
        key = (str(tool)[:48], fc[:48], st[:48])
        if self.db_path is None:
            row = self._memory.get(key) or {"successes": 0, "failures": 0, "avg_ms": 0.0, "updated_at": ts}
            total = row["successes"] + row["failures"]
            row["avg_ms"] = round((row["avg_ms"] * total + float(elapsed_ms)) / (total + 1), 2)
            row["successes" if succeeded else "failures"] += 1
            row["updated_at"] = ts
            self._memory[key] = row
            if len(self._memory) > self.max_rows:
                oldest = min(self._memory, key=lambda k: self._memory[k]["updated_at"])
                self._memory.pop(oldest, None)
            return
        self._ensure_db()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "SELECT successes, failures, avg_ms FROM tool_recovery_experience WHERE tool=? AND failure_class=? AND strategy=?",
                key,
            ).fetchone()
            if cur:
                succ, fail, avg = cur
                total = succ + fail
                new_avg = round((avg * total + float(elapsed_ms)) / (total + 1), 2)
                db.execute(
                    """UPDATE tool_recovery_experience SET successes=?, failures=?, avg_ms=?, updated_at=?
                       WHERE tool=? AND failure_class=? AND strategy=?""",
                    (succ + int(succeeded), fail + int(not succeeded), new_avg, ts, *key),
                )
            else:
                db.execute(
                    "INSERT INTO tool_recovery_experience VALUES(?,?,?,?,?,?,?)",
                    (*key, int(succeeded), int(not succeeded), round(float(elapsed_ms), 2), ts),
                )
            db.execute(
                """DELETE FROM tool_recovery_experience WHERE rowid NOT IN (
                   SELECT rowid FROM tool_recovery_experience ORDER BY updated_at DESC LIMIT ?)""",
                (self.max_rows,),
            )

    def success_rate(self, tool: str, failure_class: FailureClass | str, strategy: RecoveryStrategy | str) -> float:
        fc = failure_class.value if isinstance(failure_class, FailureClass) else str(failure_class)
        st = strategy.value if isinstance(strategy, RecoveryStrategy) else str(strategy)
        key = (str(tool)[:48], fc[:48], st[:48])
        if self.db_path is None:
            row = self._memory.get(key)
            if not row:
                return 0.5
            return (row["successes"] + 1.0) / (row["successes"] + row["failures"] + 2.0)
        if not self.db_path.is_file():
            return 0.5
        self._ensure_db()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT successes, failures FROM tool_recovery_experience WHERE tool=? AND failure_class=? AND strategy=?",
                key,
            ).fetchone()
            if not row:
                return 0.5
            return (row[0] + 1.0) / (row[0] + row[1] + 2.0)


@dataclass(frozen=True, slots=True)
class RecoveryAction:
    strategy: RecoveryStrategy
    target_tool: str
    args: dict = field(default_factory=dict)
    provider: str = ""
    model: str = ""
    reason: str = ""
    requires_confirmation: bool = False
    user_message: str = ""


class RecoveryPlanner:
    """Select the next safe, budget-respecting, loop-free recovery action."""

    def __init__(self, registry: ToolRegistry, experience: RecoveryExperienceStore | None = None):
        self.registry = registry
        self.experience = experience or RecoveryExperienceStore()

    def next_action(
        self,
        step: TaskStep,
        diagnosis: FailureDiagnosis,
        context: ExecutionContext,
        *,
        available_handlers=(),
    ) -> RecoveryAction:
        cap = self.registry.get(step.tool)
        handlers = set(available_handlers)

        # 0. Delivery state is UNKNOWN: NEVER retry or fall back (prevents duplicate sends!).
        if diagnosis.delivery_uncertain or diagnosis.failure_class == FailureClass.DELIVERY_UNKNOWN:
            return RecoveryAction(
                RecoveryStrategy.REPORT_LIMITATION,
                step.tool,
                reason="delivery_status_unknown",
                user_message=f"Delivery outcome for {step.tool} is unknown; skipped retry to avoid duplicates.",
            )

        # 1. Hard security / permission boundary: NEVER bypass access controls or user boundaries.
        if diagnosis.failure_class == FailureClass.PERMISSION_DENIED or (
            diagnosis.security_boundary and diagnosis.failure_class != FailureClass.LOGIN_EXPIRED
        ):
            return RecoveryAction(
                RecoveryStrategy.REPORT_LIMITATION,
                step.tool,
                reason="security_or_permission_boundary",
                user_message=f"Cannot complete {step.tool}: {diagnosis.summary}.",
            )

        # 2. Hard attempt & deadline limits.
        if context.recoveries_used >= context.max_recoveries or context.time_remaining_s() <= 0.0:
            return RecoveryAction(
                RecoveryStrategy.REPORT_LIMITATION,
                step.tool,
                reason="recovery_budget_or_deadline_exhausted",
                user_message=f"Stopped recovering {step.tool} after reaching the safety limit ({diagnosis.summary}).",
            )

        # 3. Side-effect confirmation guard before retrying non-idempotent side-effect tools.
        if (step.has_side_effect or (cap and cap.has_side_effect and cap.requires_confirmation)) and not context.side_effect_confirmed:
            return RecoveryAction(
                RecoveryStrategy.ASK_MINIMAL_CLARIFICATION,
                step.tool,
                requires_confirmation=True,
                reason="side_effect_confirmation_required",
                user_message=f"{step.tool} encountered an issue ({diagnosis.summary}). Please confirm if you want me to retry this action.",
            )

        # 4. Budget exhausted: permit ONLY zero-cost cache or local capability fallbacks.
        budget_exhausted = (
            diagnosis.failure_class == FailureClass.BUDGET_EXHAUSTED
            or context.budget_remaining_pts() <= 0.0
        )

        candidates: list[tuple[float, RecoveryAction]] = []

        def consider(strategy: RecoveryStrategy, target_tool: str, args: dict, *,
                     provider="", model="", cost_pts=0.0, reason=""):
            if budget_exhausted and strategy not in (RecoveryStrategy.USE_VALID_CACHE, RecoveryStrategy.USE_LOCAL_CAPABILITY):
                return
            if not context.can_spend(cost_pts):
                return
            sig = context.signature(step.step_id, target_tool, strategy.value, args, provider=provider, model=model)
            if context.has_attempted(sig):
                return
            if handlers:
                handler_keys = {
                    strategy.value,
                    f"{strategy.value}:{provider}" if provider else "",
                    f"{strategy.value}:{model}" if model else "",
                    f"tool:{target_tool}",
                }
                if not (handler_keys & handlers):
                    return
            score = self.experience.success_rate(step.tool, diagnosis.failure_class, strategy)
            bonus = {
                RecoveryStrategy.USE_VALID_CACHE: 0.08,
                RecoveryStrategy.SWITCH_PROVIDER: 0.07,
                RecoveryStrategy.SWITCH_MODEL: 0.06,
                RecoveryStrategy.USE_LOCAL_CAPABILITY: 0.05,
                RecoveryStrategy.REFORMULATE_QUERY: 0.04,
                RecoveryStrategy.BOUNDED_RETRY: 0.02,
            }.get(strategy, 0.0)
            candidates.append((
                score + bonus,
                RecoveryAction(strategy, target_tool, args, provider=provider, model=model, reason=reason),
            ))

        if diagnosis.use_cache_ok and (cap is None or cap.cache_capable):
            consider(RecoveryStrategy.USE_VALID_CACHE, step.tool, step.args, cost_pts=0.0, reason="reuse_valid_cache")

        if diagnosis.switch_provider_ok and cap and cap.alternate_providers:
            for prov in cap.alternate_providers:
                if prov != step.args.get("_provider"):
                    consider(
                        RecoveryStrategy.SWITCH_PROVIDER, step.tool,
                        dict(step.args, _provider=prov), provider=prov,
                        cost_pts=cap.estimated_cost_pts, reason=f"switch_provider:{prov}",
                    )

        if diagnosis.switch_model_ok and cap and cap.alternate_models:
            for mod in cap.alternate_models:
                if mod != step.args.get("_model"):
                    consider(
                        RecoveryStrategy.SWITCH_MODEL, step.tool,
                        dict(step.args, _model=mod), model=mod,
                        cost_pts=cap.estimated_cost_pts, reason=f"switch_model:{mod}",
                    )

        if diagnosis.use_local_ok and (cap is None or cap.local_capable):
            consider(RecoveryStrategy.USE_LOCAL_CAPABILITY, step.tool, step.args, cost_pts=0.0, reason="local_capability")

        if not budget_exhausted and diagnosis.failure_class != FailureClass.LOGIN_EXPIRED:
            for alt in self.registry.alternatives_for(step.tool):
                if alt.has_side_effect and alt.requires_confirmation and not context.side_effect_confirmed:
                    continue
                consider(
                    RecoveryStrategy.SWITCH_PROVIDER, alt.name, step.args,
                    provider=alt.name, cost_pts=alt.estimated_cost_pts, reason=f"fallback_tool:{alt.name}",
                )

        if diagnosis.reformulate_ok and not budget_exhausted:
            reformed = TaskPlanner.reformulate_args(step.tool, step.args)
            if reformed is not None:
                consider(
                    RecoveryStrategy.REFORMULATE_QUERY, step.tool, reformed,
                    cost_pts=cap.estimated_cost_pts if cap else 0.0, reason="reformulate_query",
                )

        if diagnosis.retryable and step.idempotent and not budget_exhausted:
            consider(
                RecoveryStrategy.BOUNDED_RETRY, step.tool, step.args,
                cost_pts=cap.estimated_cost_pts if cap else 0.0, reason="bounded_transient_retry",
            )

        if candidates:
            candidates.sort(key=lambda item: (-item[0], item[1].strategy.value, item[1].provider, item[1].model))
            return candidates[0][1]

        if diagnosis.requires_user_input:
            return RecoveryAction(
                RecoveryStrategy.ASK_MINIMAL_CLARIFICATION,
                step.tool,
                reason=diagnosis.failure_class.value,
                user_message=f"Could not finish {step.tool} ({diagnosis.summary}). Please provide the missing detail or re-authenticate.",
            )

        return RecoveryAction(
            RecoveryStrategy.REPORT_LIMITATION,
            step.tool,
            reason=diagnosis.failure_class.value,
            user_message=f"Unable to complete {step.tool} right now ({diagnosis.summary}).",
        )


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    succeeded: bool
    value: object
    strategy_used: str
    attempts: int
    diagnosis: FailureDiagnosis | None
    user_message: str
    trace: tuple[dict, ...]


class RecoveryEngine:
    """Unified async orchestrator for execution, checkpoint resume, verification and bounded recovery."""

    _NON_BILLABLE_FAILURES = frozenset({
        FailureClass.PERMISSION_DENIED,
        FailureClass.INVALID_INPUT,
        FailureClass.MISSING_DEPENDENCY,
        FailureClass.BUDGET_EXHAUSTED,
    })

    def __init__(self, registry: ToolRegistry | None = None, experience: RecoveryExperienceStore | None = None):
        self.registry = registry or default_host_registry()
        self.experience = experience or RecoveryExperienceStore()
        self.planner = RecoveryPlanner(self.registry, self.experience)

    async def run_step(
        self,
        step: TaskStep,
        context: ExecutionContext,
        executors: dict,
        *,
        verifier=None,
    ) -> RecoveryOutcome:
        if context.is_step_done(step.step_id):
            cp = context.completed_steps[step.step_id]
            context.trace.append({"step": step.step_id, "event": "resumed_from_checkpoint", "tool": step.tool})
            return RecoveryOutcome(True, cp.output, RecoveryStrategy.RESUME_FROM_CHECKPOINT.value, 0, None, "", tuple(context.trace))

        cap = self.registry.get(step.tool)
        primary_cost = cap.estimated_cost_pts if cap else 0.0
        attempts = 0
        last_diagnosis: FailureDiagnosis | None = None

        primary_fn = executors.get("primary")
        if primary_fn is None:
            raise ValueError(f"Missing primary executor for {step.tool}")

        primary_sig = context.signature(step.step_id, step.tool, "primary", step.args)
        if not context.has_attempted(primary_sig):
            if primary_cost > 0 and not context.can_spend(primary_cost):
                last_diagnosis = FailureClassifier.classify(message="budget exhausted")
            else:
                context.record_attempt(primary_sig)
                attempts += 1
                started = float(context.clock())
                charged = False
                try:
                    if primary_cost > 0:
                        context.record_cost(primary_cost)
                        charged = True
                    timeout = min(cap.timeout_s if cap else 20.0, max(0.05, context.time_remaining_s()))
                    result = await asyncio.wait_for(primary_fn(step.args, context), timeout=timeout)
                    verdict = ResultVerifier.verify(context.user_goal, step.tool, result, args=step.args, custom_check=verifier)
                    if verdict.valid:
                        context.mark_step_done(step.step_id, step.tool, result, "primary")
                        context.trace.append({"step": step.step_id, "event": "primary_ok", "tool": step.tool})
                        return RecoveryOutcome(True, result, "primary", attempts, None, "", tuple(context.trace))
                    last_diagnosis = FailureClassifier.classify(verification_failure=verdict.failure_class, message=verdict.reason)
                except Exception as exc:
                    last_diagnosis = FailureClassifier.classify(exc)
                    if charged and last_diagnosis.failure_class in self._NON_BILLABLE_FAILURES:
                        context.record_cost(-primary_cost)
                context.trace.append({
                    "step": step.step_id,
                    "event": "primary_failed",
                    "tool": step.tool,
                    "failure_class": last_diagnosis.failure_class.value,
                    "elapsed_ms": round((float(context.clock()) - started) * 1000, 1),
                })

        handler_names = {k for k in executors if k != "primary"}
        while last_diagnosis is not None:
            action = self.planner.next_action(step, last_diagnosis, context, available_handlers=handler_names)
            if action.strategy in (RecoveryStrategy.REPORT_LIMITATION, RecoveryStrategy.ASK_MINIMAL_CLARIFICATION):
                context.trace.append({
                    "step": step.step_id,
                    "event": action.strategy.value,
                    "reason": action.reason,
                })
                return RecoveryOutcome(
                    False, None, action.strategy.value, attempts, last_diagnosis, action.user_message, tuple(context.trace)
                )

            sig = context.signature(
                step.step_id, action.target_tool, action.strategy.value, action.args,
                provider=action.provider, model=action.model,
            )
            if context.has_attempted(sig):
                return RecoveryOutcome(
                    False, None, RecoveryStrategy.REPORT_LIMITATION.value, attempts, last_diagnosis,
                    f"Stopped recovery for {step.tool} to avoid repeating failed paths.", tuple(context.trace),
                )
            context.record_attempt(sig)
            context.recoveries_used += 1
            attempts += 1

            fn = (
                executors.get(f"{action.strategy.value}:{action.provider}")
                or executors.get(f"{action.strategy.value}:{action.model}")
                or executors.get(f"tool:{action.target_tool}")
                or executors.get(action.strategy.value)
            )
            if fn is None:
                return RecoveryOutcome(
                    False, None, RecoveryStrategy.REPORT_LIMITATION.value, attempts, last_diagnosis,
                    f"No recovery handler available for {action.strategy.value}.", tuple(context.trace),
                )

            target_cap = self.registry.get(action.target_tool)
            action_cost = (
                0.0 if action.strategy in (RecoveryStrategy.USE_VALID_CACHE, RecoveryStrategy.USE_LOCAL_CAPABILITY)
                else (target_cap.estimated_cost_pts if target_cap else 0.0)
            )
            charged = False
            if action_cost > 0:
                context.record_cost(action_cost)
                charged = True

            started = float(context.clock())
            prior_failure = last_diagnosis.failure_class
            try:
                remaining_t = max(0.05, context.time_remaining_s())
                timeout = min(target_cap.timeout_s if target_cap else 20.0, remaining_t)
                result = await asyncio.wait_for(fn(action.args, context), timeout=timeout)
                elapsed_ms = (float(context.clock()) - started) * 1000.0
                verdict = ResultVerifier.verify(context.user_goal, action.target_tool, result, args=action.args, custom_check=verifier)
                if verdict.valid:
                    self.experience.record(step.tool, prior_failure, action.strategy, True, elapsed_ms=elapsed_ms)
                    context.mark_step_done(step.step_id, action.target_tool, result, action.strategy.value)
                    context.trace.append({
                        "step": step.step_id,
                        "event": "recovered",
                        "strategy": action.strategy.value,
                        "target_tool": action.target_tool,
                        "provider": action.provider,
                        "model": action.model,
                    })
                    return RecoveryOutcome(True, result, action.strategy.value, attempts, None, "", tuple(context.trace))
                self.experience.record(step.tool, prior_failure, action.strategy, False, elapsed_ms=elapsed_ms)
                last_diagnosis = FailureClassifier.classify(verification_failure=verdict.failure_class, message=verdict.reason)
            except Exception as exc:
                elapsed_ms = (float(context.clock()) - started) * 1000.0
                self.experience.record(step.tool, prior_failure, action.strategy, False, elapsed_ms=elapsed_ms)
                last_diagnosis = FailureClassifier.classify(exc)
                if charged and last_diagnosis.failure_class in self._NON_BILLABLE_FAILURES:
                    context.record_cost(-action_cost)
            context.trace.append({
                "step": step.step_id,
                "event": "recovery_attempt_failed",
                "strategy": action.strategy.value,
                "failure_class": last_diagnosis.failure_class.value,
            })

        return RecoveryOutcome(
            False, None, RecoveryStrategy.REPORT_LIMITATION.value, attempts, last_diagnosis,
            f"Unable to complete {step.tool}.", tuple(context.trace),
        )

    async def execute_plan(
        self,
        steps: list[TaskStep],
        context: ExecutionContext,
        step_executors: dict[str, dict],
        *,
        verifiers: dict | None = None,
    ) -> RecoveryOutcome:
        verifiers = verifiers or {}
        last_outcome = None
        for step in steps:
            if any(not context.is_step_done(dep) for dep in step.depends_on):
                return RecoveryOutcome(
                    False, None, RecoveryStrategy.REPORT_LIMITATION.value, 0,
                    FailureClassifier.classify(message="missing prerequisite step"),
                    f"Cannot run {step.step_id}: prerequisite step did not complete.", tuple(context.trace),
                )
            outcome = await self.run_step(
                step, context, step_executors[step.step_id], verifier=verifiers.get(step.step_id)
            )
            last_outcome = outcome
            if not outcome.succeeded and not step.optional:
                return outcome
        return last_outcome or RecoveryOutcome(True, None, "primary", 0, None, "", tuple(context.trace))
