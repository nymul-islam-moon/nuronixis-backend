"""The hourly Maintenance job: Redis locks and due times, a quiet hour touches no database, the light steps share
one commit, a failing step is undone alone, and a lost due list is rebuilt from Postgres."""
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

try:
    from sqlalchemy import event

    from app import models
    from app.core.database import SessionLocal, engine
    from app.integrations import scheduler_state as st
    from app.modules.ops.services import log_maintenance, maintenance_service as ms, scheduler_service as sch
    with SessionLocal() as _db:
        _db.execute(models.WebhookEvent.__table__.select().limit(1))
    st._r().ping()
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test database and Redis")

FAR = time.time() + 30 * 24 * 3600          # due in a month: never due during a test


@pytest.fixture()
def clean_state():
    """Every Maintenance step far in the future, the due list marked ready, the log budget cached."""
    r = st._r()
    for k in r.scan_iter("nuronixis:sched:*"):
        r.delete(k)
    for step in ms.STEPS:
        if step["next_due"] is not None:
            st.set_due(step["key"], FAR)
    st.mark_due_list_ready()
    st.cache_set(log_maintenance.BUDGET_KEY, "5.0", 600)
    yield
    for k in r.scan_iter("nuronixis:sched:*"):
        r.delete(k)


def _webhook(db, hours_ago: float) -> uuid.UUID:
    ev = models.WebhookEvent(id=uuid.uuid4(), page_id="mt-page", event_type="message", sender_psid=f"mt-{uuid.uuid4().hex[:8]}",
                             status="processed", signature_valid=True,
                             created_at=datetime.utcnow() - timedelta(hours=hours_ago))
    db.add(ev)
    db.commit()
    return ev.id


class _Counter:
    def __init__(self):
        self.sql = 0

    def __enter__(self):
        event.listen(engine, "before_cursor_execute", self._on_sql)
        return self

    def __exit__(self, *exc):
        event.remove(engine, "before_cursor_execute", self._on_sql)

    def _on_sql(self, *args, **kwargs):
        self.sql += 1


# ── Redis state ─────────────────────────────────────────────────────────────────

def test_mark_due_keeps_the_earliest_time(clean_state):
    st.set_due("probe", None)
    st.mark_due("probe", 2000.0)
    st.mark_due("probe", 3000.0)                   # later: ignored
    assert st.all_due()["probe"] == 2000.0
    st.mark_due("probe", 1000.0)                   # earlier: wins
    assert st.all_due()["probe"] == 1000.0
    st.mark_due_at("probe", datetime(1970, 1, 1, 0, 5))        # naive UTC, as the database stores it
    assert st.all_due()["probe"] == 300.0
    st.set_due("probe", None)


def test_a_job_never_runs_twice_at_the_same_time(clean_state):
    token = st.acquire("probe-job", 60)
    assert token and st.acquire("probe-job", 60) is None and st.running_since("probe-job")
    st.release("probe-job", "not-the-owner")       # only the owner can release
    assert st.acquire("probe-job", 60) is None
    st.release("probe-job", token)
    again = st.acquire("probe-job", 60)
    assert again
    st.release("probe-job", again)


# ── Maintenance ─────────────────────────────────────────────────────────────────

def test_a_quiet_hour_does_not_touch_the_database(clean_state):
    db = SessionLocal()
    try:
        with _Counter() as c:
            out = ms.run(db)
        assert c.sql == 0                          # nothing due: no query, no commit
        assert out["failed_steps"] == []
        assert all(out["steps"][s["key"]]["status"] == "skipped" for s in ms.STEPS if s["next_due"] is not None)
        assert out["steps"]["system_logs"]["status"] == "ok"      # the log files are looked at every hour
    finally:
        db.close()


