"""Pub/Sub trigger: wait on a GCP Pub/Sub subscription for a log date, then run the diagnostic for that date.

Run ``python -m agent.pubsub_trigger`` as a long-running worker (Compute Engine/systemd, GKE, or Cloud Run with
CPU always allocated and min-instances=1). It pulls **one message at a time**, reads the date(s) in it and runs the
configured pipeline command once per date. ``python -m agent.pubsub_trigger --date 2026-11-05`` runs one date
locally through the same path, without Pub/Sub.

Which date is run:

* **publish time - 1 day** (default): a message without a date -- body ``{}``, a JSON object without a date
  key, or attributes only -- runs the day before the message's Pub/Sub publish time, taken in
  ``MONGODB_LOG_DIAG_TIMEZONE``. Publish time never changes on redelivery, so a retry after midnight or a
  message that waited in the subscription still runs the same day. ``PUBSUB_DATE_OFFSET_DAYS`` changes the 1.
* an explicit date in the message wins (backfill / re-run; an attribute wins over the body):
  ``{"date": "2026-11-05"}``, ``{"log_date": ...}``, ``{"dates": [...]}``, plain text ``2026-11-05`` or
  attribute ``date=2026-11-05``. ``PUBSUB_DATE_SOURCE=publish_time`` ignores them and always uses publish time.
* ``today`` / ``yesterday`` are relative to the publish date (so ``yesterday`` = publish time - 1 day).

``"force": true`` (or attribute ``force=true``) re-runs a date that already completed.

Acknowledgement:

* invalid message (no date, bad format, future date, older than ``PUBSUB_MAX_AGE_DAYS``): **ack** + error log,
  never retried;
* date already completed: skipped, **ack**;
* run failed, timed out or interrupted by shutdown: **nack**, so the subscription retry policy and its
  dead-letter topic apply;
* every date of the message completed: **ack**.

Pub/Sub delivers at least once. The marker ``gs://$MONGODB_LOG_DIAG_BUCKET/$MONGODB_LOG_DIAG_RESULTS_PREFIX/
pubsub-runs/<date>.json`` is claimed with a GCS generation precondition, so a duplicate delivery or a second
worker never runs the same date twice; a ``running`` claim older than ``PUBSUB_MAX_RUN_MINUTES`` + 15 minutes
(crashed worker) is taken over.

Settings (environment variables, all ``MONGODB_LOG_DIAG_`` prefixed):

================================  ==========================================================================
``PUBSUB_SUBSCRIPTION``           required; ``projects/<p>/subscriptions/<s>`` or ``<s>`` + ``PUBSUB_PROJECT``
                                  (fallback ``GOOGLE_CLOUD_PROJECT``)
``PUBSUB_RUN_COMMAND``            command run per date, ``{date}`` is replaced (no shell); the date is also in
                                  ``MONGODB_LOG_DIAG_RUN_DATE`` -- *or* --
``PUBSUB_RUN_CALLABLE``           ``module:function`` called in-process with the date string
``PUBSUB_DATE_SOURCE``            ``auto`` (message date if present, else publish time - offset) or
                                  ``publish_time`` (always publish time - offset)
``PUBSUB_DATE_OFFSET_DAYS``       1; days subtracted from the publish date
``PUBSUB_MAX_RUN_MINUTES``        180; the command is stopped after it and the message nacked
``PUBSUB_MAX_AGE_DAYS``           90; older dates are rejected
``PUBSUB_SKIP_COMPLETED``         true; a completed date is not run again unless the message has ``force``
``PUBSUB_MARKERS``                ``gcs`` (default when ``BUCKET`` is set) or ``off``
``BUCKET``, ``RESULTS_PREFIX``    marker location (already in the deployment file)
``TIMEZONE``                      zone of the publish date, ``today`` and ``yesterday`` (default UTC)
================================  ==========================================================================

Needs ``google-cloud-pubsub>=2.10`` and ``google-cloud-storage``; the service account needs
``roles/pubsub.subscriber`` on the subscription and object create/read on the bucket (the agent already writes
its reports there).
"""
from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import re
import shlex
import signal
import socket
import subprocess
import threading
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .common import logger
from .notifications import _bool, _int

ENV = "MONGODB_LOG_DIAG_"
MAX_DATES = 31
STALE_GRACE_MINUTES = 15
WORKER = f"{socket.gethostname()}:{os.getpid()}"
_RELATIVE = {"today": 0, "yesterday": 1}
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")
_SUBSCRIPTION = re.compile(r"projects/[^/\s]+/subscriptions/[^/\s]+")


