"""Direct capture: per-host pacing, bounded retries and eligibility. No real network or sleeping."""

import contextlib
import json
import sqlite3
import threading

import httpx
import pytest

from facts import core
from facts.core import HostLimited, HostPacer, Store, capture_plan, capture_sources, plan_summary, retrieve


class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def pacer(self, **options):
        return HostPacer(sleep=self.sleep, clock=lambda: self.now, **options)


def catalog(tmp_path, *urls):
    store = Store(tmp_path)
    ids = [store.source("topic", url) for url in urls]
    store.db.commit()
    return store, ids


def script(monkeypatch, outcomes):
    """Replace retrieve with per-URL scripted outcomes, paced like one hop; the last outcome repeats."""
    calls = []

    def fake(url, pace=None):
        with pace(core.host_key(url)) if pace else contextlib.nullcontext() as report:
            calls.append(url)
            queue = outcomes[url]
            outcome = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(outcome, Exception):
                raise outcome
            status, headers = outcome if isinstance(outcome, tuple) else (outcome, {})
            if report:
                report(status, headers.get("retry_after"))
            metadata = {"url": url, "mime": "text/html", "status": status, **headers}
            return f"body {status}".encode(), "readable " * 40 if status < 400 else "", metadata, status

    monkeypatch.setattr(core, "retrieve", fake)
    return calls


def reasons(store, **options):
    return plan_summary(capture_plan(store.db, **options), 1000)


def attempts(store):
    return [
        (outcome, json.loads(metadata))
        for outcome, metadata in store.db.execute("SELECT outcome,metadata FROM attempts ORDER BY rowid")
    ]


def test_pacer_spaces_requests_per_host_and_honors_deferral():
    clock = Clock()
    pacer = clock.pacer(delay=1.0)
    starts = []
    for host in ["a.example", "a.example", "b.example", "a.example"]:
        with pacer(host):
            starts.append((host, clock.now))
    assert starts == [("a.example", 0.0), ("a.example", 1.0), ("b.example", 1.0), ("a.example", 2.0)]
    pacer.defer("a.example", 7)
    with pacer("a.example"):
        assert clock.now == 9.0
    with pacer("b.example"):
        assert clock.now == 9.0  # Another host is not delayed.


def test_pacer_limits_concurrent_requests_to_one_host():
    pacer = HostPacer(concurrency=2, delay=0)
    lock, state, gate = threading.Lock(), {"now": 0, "peak": 0}, threading.Barrier(2)

    def work():
        with pacer("a.example"):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            try:
                gate.wait(timeout=0.2)
            except threading.BrokenBarrierError:
                pass
            with lock:
                state["now"] -= 1

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert state["peak"] == 2


def test_retrieve_paces_every_hop_keeps_pinning_and_reports_retry_after(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **k: [(2, 1, 6, "", ("93.184.216.34", port))])
    calls, paced = [], []

    def handler(request):
        calls.append(request)
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "https://other.example/limited"})
        return httpx.Response(429, text="slow down", headers={"retry-after": "12"})

    client = httpx.Client

    def make_client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return client(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr("facts.core.httpx.Client", make_client)

    @contextlib.contextmanager
    def pace(host):
        paced.append(host)
        yield

    body, text, metadata, status = retrieve("https://public.example/start", pace=pace)
    assert (status, text, body) == (429, "", b"slow down")
    assert metadata == {
        "url": "https://other.example/limited",
        "mime": "text/plain; charset=utf-8",
        "status": 429,
        "retry_after": "12",
    }
    assert paced == ["public.example", "other.example"]
    assert all(r.url.host == "93.184.216.34" for r in calls)
    assert [(r.headers["host"], r.extensions["sni_hostname"]) for r in calls] == [
        ("public.example", "public.example"),
        ("other.example", "other.example"),
    ]


def test_retrieve_keeps_size_limit(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **k: [(2, 1, 6, "", ("93.184.216.34", port))])

    class Big(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(41):
                yield b"x" * 1_000_000

    client = httpx.Client
    monkeypatch.setattr(
        "facts.core.httpx.Client",
        lambda **kwargs: client(
            **kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Big()))
        ),
    )
    with pytest.raises(ValueError, match="40 MB"):
        retrieve("https://public.example/big")