def test_due_customer_data_is_cleaned_with_one_commit(clean_state):
    db = SessionLocal()
    commits = []
    try:
        old_id = _webhook(db, hours_ago=25)
        fresh_id = _webhook(db, hours_ago=1)
        st.set_due(st.CUSTOMER_DATA, time.time() - 1)
        def count(_conn):
            commits.append(1)
        event.listen(engine, "commit", count)          # real database COMMITs (not savepoint releases)
        out = ms.run(db)
        event.remove(engine, "commit", count)
        assert out["steps"][st.CUSTOMER_DATA]["status"] == "ok"
        assert len(commits) == 1                   # every light step, one commit
        check = SessionLocal()
        try:
            assert check.get(models.WebhookEvent, old_id) is None
            assert check.get(models.WebhookEvent, fresh_id) is not None
        finally:
            check.close()
        nxt = st.all_due()[st.CUSTOMER_DATA]       # next due: 24 h after the record that is left
        assert time.time() + 22 * 3600 < nxt <= time.time() + 24 * 3600
    finally:
        db.query(models.WebhookEvent).filter(models.WebhookEvent.sender_psid.like("mt-%")).delete(
            synchronize_session=False)
        db.commit()
        db.close()


def test_a_failing_step_is_undone_alone(clean_state, monkeypatch):
    db = SessionLocal()
    try:
        keep_id = _webhook(db, hours_ago=1)
        gone_id = _webhook(db, hours_ago=1)

        def failing(d):
            d.query(models.WebhookEvent).filter(models.WebhookEvent.id == keep_id).delete()
            raise RuntimeError("boom")

        def working(d):
            d.query(models.WebhookEvent).filter(models.WebhookEvent.id == gone_id).delete()
            return {"deleted": 1}

        monkeypatch.setitem(ms.STEP_BY_KEY[st.CUSTOMER_DATA], "run", failing)
        monkeypatch.setitem(ms.STEP_BY_KEY[st.TABLE_RETENTION], "run", working)
        st.set_due(st.CUSTOMER_DATA, time.time() - 1)
        st.set_due(st.TABLE_RETENTION, time.time() - 1)
        out = ms.run(db)
        assert out["failed_steps"] == [st.CUSTOMER_DATA]
        assert out["steps"][st.TABLE_RETENTION]["status"] == "ok"
        assert st.all_due()[st.CUSTOMER_DATA] <= time.time()                 # the failed step stays due: retried
        check = SessionLocal()
        try:
            assert check.get(models.WebhookEvent, keep_id) is not None       # the failed step's work: undone
            assert check.get(models.WebhookEvent, gone_id) is None           # the other step's work: kept
        finally:
            check.close()
    finally:
        db.query(models.WebhookEvent).filter(models.WebhookEvent.sender_psid.like("mt-%")).delete(
            synchronize_session=False)
        db.commit()
        db.close()


def test_a_lost_due_list_is_rebuilt_from_the_database(clean_state):
    db = SessionLocal()
    try:
        ev_id = _webhook(db, hours_ago=2)
        r = st._r()
        r.delete("nuronixis:sched:due", "nuronixis:sched:due-ready")       # Redis was emptied
        ms.run(db)
        assert st.has_due_list()
        due = st.all_due()
        assert due.get(st.CUSTOMER_DATA) is not None                       # found from Postgres again
        assert due[st.CUSTOMER_DATA] <= time.time() + 22 * 3600 + 60
        assert db.get(models.WebhookEvent, ev_id) is not None              # 2 h old: not deleted
    finally:
        db.query(models.WebhookEvent).filter(models.WebhookEvent.sender_psid.like("mt-%")).delete(
            synchronize_session=False)
        db.commit()
        db.close()


# ── The scheduler around it ─────────────────────────────────────────────────────

def test_a_quiet_successful_run_is_written_to_the_database_only_now_and_then(clean_state):
    db = SessionLocal()
    try:
        first = sch.run(db, "maintenance", True)
        assert first["status"] == "ok"
        row = sch._row(db, "maintenance")
        written_at = row.last_run_at
        assert written_at is not None                                       # the first one is written
        with _Counter() as c:
            second = sch.run(db, "maintenance", True)
        assert second["status"] == "ok" and c.sql == 0                      # the next quiet one: Redis only
        db.expire_all()
        assert sch._row(db, "maintenance").last_run_at == written_at
        assert st.get_last("maintenance")["last_status"] == "ok"            # the panel still sees it live
    finally:
        db.close()


