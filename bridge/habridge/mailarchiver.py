"""Mail-Archiver plugin: archive health from Mail-Archiver's Prometheus metrics endpoint
(`/api/v1/metrics`, which needs `Api__Enabled=true`, `Metrics__Enabled=true` and an
administrator's API key), plus an optional check on a folder of backup files.

Entities on the host's device:

- Server (connectivity): the metrics endpoint answers, the database is up and the
  metrics snapshot is fresh.
- Archived emails, Originals missing, Sync failures (since Mail-Archiver last started).
- Last sync: the oldest "last successful sync" among the enabled accounts, with every
  account in the attributes.
- Sync stale (problem): an enabled account hasn't synced within `sync_stale_hours`, has
  never synced, or no account is enabled. Judged from the last sync times the bridge has
  seen, so it also turns on when Mail-Archiver itself stays unreachable.
- Last backup and Backup stale (problem), only with a `backup` section: the newest file
  matching `pattern` in `dir`, and whether it is older than `stale_hours`.

Config section "mailarchiver":
  url               default http://127.0.0.1:5000
  api_key           required: an administrator's API key
  poll_seconds      default 300 (Mail-Archiver rebuilds its metrics every 5 minutes)
  sync_stale_hours  default 24
  backup            optional: {"dir": "...", "pattern": "*.dump", "stale_hours": 192}
"""
import copy
import fnmatch
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from .core import Plugin
from .util import clean

log = logging.getLogger("habridge.mailarchiver")

LINE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)(?:\s+-?\d+)?\s*$")
LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')
# The metrics snapshot is rebuilt every few minutes; older than this means it has stopped.
SNAPSHOT_STALE_SECONDS = 30 * 60


def utcnow():
    return datetime.now(timezone.utc)


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _unescape(v):
    return re.sub(r"\\(.)", lambda m: {"n": "\n"}.get(m.group(1), m.group(1)), v)