def test_rate_limited_response_is_retried_within_the_run_after_retry_after(tmp_path, monkeypatch):
    url = "https://news.example/item?id=1"
    store, (sid,) = catalog(tmp_path, url)
    calls = script(monkeypatch, {url: [(429, {"retry_after": "7"}), 200]})
    clock = Clock()
    capture_sources(store, pacer=clock.pacer(delay=1.0))
    assert calls == [url, url] and clock.sleeps == [7.0]
    assert [(r["status"], r["state"]) for r in store.db.execute("SELECT status,state FROM captures")] == [
        (200, "succeeded")
    ]
    assert attempts(store) == [
        (
            "succeeded",
            {
                "capture_id": store.db.execute("SELECT id FROM captures").fetchone()[0],
                "characters": 360,
                "status": 200,
                "tries": 2,
            },
        )
    ]
    assert reasons(store)["selected"] == 0 and reasons(store)["skipped"] == {"captured": 1}


def test_persistent_rate_limit_keeps_the_response_and_stays_eligible_until_the_attempt_bound(tmp_path, monkeypatch):
    first, second, other = "https://news.example/a", "https://news.example/b", "https://else.example/c"
    store, ids = catalog(tmp_path, first, second, other)
    calls = script(monkeypatch, {first: [429], second: [429], other: [200]})
    clock = Clock()
    capture_sources(store, workers=1, pacer=clock.pacer(delay=0), max_attempts=2)
    # Three tries for the first source; the second is left untouched once the host is known to be limiting.
    assert calls == [first] * 3 + [other]
    assert [
        (r["source"], r["status"], r["state"])
        for r in store.db.execute("SELECT source,status,state FROM captures ORDER BY rowid")
    ] == [(ids[0], 429, "failed"), (ids[2], 200, "succeeded")]
    assert [(outcome, data["status"], data["tries"]) for outcome, data in attempts(store)] == [
        ("failed", 429, 3),
        ("succeeded", 200, 1),
    ]
    summary = reasons(store, max_attempts=2)
    assert summary["reasons"] == {"new": 1, "retry_rate_limited": 1} and summary["skipped"] == {"captured": 1}
    assert [row["id"] for row, _ in capture_plan(store.db)["selected"]] == [ids[1], ids[0]]  # New sources go first.
    # A source deferred behind a limiting host is not charged an attempt, so each run spends one.
    for _ in range(3):
        capture_sources(store, workers=1, pacer=clock.pacer(delay=0), max_attempts=2)
    summary = reasons(store, max_attempts=2)
    assert summary["selected"] == 0 and summary["skipped"] == {"captured": 1, "attempts_exhausted": 2}
    before = len(calls)
    capture_sources(store, workers=1, pacer=clock.pacer(delay=0), max_attempts=2)
    assert len(calls) == before
    assert store.db.execute("SELECT count(*) FROM captures WHERE status=429").fetchone()[0] == 2


def test_long_retry_after_leaves_the_source_for_a_later_run(tmp_path, monkeypatch):
    url = "https://news.example/a"
    store, _ = catalog(tmp_path, url)
    calls = script(monkeypatch, {url: [(503, {"retry_after": "3600"})]})
    clock = Clock()
    capture_sources(store, pacer=clock.pacer(delay=0))
    assert calls == [url] and clock.sleeps == []
    assert reasons(store)["skipped"] == {"host_cooling_down": 1}  # Until the hour passes; then it is a retry.
    store.db.execute("UPDATE attempts SET metadata=json_set(metadata,'$.cooldown_until','2000-01-01T00:00:00+00:00')")
    assert reasons(store)["reasons"] == {"retry_server_error": 1}


def test_timeouts_retry_with_backoff_then_stop_at_the_attempt_bound(tmp_path, monkeypatch):
    url = "https://slow.example/a"
    store, (sid,) = catalog(tmp_path, url)
    calls = script(monkeypatch, {url: [httpx.ReadTimeout("The read operation timed out")]})
    capture_sources(store, pacer=Clock().pacer(delay=0), max_attempts=2)
    assert calls == [url] * 3
    assert attempts(store) == [
        ("failed", {"error": "ReadTimeout: The read operation timed out", "tries": 3, "retryable": True})
    ]
    assert store.db.execute("SELECT count(*) FROM captures").fetchone()[0] == 0
    assert reasons(store, max_attempts=2)["reasons"] == {"retry_error": 1}
    capture_sources(store, pacer=Clock().pacer(delay=0), max_attempts=2)
    assert reasons(store, max_attempts=2)["skipped"] == {"attempts_exhausted": 1}
    capture_sources(store, pacer=Clock().pacer(delay=0), max_attempts=2)
    assert len(calls) == 6