def test_the_panel_lists_maintenance_with_its_steps(clean_state):
    db = SessionLocal()
    try:
        jobs = {j["key"]: j for j in sch.list_jobs(db)}
        assert set(jobs) == {sch.ORDER_EXPORT, "maintenance"}
        steps = {s["key"]: s for s in jobs["maintenance"]["steps"]}
        assert st.PAGE_DELETIONS in steps and st.CUSTOMER_DATA in steps and steps["system_logs"]["every_hour"]
        due = datetime.fromtimestamp(FAR, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        assert steps[st.CUSTOMER_DATA]["next_due_at"] == due
    finally:
        db.close()


# ── The order export queues itself for its exact time ───────────────────────────

async def _clear_arq(pool, key: str):
    for k in await pool.keys(f"arq:*sched:{key}:*"):
        await pool.delete(k)
    for member in await pool.zrange("arq:queue", 0, -1):
        if "sched:" + key in str(member):
            await pool.zrem("arq:queue", member)


def _with_pool(coro_fn):
    """Run coro_fn(pool) in ONE event loop (a queue connection belongs to the loop that opened it)."""
    import asyncio

    from app.integrations.arq_queue import create_pool, get_redis_settings

    async def go():
        pool = await create_pool(get_redis_settings())
        try:
            return await coro_fn(pool)
        finally:
            await _clear_arq(pool, sch.ORDER_EXPORT)
            await pool.close()
    return asyncio.run(go())


def test_the_export_is_queued_for_its_exact_time_and_only_once(clean_state):
    key = sch.ORDER_EXPORT
    db = SessionLocal()
    row = sch._row(db, key)
    saved = row.next_run_at
    try:
        when = datetime.utcnow() + timedelta(hours=7, minutes=3)
        row.next_run_at = when
        db.commit()
        sch._remember_next(key, when)
        ts = when.replace(tzinfo=timezone.utc).timestamp()

        async def body(pool):
            await _clear_arq(pool, key)
            await sch.ensure_scheduled(pool)
            await sch.ensure_scheduled(pool)                                     # asking again queues nothing
            members = await pool.zrange("arq:queue", 0, -1, withscores=True)
            return [(m, sc) for m, sc in members if f"sched:{key}:{int(ts)}" in str(m)]

        ours = _with_pool(body)
        assert len(ours) == 1 and abs(ours[0][1] - ts * 1000) < 1500             # at the exact moment
        assert st.all_due()[st.ORDER_EXPORT] == ts                               # the safety net knows it too
    finally:
        row = sch._row(db, key)
        row.next_run_at = saved
        db.commit()
        db.close()


def test_a_job_queued_for_an_old_time_does_nothing_after_the_time_changed(clean_state, monkeypatch):
    import asyncio
    db = SessionLocal()
    try:
        row = sch._row(db, sch.ORDER_EXPORT)
        when = datetime.utcnow() + timedelta(hours=5)
        row.next_run_at = when
        db.commit()
        sch._remember_next(sch.ORDER_EXPORT, when)
        ran = []
        monkeypatch.setitem(sch.JOBS[sch.ORDER_EXPORT], "run", lambda d, o: ran.append(1) or {})
        old_ts = (when - timedelta(hours=2)).replace(tzinfo=timezone.utc).timestamp()      # the time it was queued for
        out = asyncio.run(sch.scheduled_run_task({"redis": None}, sch.ORDER_EXPORT, old_ts))
        assert out == {"stale": True} and ran == []
    finally:
        db.close()


def test_the_due_job_runs_the_export_and_queues_the_next_one(clean_state, monkeypatch):
    db = SessionLocal()
    row = sch._row(db, sch.ORDER_EXPORT)
    saved = row.next_run_at
    try:
        due = datetime.utcnow() - timedelta(seconds=5)
        row.next_run_at = due
        db.commit()
        sch._remember_next(sch.ORDER_EXPORT, due)
        ran = []
        monkeypatch.setitem(sch.JOBS[sch.ORDER_EXPORT], "run", lambda d, o: ran.append(1) or {"orders_saved": 0})
        ts = due.replace(tzinfo=timezone.utc).timestamp()

        async def body(pool):
            await _clear_arq(pool, sch.ORDER_EXPORT)
            out = await sch.scheduled_run_task({"redis": pool}, sch.ORDER_EXPORT, ts)
            return out, await pool.zrange("arq:queue", 0, -1)

        out, members = _with_pool(body)
        assert out == {"ran": True} and ran == [1]
        db.expire_all()
        nxt = sch._row(db, sch.ORDER_EXPORT).next_run_at
        assert nxt > datetime.utcnow()                                            # tomorrow
        nxt_ts = int(nxt.replace(tzinfo=timezone.utc).timestamp())
        assert any(f"sched:{sch.ORDER_EXPORT}:{nxt_ts}" in str(m) for m in members)   # the next one is queued
    finally:
        row = sch._row(db, sch.ORDER_EXPORT)
        row.next_run_at = saved
        db.commit()
        db.close()


def test_maintenance_runs_a_lost_export(clean_state, monkeypatch):
    db = SessionLocal()
    try:
        row = sch._row(db, sch.ORDER_EXPORT)
        saved = row.next_run_at
        row.next_run_at = datetime.utcnow() - timedelta(minutes=30)             # overdue: its queue job was lost
        db.commit()
        st.set_due(st.ORDER_EXPORT, time.time() - 1800)
        ran = []
        monkeypatch.setitem(sch.JOBS[sch.ORDER_EXPORT], "run", lambda d, o: ran.append(1) or {})
        out = ms.run(db)
        assert ran == [1] and out["steps"][st.ORDER_EXPORT]["status"] == "ok"
        assert st.all_due()[st.ORDER_EXPORT] > time.time()                      # next export: tomorrow
    finally:
        row = sch._row(db, sch.ORDER_EXPORT)
        row.next_run_at = saved
        db.commit()
        db.close()


# ── Exact-time steps (Page deletions, subscriptions) ────────────────────────────

def test_only_page_deletions_and_subscriptions_run_at_their_exact_time(clean_state):
    now = time.time()
    assert st.exact_due(now) is False                                  # nothing due
    st.set_due(st.CUSTOMER_DATA, now - 5)
    st.set_due(st.STUCK_PRODUCTS, now - 5)
    assert st.exact_due(now) is False                                  # bulk steps wait for the hourly run
    st.set_due(st.PAGE_DELETIONS, now - 5)
    assert st.exact_due(now) is True
    st.set_due(st.PAGE_DELETIONS, now + 600)
    st.set_due(st.SUBSCRIPTIONS, now - 1)
    assert st.exact_due(now) is True


def test_the_exact_run_leaves_the_bulk_steps_alone(clean_state, monkeypatch):
    db = SessionLocal()
    ran = []
    try:
        for step in ms.STEPS:
            monkeypatch.setitem(step, "run", (lambda k: lambda d: ran.append(k) or {})(step["key"]))
        st.set_due(st.CUSTOMER_DATA, time.time() - 5)                   # bulk: due, but not for this run
        st.set_due(st.PAGE_DELETIONS, time.time() - 5)
        out = ms.run_exact(db)
        assert ran == [st.PAGE_DELETIONS] and set(out["steps"]) == {st.PAGE_DELETIONS, st.SUBSCRIPTIONS}
        assert out["steps"][st.SUBSCRIPTIONS]["status"] == "skipped"
        assert st.all_due()[st.CUSTOMER_DATA] <= time.time()            # still waiting for the hourly run
    finally:
        db.close()


def test_the_worker_check_queues_one_run_per_window_and_only_when_due(clean_state):
    now = int(time.time() // sch.EXACT_CHECK_SECONDS) * sch.EXACT_CHECK_SECONDS + 1.0     # start of a window

    async def body(pool):
        await _clear_exact(pool)
        first = await sch.dispatch_exact(pool, now)                     # nothing due
        st.set_due(st.PAGE_DELETIONS, now - 1)
        second = await sch.dispatch_exact(pool, now)
        third = await sch.dispatch_exact(pool, now + 5)                 # same 30-second window: no second run
        members = await pool.zrange("arq:queue", 0, -1)
        await _clear_exact(pool)
        return first, second, third, [m for m in members if "exact:" in str(m)]

    first, second, third, queued = _with_pool(body)
    assert (first, second, third) == (False, True, True) and len(queued) == 1


async def _clear_exact(pool):
    for k in await pool.keys("arq:*exact:*"):
        await pool.delete(k)
    for member in await pool.zrange("arq:queue", 0, -1):
        if "exact:" in str(member):
            await pool.zrem("arq:queue", member)


def test_a_due_deletion_is_removed_by_the_exact_run(clean_state):
    from app.core import auth
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    page = models.Page(page_username=f"ex{tag}", page_name=f"Exact Shop {tag}", page_password_hash=auth.hash_password("pw"))
    db.add(page)
    db.commit()
    page_id = page.id
    try:
        db.add(models.AccountDeletionRequest(page_id=page_id, status="scheduled", requested_at=datetime.utcnow(),
                                             expires_at=datetime.utcnow() - timedelta(seconds=1)))
        db.commit()
        st.set_due(st.PAGE_DELETIONS, time.time() - 1)
        out = ms.run_exact(db)
        assert out["steps"][st.PAGE_DELETIONS]["pages_removed"] == 1
        assert db.query(models.Page).filter_by(id=page_id).first() is None
        assert st.PAGE_DELETIONS not in st.all_due()                    # nothing else pending
    finally:
        db.query(models.AccountDeletionRequest).filter_by(page_id=page_id).delete()
        db.query(models.Page).filter_by(id=page_id).delete()
        db.commit()
        db.close()


# ── Log guard: free disk and log budget ─────────────────────────────────────────

def test_guard_reason_names_the_problem_and_is_quiet_otherwise(clean_state, monkeypatch):
    big = {"total": 100 * 10**9, "used": 0, "free": 0, "free_pct": 50.0}
    monkeypatch.setattr(log_maintenance, "disk_usage", lambda: dict(big))
    monkeypatch.setattr(log_maintenance, "dir_size", lambda p: 1024)
    assert log_maintenance.guard_reason(True) is None                          # plenty of disk, small logs
    monkeypatch.setattr(log_maintenance, "dir_size", lambda p: 10 * 10**9)    # 10 GB > 5% of 100 GB
    assert "budget" in log_maintenance.guard_reason(True)
    assert log_maintenance.guard_reason(False) is None                         # folder size not looked at this time
    monkeypatch.setattr(log_maintenance, "disk_usage", lambda: {**big, "free_pct": 8.0})
    assert "free disk" in log_maintenance.guard_reason(False)                  # disk guard needs no folder walk


def test_the_guard_starts_one_early_cleanup_per_ten_minutes(clean_state, monkeypatch):
    monkeypatch.setattr(log_maintenance, "guard_reason", lambda check_folder=True: "free disk below the guard")

    async def body(pool):
        await _clear_guard(pool)
        first = await sch.check_guards(pool, 1)
        second = await sch.check_guards(pool, 2)                                # debounced: a cleanup is already queued
        queued = [m for m in await pool.zrange("arq:queue", 0, -1)]
        await _clear_guard(pool)
        return first, second, len(queued)

    first, second, queued = _with_pool(body)
    assert first == "free disk below the guard" and second is None and queued == 1


async def _clear_guard(pool):
    from arq.constants import default_queue_name
    for member in await pool.zrange(default_queue_name, 0, -1):
        await pool.zrem(default_queue_name, member)
    for k in await pool.keys("arq:job:*"):
        await pool.delete(k)
    for k in await pool.keys("nuronixis:sched:once:logs-guard"):
        await pool.delete(k)


def test_the_guard_task_runs_the_file_cleanup_and_keeps_the_result_in_redis(clean_state, monkeypatch):
    import asyncio
    monkeypatch.setattr(log_maintenance, "run_files", lambda db: {"freed_bytes": 4096, "warnings": ["w"]})
    out = asyncio.run(sch.logs_guard_task({}, "system logs over their budget"))
    assert out["freed_bytes"] == 4096 and out["reason"] == "system logs over their budget"
    assert st.get_last("logs_guard")["freed_bytes"] == 4096


# ── Every light step runs for real inside the shared transaction ────────────────

def test_the_light_steps_run_for_real_without_ending_the_shared_transaction(clean_state):
    """Regression: a light step that commits inside Maintenance's savepoint ends the shared transaction and the
    next step fails with 'Can't operate on closed transaction'. Runs the real steps on real old rows."""
    db = SessionLocal()
    commits = []

    def count(_conn):
        commits.append(1)
    tag = uuid.uuid4().hex[:8]
    try:
        old = datetime.utcnow() - timedelta(days=40)
        token = models.OpsToken(name=f"mt-{tag}", token_hash=f"h{tag}", token_prefix=f"nxops_{tag[:4]}", scope="qa",
                                ttl_hours=1, expires_at=datetime.utcnow() + timedelta(hours=1))
        db.add(token)
        db.flush()
        db.add(models.OpsAccessLog(token_id=token.id, path="/api/ops/health", ip="127.0.0.1", created_at=old))
        db.add(models.SystemErrorGroup(fingerprint=f"fp{tag}", source="worker", error_type="MtError", message="old",
                                       first_seen=old, last_seen=old))
        db.commit()
        for key in (st.CUSTOMER_DATA, st.TEST_LAB_LOGS, st.TABLE_RETENTION):
            st.set_due(key, time.time() - 1)
        event.listen(engine, "commit", count)
        out = ms.run(db)
        event.remove(engine, "commit", count)
        assert out["failed_steps"] == [], out["steps"]
        assert out["steps"][st.TABLE_RETENTION]["errors_pruned"] >= 1
        assert out["steps"][st.TABLE_RETENTION]["access_logs_pruned"] >= 1
        assert len(commits) == 1                                    # all three steps, one commit
        check = SessionLocal()
        try:
            assert check.query(models.SystemErrorGroup).filter_by(fingerprint=f"fp{tag}").count() == 0
            assert check.query(models.OpsAccessLog).filter_by(token_id=token.id).count() == 0
        finally:
            check.close()
    finally:
        db.rollback()
        db.query(models.OpsAccessLog).filter(models.OpsAccessLog.path == "/api/ops/health",
                                             models.OpsAccessLog.ip == "127.0.0.1").delete(synchronize_session=False)
        db.query(models.SystemErrorGroup).filter_by(fingerprint=f"fp{tag}").delete()
        db.query(models.OpsToken).filter(models.OpsToken.name == f"mt-{tag}").delete()
        db.commit()
        db.close()


def test_clean_up_now_still_commits_what_it_prunes(clean_state):
    """The System Monitor's Clean up now calls log_maintenance.run: the prunes must be saved, not rolled back."""
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    try:
        old = datetime.utcnow() - timedelta(days=40)
        db.add(models.SystemErrorGroup(fingerprint=f"cu{tag}", source="worker", error_type="MtError", message="old",
                                       first_seen=old, last_seen=old))
        db.commit()
        out = log_maintenance.run(db)
        db.close()
        assert out["errors_pruned"] >= 1
        check = SessionLocal()
        try:
            assert check.query(models.SystemErrorGroup).filter_by(fingerprint=f"cu{tag}").count() == 0
        finally:
            check.close()
    finally:
        cleanup = SessionLocal()
        cleanup.query(models.SystemErrorGroup).filter_by(fingerprint=f"cu{tag}").delete()
        cleanup.commit()
        cleanup.close()