class InvalidMessage(ValueError):
    """The message cannot be turned into a valid date: ack it, retrying would not help."""


class RunFailed(RuntimeError):
    """The pipeline run failed or timed out: nack, the subscription retries."""


class Interrupted(RuntimeError):
    """The worker is shutting down: the run was stopped and the message is nacked."""


# --------------------------------------------------------------------------- configuration
def settings(env=None) -> dict:
    env = os.environ if env is None else env
    get = lambda key, default="": str(env.get(ENV + key) or default).strip()  # noqa: E731
    sub = get("PUBSUB_SUBSCRIPTION")
    if not sub:
        raise ValueError("MONGODB_LOG_DIAG_PUBSUB_SUBSCRIPTION is required")
    if not sub.startswith("projects/"):
        project = get("PUBSUB_PROJECT") or str(env.get("GOOGLE_CLOUD_PROJECT") or "").strip()
        if not project:
            raise ValueError("a short PUBSUB_SUBSCRIPTION name needs MONGODB_LOG_DIAG_PUBSUB_PROJECT "
                             "(or use projects/<project>/subscriptions/<name>)")
        sub = f"projects/{project}/subscriptions/{sub}"
    if not _SUBSCRIPTION.fullmatch(sub):
        raise ValueError(f"PUBSUB_SUBSCRIPTION must look like projects/<p>/subscriptions/<s>, got {sub!r}")
    command, target = get("PUBSUB_RUN_COMMAND"), get("PUBSUB_RUN_CALLABLE")
    if bool(command) == bool(target):
        raise ValueError("set exactly one of MONGODB_LOG_DIAG_PUBSUB_RUN_COMMAND or MONGODB_LOG_DIAG_PUBSUB_RUN_CALLABLE")
    if target and not re.fullmatch(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*", target):
        raise ValueError("PUBSUB_RUN_CALLABLE must be module:function")
    tz = get("TIMEZONE", "UTC")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"MONGODB_LOG_DIAG_TIMEZONE {tz!r} is not a known time zone") from None
    s = {"subscription": sub, "command": command, "callable": target, "timezone": tz,
         "max_run_minutes": _int(get("PUBSUB_MAX_RUN_MINUTES"), 180),
         "max_age_days": _int(get("PUBSUB_MAX_AGE_DAYS"), 90),
         "date_source": get("PUBSUB_DATE_SOURCE").lower() or "auto",
         "date_offset_days": _int(get("PUBSUB_DATE_OFFSET_DAYS"), 1),
         "skip_completed": _bool(get("PUBSUB_SKIP_COMPLETED"), True),
         "bucket": get("BUCKET"), "results_prefix": get("RESULTS_PREFIX"),
         "markers": get("PUBSUB_MARKERS").lower() or ("gcs" if get("BUCKET") else "off")}
    if s["max_run_minutes"] <= 0 or s["max_age_days"] < 0:
        raise ValueError("PUBSUB_MAX_RUN_MINUTES must be > 0 and PUBSUB_MAX_AGE_DAYS >= 0")
    if s["date_source"] not in {"auto", "publish_time"}:
        raise ValueError("MONGODB_LOG_DIAG_PUBSUB_DATE_SOURCE must be auto or publish_time")
    if not 0 <= s["date_offset_days"] <= s["max_age_days"]:
        raise ValueError("PUBSUB_DATE_OFFSET_DAYS must be between 0 and PUBSUB_MAX_AGE_DAYS")
    if s["markers"] not in {"gcs", "off"}:
        raise ValueError("MONGODB_LOG_DIAG_PUBSUB_MARKERS must be gcs or off")
    if s["markers"] == "gcs" and not s["bucket"]:
        raise ValueError("PUBSUB_MARKERS=gcs needs MONGODB_LOG_DIAG_BUCKET")
    return s


def today_in(s: dict) -> date:
    return datetime.now(ZoneInfo(s["timezone"])).date()


def publish_datetime(value) -> datetime | None:
    """Pub/Sub ``message.publish_time`` (tz-aware datetime, protobuf Timestamp or RFC 3339 text) in UTC."""
    if value is None:
        return None
    if hasattr(value, "ToDatetime"):  # protobuf Timestamp
        value = value.ToDatetime()
    elif isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def publish_date(published: datetime | None, s: dict) -> date | None:
    return published.astimezone(ZoneInfo(s["timezone"])).date() if published else None