def test_unresponsive_host_gets_one_request_per_remaining_source(tmp_path, monkeypatch):
    urls = [f"https://slow.example/{i}" for i in range(3)] + ["https://fine.example/"]
    store, _ = catalog(tmp_path, *urls)
    outcomes = {url: [httpx.ReadTimeout("timed out")] for url in urls[:3]}
    calls = script(monkeypatch, {**outcomes, urls[3]: [httpx.ConnectError("reset"), 200]})
    capture_sources(store, workers=1, pacer=Clock().pacer(delay=0))
    # Hosts are submitted in turn: the first source of each host, then the rest of the slow host.
    assert calls == [urls[0]] * 3 + [urls[3], urls[3], urls[1], urls[2]]
    assert [data["tries"] for _, data in attempts(store)] == [3, 2, 1, 1]
    assert reasons(store)["reasons"] == {"retry_error": 3}


def test_timeout_then_success_within_one_run(tmp_path, monkeypatch):
    url = "https://slow.example/a"
    store, _ = catalog(tmp_path, url)
    calls = script(monkeypatch, {url: [httpx.ConnectTimeout("timed out"), 200]})
    capture_sources(store, pacer=Clock().pacer(delay=0))
    assert calls == [url, url] and attempts(store)[0][1]["tries"] == 2
    assert store.db.execute("SELECT state FROM captures").fetchone()[0] == "succeeded"


def test_refusals_and_permanent_errors_are_not_retried(tmp_path, monkeypatch):
    refused, missing, large = "https://a.example/403", "https://b.example/404", "https://c.example/large"
    store, _ = catalog(tmp_path, refused, missing, large)
    calls = script(
        monkeypatch,
        {refused: [403], missing: [404], large: [ValueError("capture exceeds 40 MB; use dataset downloader")]},
    )
    capture_sources(store, pacer=Clock().pacer(delay=0))
    assert sorted(calls) == sorted([refused, missing, large])
    assert [data["retryable"] for _, data in attempts(store) if "error" in data] == [False]
    summary = reasons(store)
    assert summary["selected"] == 0 and summary["skipped"] == {"refused": 2, "permanent_error": 1}