def parse_metrics(text):
    """Prometheus text format -> {name: [(labels dict, float)]}. Unparsable lines are skipped."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = LINE_RE.match(line)
        if not m:
            continue
        name, labels, value = m.group(1), m.group(2) or "", m.group(3)
        try:
            v = float(value)
        except ValueError:
            continue
        out.setdefault(name, []).append(({k: _unescape(val) for k, val in LABEL_RE.findall(labels)}, v))
    return out


def one(metrics, name, default=None):
    vals = metrics.get(name)
    return vals[0][1] if vals else default


class MailArchiverMonitor:
    """Publishes Mail-Archiver health entities. publish(topic, payload, retain) and
    log(level, msg) come from the bridge; state is kept under state["mailarchiver"]."""

    def __init__(self, cfg, base, device, origin, publish, log, state, save_state, avail_topic=None):
        self.cfg = cfg
        self.base = base
        self.avail_topic = avail_topic or f"{base}/availability"
        self.device = device
        self.origin = origin
        self.publish = publish
        self.log = log
        self.state = state.setdefault("mailarchiver", {})
        self.save_state = save_state
        self.lock = threading.RLock()
        self.url = cfg.get("url", "http://127.0.0.1:5000").rstrip("/")
        self.key = cfg.get("api_key", "")
        self.stale_seconds = float(cfg.get("sync_stale_hours", 24)) * 3600
        b = cfg.get("backup") or {}
        self.backup_dir = b.get("dir") or None
        self.backup_pattern = b.get("pattern", "*")
        self.backup_stale_seconds = float(b.get("stale_hours", 192)) * 3600
        self._server_ok = None
        self._last = {}  # topic -> payload, for republish
        self.state.setdefault("accounts", {})  # id -> {name, enabled, last_sync (unix) or None}

    # ---------------- discovery ----------------
    def _t(self, *parts):
        return "/".join([self.base, "mailarchiver"] + list(parts))

    def _common(self, obj, name, default_entity_id, icon=None):
        c = {
            "name": name,
            "unique_id": f"{self.base}_ha_mailarchiver_{obj}",
            "default_entity_id": default_entity_id,
            "availability_topic": self.avail_topic,
            "device": self.device,
            "origin": self.origin,
        }
        if icon:
            c["icon"] = icon
        return c

    def discovery(self):
        b = self.base
        node = f"{b}_ha"
        out = []

        def add(component, obj, cfg):
            out.append((f"homeassistant/{component}/{node}/mailarchiver_{obj}/config", cfg))

        c = self._common("server", "Server", f"binary_sensor.{b}_server", "mdi:email-multiple")
        c.update(state_topic=self._t("server", "state"), device_class="connectivity",
                 json_attributes_topic=self._t("server", "attributes"))
        add("binary_sensor", "server", c)

        c = self._common("emails", "Archived emails", f"sensor.{b}_archived_emails", "mdi:email-multiple-outline")
        c.update(state_topic=self._t("emails", "state"), state_class="measurement", unit_of_measurement="emails",
                 json_attributes_topic=self._t("emails", "attributes"))
        add("sensor", "emails", c)

        c = self._common("originals_missing", "Originals missing", f"sensor.{b}_originals_missing", "mdi:file-alert")
        c.update(state_topic=self._t("originals", "state"), state_class="measurement",
                 json_attributes_topic=self._t("originals", "attributes"))
        add("sensor", "originals_missing", c)

        c = self._common("sync_failures", "Sync failures", f"sensor.{b}_sync_failures", "mdi:sync-alert")
        c.update(state_topic=self._t("sync_failures", "state"), state_class="total_increasing",
                 json_attributes_topic=self._t("sync_failures", "attributes"))
        add("sensor", "sync_failures", c)

        c = self._common("last_sync", "Last sync", f"sensor.{b}_last_sync", "mdi:email-sync")
        c.update(state_topic=self._t("sync", "last"), device_class="timestamp",
                 json_attributes_topic=self._t("sync", "attributes"))
        add("sensor", "last_sync", c)

        c = self._common("sync_stale", "Sync stale", f"binary_sensor.{b}_sync_stale", "mdi:email-sync-outline")
        c.update(state_topic=self._t("sync", "stale"), device_class="problem",
                 json_attributes_topic=self._t("sync", "attributes"))
        add("binary_sensor", "sync_stale", c)

        if self.backup_dir:
            c = self._common("last_backup", "Last backup", f"sensor.{b}_last_backup", "mdi:database-check")
            c.update(state_topic=self._t("backup", "last"), device_class="timestamp",
                     json_attributes_topic=self._t("backup", "attributes"))
            add("sensor", "last_backup", c)

            c = self._common("backup_stale", "Backup stale", f"binary_sensor.{b}_backup_stale", "mdi:database-alert")
            c.update(state_topic=self._t("backup", "stale"), device_class="problem",
                     json_attributes_topic=self._t("backup", "attributes"))
            add("binary_sensor", "backup_stale", c)
        return out

    # ---------------- publishing ----------------
    def _pub(self, topic, payload):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(clean(payload) if isinstance(payload, dict) else payload)
        self._last[topic] = payload
        self.publish(topic, payload, True)

    def republish(self):
        for topic, payload in list(self._last.items()):
            self.publish(topic, payload, True)

    # ---------------- API ----------------
    def _get_metrics(self):
        req = urllib.request.Request(self.url + "/api/v1/metrics",
                                     headers={"Authorization": f"Bearer {self.key}", "Accept": "text/plain"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # LAN only, never a proxy
        with opener.open(req, timeout=15) as r:
            return r.read().decode("utf-8", "replace")

    # ---------------- polling ----------------
    def poll(self, now=None):
        now = time.time() if now is None else now
        error = None
        metrics = None
        try:
            metrics = parse_metrics(self._get_metrics())
        except urllib.error.HTTPError as e:
            hint = {401: " (check the API key)", 403: " (the API key must belong to an administrator)",
                    404: " (set Api__Enabled=true and Metrics__Enabled=true)"}.get(e.code, "")
            error = f"HTTP {e.code}{hint}"
        except (urllib.error.URLError, OSError, ValueError) as e:
            error = str(getattr(e, "reason", e))

        with self.lock:
            if metrics is not None:
                self._update(metrics, now)
            self._publish_sync(now)
            server_attrs = self._server_attrs(metrics, error, now)
        ok = server_attrs.pop("_ok")
        self._pub(self._t("server", "state"), "ON" if ok else "OFF")
        self._pub(self._t("server", "attributes"), server_attrs)
        if not ok and (self._server_ok is not False):
            self.log("warning", f"Mail-Archiver unhealthy: {server_attrs.get('last_error') or 'see attributes'}")
        self._server_ok = ok
        if self.backup_dir:
            self._publish_backup(now)
        self.save_state()

    def _update(self, m, now):
        """Accounts and counters from one scrape."""
        accounts = {}
        for labels, v in m.get("mailarchiver_account_never_synced", []):
            aid = labels.get("account_id")
            if aid is None:
                continue
            accounts[aid] = {"name": labels.get("account") or aid, "enabled": labels.get("enabled") == "true",
                             "last_sync": None if v == 1 else self.state["accounts"].get(aid, {}).get("last_sync")}
        for labels, v in m.get("mailarchiver_account_last_sync_timestamp_seconds", []):
            aid = labels.get("account_id")
            if aid is None:
                continue
            a = accounts.setdefault(aid, {"name": labels.get("account") or aid,
                                          "enabled": labels.get("enabled") == "true"})
            a["last_sync"] = v
        if accounts or one(m, "mailarchiver_metrics_ready") == 1:
            self.state["accounts"] = accounts

        emails = one(m, "mailarchiver_emails")
        raw = one(m, "mailarchiver_raw_messages")
        if emails is not None:
            self._pub(self._t("emails", "state"), str(int(emails)))
            self._pub(self._t("emails", "attributes"), {"originals_stored": int(raw) if raw is not None else None})
        missing = one(m, "mailarchiver_raw_messages_missing")
        if missing is not None:
            raw_fail = {l.get("reason", "?"): int(v) for l, v in m.get("mailarchiver_raw_message_failures_total", [])}
            self._pub(self._t("originals", "state"), str(int(missing)))
            self._pub(self._t("originals", "attributes"), {
                "originals_enabled": one(m, "mailarchiver_raw_messages_enabled") == 1,
                "store_failures_since_start": raw_fail})
        fails = {l.get("reason", "?"): int(v) for l, v in m.get("mailarchiver_sync_failures_total", [])}
        self._pub(self._t("sync_failures", "state"), str(sum(fails.values())))
        self._pub(self._t("sync_failures", "attributes"), {"by_reason": fails,
                                                           "note": "Counted since Mail-Archiver last started"})

    def _publish_sync(self, now):
        accts = self.state.get("accounts", {})
        enabled = {aid: a for aid, a in accts.items() if a.get("enabled")}
        rows, stale_names = [], []
        for aid, a in sorted(accts.items(), key=lambda kv: kv[1].get("name") or kv[0]):
            ls = a.get("last_sync")
            age = (now - ls) if ls else None
            is_stale = a.get("enabled") and (ls is None or age > self.stale_seconds)
            if is_stale:
                stale_names.append(a.get("name") or aid)
            rows.append({"account": a.get("name") or aid, "enabled": bool(a.get("enabled")),
                         "last_sync": iso(ls) if ls else "never",
                         "age_minutes": int(age // 60) if age is not None else None, "stale": bool(is_stale)})
        known = [a.get("last_sync") for a in enabled.values()]
        oldest = None if (not known or any(v is None for v in known)) else min(known)
        stale = bool(stale_names) or not enabled
        attrs = {"accounts": rows, "stale_after_hours": round(self.stale_seconds / 3600, 2),
                 "stale_accounts": stale_names}
        if not enabled:
            attrs["note"] = "No enabled account" if accts else "No account data yet"
        self._pub(self._t("sync", "last"), iso(oldest) if oldest else "None")
        self._pub(self._t("sync", "stale"), "ON" if stale else "OFF")
        self._pub(self._t("sync", "attributes"), attrs)

    def _server_attrs(self, m, error, now):
        attrs = {"url": self.url, "checked": iso(now), "last_error": error or ""}
        if m is None:
            attrs["_ok"] = False
            return attrs
        refreshed = one(m, "mailarchiver_metrics_refresh_timestamp_seconds")
        db_up = one(m, "mailarchiver_db_up") == 1
        ready = one(m, "mailarchiver_metrics_ready") == 1
        fresh = refreshed is not None and now - refreshed < SNAPSHOT_STALE_SECONDS
        problems = []
        if not db_up:
            problems.append("database unreachable")
        if not ready:
            problems.append("metrics not ready yet")
        elif not fresh:
            problems.append("metrics snapshot not refreshed for 30 minutes")
        accts = {l.get("state", "?"): int(v) for l, v in m.get("mailarchiver_accounts", [])}
        attrs.update(database="up" if db_up else "down", metrics_refreshed=iso(refreshed) if refreshed else None,
                     accounts=accts, last_error="; ".join(problems))
        attrs["_ok"] = db_up and ready and fresh
        return attrs

    def _publish_backup(self, now):
        attrs = {"dir": self.backup_dir, "pattern": self.backup_pattern,
                 "stale_after_hours": round(self.backup_stale_seconds / 3600, 2)}
        newest = None
        try:
            names = [n for n in os.listdir(self.backup_dir) if fnmatch.fnmatch(n, self.backup_pattern)]
            files = []
            for n in names:
                p = os.path.join(self.backup_dir, n)
                if os.path.isfile(p):
                    st = os.stat(p)
                    files.append((st.st_mtime, n, st.st_size))
            attrs["files"] = len(files)
            if files:
                newest = max(files)
                attrs.update(newest=newest[1], size_bytes=newest[2])
        except OSError as e:
            attrs["error"] = str(e)
        stale = newest is None or now - newest[0] > self.backup_stale_seconds
        self._pub(self._t("backup", "last"), iso(newest[0]) if newest else "None")
        self._pub(self._t("backup", "stale"), "ON" if stale else "OFF")
        self._pub(self._t("backup", "attributes"), attrs)


class MailArchiverPlugin(Plugin):
    """Wraps MailArchiverMonitor: shares the bridge's MQTT client, availability and device."""

    name = "mailarchiver"
    state_keys = ("mailarchiver",)

    def __init__(self, bridge, cfg):
        super().__init__(bridge, cfg)
        mcfg = cfg.get("mailarchiver") or {}
        if not mcfg.get("api_key"):
            raise SystemExit("mailarchiver: set mailarchiver.api_key (an administrator's API key) in the config")
        self.every = float(mcfg.get("poll_seconds", 300))
        self._wake = threading.Event()
        self.mon = MailArchiverMonitor(
            mcfg, bridge.base, bridge.device, bridge.origin,
            lambda t, p, r: bridge.client.publish(t, p, retain=r),
            lambda lvl, msg: getattr(log, lvl)(msg),
            {"mailarchiver": bridge.state.get("mailarchiver", {})}, bridge.save_state,
            avail_topic=bridge.avail_topic)

    def publish_discovery(self):
        for topic, conf in self.mon.discovery():
            self.bridge.publish(topic, json.dumps(conf))

    def republish(self):
        self.mon.republish()

    def on_check(self):
        self._wake.set()  # poll now

    def snapshot(self):
        with self.mon.lock:
            return {"mailarchiver": copy.deepcopy(self.mon.state)}

    def loop(self):
        while not self.bridge.stop.is_set():
            if self.bridge.connected.is_set():
                try:
                    self.mon.poll()
                except Exception as e:  # noqa: BLE001
                    log.exception("Mail-Archiver poll crashed: %s", e)
            self._wake.wait(self.every)
            self._wake.clear()

    def start(self):
        threading.Thread(target=self.loop, name="mailarchiver-poll", daemon=True).start()

    def stop(self):
        self._wake.set()