# --------------------------------------------------------------------------- message parsing
def resolve_date(value, s: dict, today: date, reference: date | None = None) -> str:
    """Validate one date; ``today``/``yesterday`` are relative to ``reference`` (the publish date)."""
    text = str(value if value is not None else "").strip().lower()
    if text in _RELATIVE:
        day = (reference or today) - timedelta(days=_RELATIVE[text])
    elif _ISO.fullmatch(text):
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise InvalidMessage(f"not a calendar date: {text!r}") from None
    else:
        raise InvalidMessage(f"expected YYYY-MM-DD, today or yesterday, got {str(value)[:40]!r}")
    if day > today:
        raise InvalidMessage(f"{day} is in the future (today is {today} in {s['timezone']})")
    if (today - day).days > s["max_age_days"]:
        raise InvalidMessage(f"{day} is older than PUBSUB_MAX_AGE_DAYS={s['max_age_days']}")
    return day.isoformat()


def parse_message(data, attributes: dict | None, s: dict, today: date | None = None,
                  published: datetime | None = None) -> tuple[list[str], bool]:
    """``(sorted unique dates, force)`` from a message; raises ``InvalidMessage``.

    Without a date in the message (or with ``PUBSUB_DATE_SOURCE=publish_time``) the date is the publish date
    in ``MONGODB_LOG_DIAG_TIMEZONE`` minus ``PUBSUB_DATE_OFFSET_DAYS``.
    """
    today = today or today_in(s)
    reference = publish_date(published, s) or today
    attrs = {str(k).lower(): v for k, v in (attributes or {}).items()}
    text = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data or "")
    text = text.strip()
    body = None
    if text:
        try:
            body = json.loads(text)
        except ValueError:
            body = text
    force = _bool(attrs.get("force")) or (isinstance(body, dict) and _bool(body.get("force")))
    from_publish = [(reference - timedelta(days=s["date_offset_days"])).isoformat()]
    explicit = bool(attrs.get("date")) or (isinstance(body, dict) and any(k in body for k in ("dates", "date", "log_date"))) \
        or (body is not None and not isinstance(body, dict))
    if s["date_source"] == "publish_time" or not explicit:
        if explicit:
            logger.info("PUBSUB_DATE_SOURCE=publish_time: date in the message ignored")
        if published is None:
            logger.warning("Message has no publish time; using the current date instead")
        raw = from_publish
    elif attrs.get("date"):
        raw = [attrs["date"]]
    elif isinstance(body, dict):
        if "dates" in body:
            if not isinstance(body["dates"], list) or not body["dates"]:
                raise InvalidMessage('"dates" must be a non-empty list')
            raw = body["dates"]
        else:
            value = body.get("date") or body.get("log_date")
            if not value:
                raise InvalidMessage('"date" / "log_date" is empty')
            raw = [value]
    elif isinstance(body, (str, int, float)) and str(body).strip():
        raw = [body]
    else:
        raise InvalidMessage("message body must be a date, a JSON object or empty")
    dates = sorted({resolve_date(v, s, today, reference) for v in raw})
    if len(dates) > MAX_DATES:
        raise InvalidMessage(f"at most {MAX_DATES} dates per message, got {len(dates)}")
    return dates, bool(force)


# --------------------------------------------------------------------------- runners
class CommandRunner:
    """Runs the pipeline as a child process (stdout/stderr inherited, so they reach Cloud Logging)."""

    def __init__(self, command: str, timeout_s: int, popen=subprocess.Popen, poll_s: float = 5.0):
        self.command, self.timeout_s, self.popen, self.poll_s = command, timeout_s, popen, poll_s

    def run(self, log_date: str, stop: threading.Event) -> None:
        args = [a.replace("{date}", log_date) for a in shlex.split(self.command)]
        env = {**os.environ, ENV + "RUN_DATE": log_date, ENV + "TRIGGER": "pubsub"}
        try:
            proc = self.popen(args, env=env)
        except OSError as exc:
            raise RunFailed(f"cannot start {args[0]!r}: {exc}") from None
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                code = proc.wait(timeout=self.poll_s)
                break
            except subprocess.TimeoutExpired:
                if stop.is_set():
                    self._end(proc)
                    raise Interrupted("worker is shutting down") from None
                if time.monotonic() > deadline:
                    self._end(proc)
                    raise RunFailed(f"timed out after {self.timeout_s // 60} minutes") from None
        if code != 0:
            raise RunFailed(f"command exited with code {code}")

    @staticmethod
    def _end(proc) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class CallableRunner:
    """Calls ``module:function(log_date)`` in-process (no timeout or interruption: prefer the command)."""

    def __init__(self, target: str):
        module, _, name = target.partition(":")
        self.func = getattr(importlib.import_module(module), name)

    def run(self, log_date: str, stop: threading.Event) -> None:
        try:
            self.func(log_date)
        except Exception as exc:
            raise RunFailed(f"{type(exc).__name__}: {str(exc)[:300]}") from exc