def test_existing_catalog_rows_are_classified_without_migration(tmp_path):
    """Rows as the earlier collector wrote them: no `tries`/`retryable` keys in attempt metadata."""
    urls = [f"https://{name}.example/" for name in ("limited", "timeout", "many", "large", "refused", "done", "new")]
    store, ids = catalog(tmp_path, *urls)
    limited, timeout, many, large, refused, done, new = ids
    cid = store.capture(limited, "direct_http", b"Sorry.", "", {"status": 429}, 429, "failed")
    store.attempt("capture", limited, "failed", metadata={"capture_id": cid, "characters": 0, "status": 429})
    store.attempt("capture", timeout, "failed", metadata={"error": "ReadTimeout: The read operation timed out"})
    for _ in range(5):
        store.attempt("capture", many, "failed", metadata={"error": "ConnectTimeout: timed out"})
    store.attempt(
        "capture", large, "failed", metadata={"error": "ValueError: capture exceeds 40 MB; use dataset downloader"}
    )
    store.capture(refused, "direct_http", b"no", "", {}, 403, "failed")
    store.capture(done, "direct_http", b"yes", "text", {}, 200, "partial")
    store.db.commit()
    store.db.close()
    db = sqlite3.connect(f"file:{tmp_path / 'storage/catalog.sqlite'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    plan = capture_plan(db)
    assert [(row["id"], reason) for row, reason in plan["selected"]] == [
        (new, "new"),
        (limited, "retry_rate_limited"),
        (timeout, "retry_error"),
    ]
    assert plan["skipped"] == {"attempts_exhausted": 1, "permanent_error": 1, "refused": 1, "captured": 1}
    assert plan_summary(plan, 2) == {
        "selected": 2,
        "reasons": {"new": 1, "retry_rate_limited": 1},
        "beyond_limit": 1,
        "skipped": plan["skipped"],
    }
    assert [reason for _, reason in capture_plan(db, topic="other")["selected"]] == []


def test_retry_of_saved_rate_limit_adds_a_capture_and_deletes_nothing(tmp_path, monkeypatch):
    url = "https://news.example/a"
    store, (sid,) = catalog(tmp_path, url)
    old = store.capture(sid, "direct_http", b"Sorry.", "", {"status": 429}, 429, "failed")
    store.attempt("capture", sid, "failed", metadata={"capture_id": old, "characters": 0, "status": 429})
    store.db.commit()
    script(monkeypatch, {url: [200]})
    capture_sources(store, pacer=Clock().pacer(delay=0))
    assert [
        (r["id"] == old, r["status"]) for r in store.db.execute("SELECT id,status FROM captures ORDER BY rowid")
    ] == [(True, 429), (False, 200)]
    assert len(attempts(store)) == 2 and reasons(store)["selected"] == 0


def test_capture_dry_run_reads_without_writing(tmp_path, monkeypatch, capsys):
    from facts import cli

    store, _ = catalog(tmp_path, "https://a.example/", "https://b.example/")
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.db.close()
    path = tmp_path / "storage/catalog.sqlite"
    before = path.read_bytes()
    monkeypatch.setattr(core, "ROOT", tmp_path)
    monkeypatch.setattr(core, "retrieve", lambda *a, **k: pytest.fail("dry run must not fetch"))
    monkeypatch.setattr("sys.argv", ["facts", "capture", "--dry-run", "--limit", "1"])
    cli.main()
    assert json.loads(capsys.readouterr().out) == {
        "topic": "all",
        "limit": 1,
        "selected": 1,
        "reasons": {"new": 1},
        "beyond_limit": 1,
        "skipped": {},
    }
    assert path.read_bytes() == before and not (tmp_path / "storage/locks").exists()


def limited_site(monkeypatch, retry_after):
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **k: [(2, 1, 6, "", ("93.184.216.34", port))])
    client = httpx.Client

    def respond(request):
        return httpx.Response(429, text="slow down", headers={"retry-after": retry_after})

    monkeypatch.setattr(
        "facts.core.httpx.Client", lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond))
    )


def test_retry_after_holds_the_host_before_its_slot_is_released(monkeypatch):
    """A request already queued on the host must see the cooldown, with no help from the caller."""
    limited_site(monkeypatch, "12")
    clock = Clock()
    pacer = clock.pacer(delay=1.0)
    assert retrieve("https://public.example/a", pace=pacer)[3] == 429
    with pacer("public.example"):
        assert clock.now == 12.0
    with pacer("other.example"):
        assert clock.now == 12.0


def test_cooldown_longer_than_the_run_waits_turns_queued_requests_away(monkeypatch):
    limited_site(monkeypatch, "3600")
    clock = Clock()
    pacer = clock.pacer(delay=1.0)
    assert retrieve("https://public.example/a", pace=pacer)[3] == 429
    with pytest.raises(HostLimited):
        retrieve("https://public.example/b", pace=pacer)
    assert clock.sleeps == []


def test_long_cooldown_defers_the_host_in_this_run_and_the_next(tmp_path, monkeypatch):
    first, second, other = "https://busy.example/a", "https://busy.example/b", "https://else.example/c"
    store, ids = catalog(tmp_path, first, second, other)
    calls = script(monkeypatch, {first: [(503, {"retry_after": "3600"}), 200], second: [200], other: [200]})
    clock = Clock()
    capture_sources(store, workers=1, pacer=clock.pacer(delay=0))
    assert calls == [first, other] and clock.sleeps == []  # The second source is not requested or charged.
    assert [(data["status"], data.get("cooldown_host")) for _, data in attempts(store)] == [
        (503, "busy.example"),
        (200, None),
    ]
    capture_sources(store, workers=1, pacer=clock.pacer(delay=0))  # A fresh run still honors the saved cooldown.
    assert calls == [first, other] and len(attempts(store)) == 2
    # Cooling sources take no place within the limit, so a small batch still reaches other hosts.
    assert reasons(store) == {
        "selected": 0,
        "reasons": {},
        "beyond_limit": 0,
        "skipped": {"host_cooling_down": 2, "captured": 1},
    }
    store.db.execute(
        "UPDATE attempts SET metadata=json_set(metadata,'$.cooldown_until','2000-01-01T00:00:00+00:00') WHERE json_extract(metadata,'$.cooldown_until') IS NOT NULL"
    )
    capture_sources(store, workers=1, pacer=clock.pacer(delay=0))
    assert calls == [first, other, second, first] and reasons(store)["skipped"] == {"captured": 3}