def make_runner(s: dict):
    if s["command"]:
        return CommandRunner(s["command"], s["max_run_minutes"] * 60)
    return CallableRunner(s["callable"])


# --------------------------------------------------------------------------- run markers
class NoMarkers:
    def get(self, log_date):
        return None, 0

    def put(self, log_date, data, if_generation_match=None) -> bool:
        return True


class GcsMarkers:
    """``pubsub-runs/<date>.json`` under the results prefix; ``put`` with a generation is an atomic claim."""

    def __init__(self, bucket: str, prefix: str = "", client=None):
        if client is None:
            from google.cloud import storage
            client = storage.Client()
        self.bucket, self.prefix = client.bucket(bucket), prefix.strip("/")

    def name(self, log_date: str) -> str:
        return "/".join(p for p in (self.prefix, "pubsub-runs", f"{log_date}.json") if p)

    def get(self, log_date):
        blob = self.bucket.get_blob(self.name(log_date))
        if blob is None:
            return None, 0
        return json.loads(blob.download_as_text()), blob.generation

    def put(self, log_date, data, if_generation_match=None) -> bool:
        kwargs = {} if if_generation_match is None else {"if_generation_match": if_generation_match}
        try:
            self.bucket.blob(self.name(log_date)).upload_from_string(
                json.dumps(data, indent=2, sort_keys=True), content_type="application/json", **kwargs)
        except Exception as exc:
            if type(exc).__name__ == "PreconditionFailed":  # google.api_core.exceptions.PreconditionFailed
                return False
            raise
        return True


def make_markers(s: dict):
    return GcsMarkers(s["bucket"], s["results_prefix"]) if s["markers"] == "gcs" else NoMarkers()


# --------------------------------------------------------------------------- processing
def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stale(marker: dict, s: dict) -> bool:
    try:
        started = datetime.fromisoformat(str(marker.get("started_at")).replace("Z", "+00:00"))
    except ValueError:
        return True
    limit = timedelta(minutes=s["max_run_minutes"] + STALE_GRACE_MINUTES)
    return datetime.now(timezone.utc) - started > limit


def _safe(action: str, func, default):
    try:
        return func()
    except Exception as exc:  # a marker problem must not block the report itself
        logger.warning("Run marker %s failed (%s: %s); continuing without it", action, type(exc).__name__,
                       str(exc)[:200])
        return default


def process_dates(dates: list[str], force: bool, s: dict, runner, markers, stop: threading.Event,
                  meta: dict | None = None) -> str:
    """Run every date in order. Returns ``done``, ``failed``, ``busy`` or ``interrupted``."""
    meta = dict(meta or {})
    for log_date in dates:
        if stop.is_set():
            return "interrupted"
        marker, generation = _safe("read", lambda d=log_date: markers.get(d), (None, None))
        status = (marker or {}).get("status")
        if status == "done" and s["skip_completed"] and not force:
            logger.info("Date %s already completed at %s; skipped (send force=true to re-run)", log_date,
                        marker.get("finished_at"))
            continue
        if status == "running" and not _stale(marker, s):
            logger.info("Date %s is being run by %s since %s; message returned", log_date, marker.get("worker"),
                        marker.get("started_at"))
            return "busy"
        record = {"date": log_date, "status": "running", "worker": WORKER, "started_at": _now(),
                  "force": force, **meta}
        if not _safe("claim", lambda: markers.put(log_date, record, if_generation_match=generation), True):
            logger.info("Date %s was claimed by another worker; message returned", log_date)
            return "busy"
        started = time.monotonic()
        logger.info("Running diagnostic for %s (message %s published %s, attempt %s)", log_date,
                    meta.get("message_id"), meta.get("publish_time"), meta.get("delivery_attempt"))
        outcome, error = "done", None
        try:
            runner.run(log_date, stop)
        except Interrupted as exc:
            outcome, error = "interrupted", str(exc)
        except Exception as exc:
            outcome, error = "failed", str(exc)[:500]
        record.update(status=outcome, finished_at=_now(), duration_seconds=round(time.monotonic() - started, 1))
        if error:
            record["error"] = error
        _safe("write", lambda: markers.put(log_date, record), True)
        if outcome != "done":
            logger.error("Diagnostic for %s %s: %s", log_date, outcome, error)
            return outcome
        logger.info("Diagnostic for %s done in %.0f s", log_date, record["duration_seconds"])
    return "done"


def handle_message(message, s: dict, runner, markers, stop: threading.Event, today: date | None = None) -> str:
    """Pub/Sub callback: parse, run, then ack (done/skipped/invalid) or nack (failed/busy/interrupted)."""
    published = publish_datetime(getattr(message, "publish_time", None))
    meta = {"message_id": getattr(message, "message_id", None),
            "delivery_attempt": getattr(message, "delivery_attempt", None),
            "publish_time": published.strftime("%Y-%m-%dT%H:%M:%SZ") if published else None}
    try:
        dates, force = parse_message(message.data, dict(message.attributes or {}), s, today, published)
    except InvalidMessage as exc:
        logger.error("Pub/Sub message %s rejected and acknowledged: %s", meta["message_id"], exc)
        message.ack()
        return "invalid"
    try:
        outcome = process_dates(dates, force, s, runner, markers, stop, meta)
    except Exception:
        logger.exception("Unexpected error for message %s", meta["message_id"])
        outcome = "failed"
    (message.ack if outcome == "done" else message.nack)()
    return outcome


# --------------------------------------------------------------------------- worker
def run_worker(s: dict, runner, markers, subscriber=None, flow_control=None, install_signals: bool = True) -> int:
    """Streaming pull, one message at a time, until SIGTERM/SIGINT. Returns the process exit code."""
    if subscriber is None or flow_control is None:
        from google.cloud import pubsub_v1
        subscriber = subscriber or pubsub_v1.SubscriberClient()
        # The client keeps extending the lease of the message being processed up to this duration.
        flow_control = flow_control or pubsub_v1.types.FlowControl(
            max_messages=1, max_lease_duration=(s["max_run_minutes"] + STALE_GRACE_MINUTES) * 60)
    stop = threading.Event()
    future = subscriber.subscribe(s["subscription"], callback=lambda m: handle_message(m, s, runner, markers, stop),
                                  flow_control=flow_control, await_callbacks_on_shutdown=True)

    def shutdown(signum, _frame):
        logger.info("Signal %s received: stopping (a run in progress is stopped and its message returned)", signum)
        stop.set()
        future.cancel()

    if install_signals:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, shutdown)
    logger.info("Waiting for dates on %s (one run at a time, max %d min per run)", s["subscription"],
                s["max_run_minutes"])
    code = 0
    try:
        future.result()
    except Exception as exc:  # CancelledError after shutdown(); anything else is a subscriber failure
        if not stop.is_set():
            logger.error("Pub/Sub subscriber stopped: %s: %s", type(exc).__name__, str(exc)[:300])
            code = 1
    finally:
        stop.set()
        try:
            subscriber.close()
        except Exception:
            pass
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--date", help="run one date (YYYY-MM-DD, today, yesterday) without Pub/Sub, then exit")
    parser.add_argument("--force", action="store_true", help="with --date: re-run even if already completed")
    args = parser.parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    env = dict(os.environ)
    if args.date:  # the subscription is not used for a local run
        env.setdefault(ENV + "PUBSUB_SUBSCRIPTION", "projects/local/subscriptions/local")
    try:
        s = settings(env)
        runner, markers = make_runner(s), make_markers(s)
    except (ValueError, ImportError, AttributeError) as exc:
        logger.error("Pub/Sub trigger configuration: %s", exc)
        return 2
    if args.date:
        try:
            dates, _ = parse_message(args.date, {}, s)
        except InvalidMessage as exc:
            logger.error("%s", exc)
            return 2
        return 0 if process_dates(dates, args.force, s, runner, markers, threading.Event(),
                                  {"message_id": "cli"}) == "done" else 1
    return run_worker(s, runner, markers)


if __name__ == "__main__":
    raise SystemExit(main())