def test_success_with_the_same_body_as_a_saved_failure_settles_the_source(tmp_path, monkeypatch):
    url = "https://empty.example/a"
    store, (sid,) = catalog(tmp_path, url)
    old = store.capture(sid, "direct_http", b"", "", {"status": 503}, 503, "failed")
    store.attempt("capture", sid, "failed", metadata={"capture_id": old, "characters": 0, "status": 503})
    store.db.commit()
    monkeypatch.setattr(
        core, "retrieve", lambda url, pace=None: (b"", "", {"url": url, "mime": "", "status": 200}, 200)
    )
    capture_sources(store, pacer=Clock().pacer(delay=0))
    assert (
        store.db.execute("SELECT count(*) FROM captures").fetchone()[0] == 1
    )  # Same body: the saved row is kept as is.
    assert reasons(store)["selected"] == 0 and reasons(store)["skipped"] == {"captured": 1}


def test_negative_limit_selects_everything(tmp_path, monkeypatch):
    urls = [f"https://{name}.example/" for name in "abc"]
    store, _ = catalog(tmp_path, *urls)
    assert (
        plan_summary(capture_plan(store.db), -1)["selected"] == 3
        and plan_summary(capture_plan(store.db), -1)["beyond_limit"] == 0
    )
    calls = script(monkeypatch, {url: [200] for url in urls})
    capture_sources(store, limit=-1, pacer=Clock().pacer(delay=0))
    assert sorted(calls) == urls


def test_failure_after_a_redirect_is_attributed_to_the_hop_that_failed(monkeypatch):
    def fake(url, pace=None):
        with pace("start.example"):
            pass
        with pace("slow.example"):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(core, "retrieve", fake)
    pacer = Clock().pacer(delay=0)
    with pytest.raises(core.CaptureFailure):
        core.capture_one("https://start.example/a", pacer)
    assert pacer.failing == {"slow.example"}


def test_retry_turned_away_by_a_host_cooldown_keeps_the_response_it_already_has(tmp_path, monkeypatch):
    first, second = "https://busy.example/a", "https://busy.example/b"
    store, ids = catalog(tmp_path, first, second)
    calls = script(monkeypatch, {first: [429], second: [429]})
    clock = Clock()
    pacer = clock.pacer(delay=0)
    real = core.retrieve

    def cooling_after_first(url, pace=None):
        result = real(url, pace=pace)
        pacer.defer("busy.example", 3600)  # As if another source's response had just asked for an hour.
        return result

    monkeypatch.setattr(core, "retrieve", cooling_after_first)
    capture_sources(store, workers=1, pacer=pacer)
    assert calls == [first]  # The retry and the second source are turned away without a request.
    assert [(data["status"], data["tries"]) for _, data in attempts(store)] == [(429, 1)]
    assert [r["source"] for r in store.db.execute("SELECT source FROM captures")] == [ids[0]]


def test_cooldown_for_an_internationalized_host_uses_one_spelling(tmp_path, monkeypatch):
    """`retrieve` paces by the decoded host name; the saved cooldown and the plan must use the same key."""
    puny, plain = "https://xn--bcher-kva.example/a", "https://xn--bcher-kva.example/b"
    assert core.host_key(puny) == httpx.URL(puny).host == "bücher.example"
    store, _ = catalog(tmp_path, puny, plain)
    calls = script(monkeypatch, {puny: [(503, {"retry_after": "3600"})], plain: [200]})
    capture_sources(store, workers=1, pacer=Clock().pacer(delay=0))
    assert attempts(store)[0][1]["cooldown_host"] == "bücher.example"
    pacer = Clock().pacer(delay=0)
    capture_sources(store, workers=1, pacer=pacer)
    assert calls == [puny] and reasons(store)["skipped"] == {"host_cooling_down": 2}
    with pytest.raises(HostLimited), pacer(core.host_key(plain)):
        pass
    assert core.host_key("https://Example.COM./a") == "example.com"
    assert (
        core.host_key("http://[2606:4700:0:0:0:0:0:1111]/b")
        == core.host_key("http://[2606:4700::1111]/a")
        == "2606:4700::1111"
    )


def test_malformed_error_body_stays_a_transient_failure(tmp_path, monkeypatch):
    url = "https://odd.example/a"
    store, _ = catalog(tmp_path, url)
    calls = script(monkeypatch, {url: [httpx.DecodingError("Error -3 while decompressing data")]})
    capture_sources(store, pacer=Clock().pacer(delay=0))
    assert calls == [url] * 3 and attempts(store)[0][1]["retryable"] is True
    assert reasons(store)["reasons"] == {"retry_error": 1}


def test_complete_response_is_saved_when_later_tries_fail(tmp_path, monkeypatch):
    url = "https://flaky.example/a"
    store, (sid,) = catalog(tmp_path, url)
    calls = script(monkeypatch, {url: [503, httpx.ReadTimeout("timed out")]})
    capture_sources(store, pacer=Clock().pacer(delay=0))
    assert calls == [url] * 3
    assert [(r["source"], r["status"]) for r in store.db.execute("SELECT source,status FROM captures")] == [(sid, 503)]
    assert [(data["status"], data["tries"]) for _, data in attempts(store)] == [(503, 3)]
    assert reasons(store)["reasons"] == {"retry_server_error": 1}


@pytest.mark.parametrize("write_method", ["capture", "attempt"])
def test_persistence_failure_rolls_back_without_charging_source(tmp_path, monkeypatch, write_method):
    url = "https://healthy.example/item"
    store, _ = catalog(tmp_path, url)
    script(monkeypatch, {url: [200]})

    def failed_write(*args, **kwargs):
        raise OSError("storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(store, write_method, failed_write)
        with pytest.raises(OSError, match="storage unavailable"):
            capture_sources(store, workers=1, pacer=Clock().pacer())
    assert not store.db.execute("SELECT 1 FROM captures").fetchone()
    assert attempts(store) == [] and reasons(store)["reasons"] == {"new": 1}
    capture_sources(store, workers=1, pacer=Clock().pacer())
    assert reasons(store)["skipped"] == {"captured": 1}


def test_body_timeout_preserves_header_cooldown_across_runs(tmp_path, monkeypatch):
    url = "https://busy.example/slow"
    store, _ = catalog(tmp_path, url)
    calls = []

    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial"
            raise httpx.ReadTimeout("interrupted body")

    def answer(request):
        calls.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "3600"}, stream=Interrupted())

    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **k: [(2, 1, 6, "", ("93.184.216.34", port))])
    client = httpx.Client
    monkeypatch.setattr(core.httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(answer)))
    capture_sources(store, workers=1, pacer=Clock().pacer())
    [(state, attempt)] = attempts(store)
    assert state == "failed" and attempt["tries"] == 1 and attempt["cooldown_host"] == "busy.example"
    assert reasons(store)["skipped"] == {"host_cooling_down": 1}
    capture_sources(store, workers=1, pacer=Clock().pacer())
    assert calls == ["/slow"] and len(attempts(store)) == 1


def test_retry_redirected_to_another_host_keeps_the_longer_cooldown(tmp_path, monkeypatch):
    url = "https://start.example/go"
    store, _ = catalog(tmp_path, url)
    calls = []

    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial"
            raise httpx.ReadTimeout("interrupted body")

    def answer(request):
        calls.append(request.headers["host"])
        if request.headers["host"] == "start.example":
            return httpx.Response(302, headers={"location": f"https://{'a' if len(calls) == 1 else 'b'}.example/"})
        if request.headers["host"] == "a.example":
            return httpx.Response(429, headers={"Retry-After": "3600"}, stream=Interrupted())
        return httpx.Response(503, headers={"Retry-After": "60"}, text="busy")

    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **k: [(2, 1, 6, "", ("93.184.216.34", port))])
    client = httpx.Client
    monkeypatch.setattr(core.httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(answer)))
    capture_sources(store, workers=1, pacer=Clock().pacer())
    assert calls == ["start.example", "a.example", "start.example", "b.example"]
    [(state, attempt)] = attempts(store)
    assert (state, attempt["status"], attempt["tries"], attempt["cooldown_host"]) == ("failed", 503, 2, "a.example")
