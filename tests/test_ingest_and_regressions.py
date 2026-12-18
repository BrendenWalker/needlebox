"""Ingestion, deduplication, state-preservation, forwarding, and IMAP deletion safety tests."""

from __future__ import annotations

from sqlalchemy import func, select

from app.db import create_db_engine, create_session_factory
from app.models import (
    Base,
    EmailClassification,
    EmailMessage,
    EmailProcessingState,
    ForwardingEvent,
    Listing,
    ListingNote,
    ListingObservation,
    ListingReviewStatus,
    ProcessingError,
)
from app.services.ingest import poll_mailbox, reprocess_email, retry_forward_email
from tests.conftest import FakeForwarder, FakeMailboxClient, build_raw_email, make_test_settings


def test_regression_1_five_saved_searches_produce_single_listing(
    tmp_db_path: str, db_session_factory
) -> None:
    """Regression #1: same listing across 5 saved-search notifications yields 1 Listing, 5 observations."""
    settings = make_test_settings(tmp_db_path, delete_source_messages=False)
    messages = {}
    search_terms = ["enclosed", "cargo trailer", "v-nose", "6x12", "motorcycle trailer"]
    for idx, term in enumerate(search_terms, start=1):
        messages[idx] = build_raw_email(
            sender="alerts@craigslist.org",
            subject=f'New results for "{term}"',
            plain_body=(
                f"2021 Interstate 6x12 Enclosed Trailer - $4,100 (Reno)\n"
                f"https://reno.craigslist.org/tro/d/reno-interstate-6x12/7899990001.html?utm_source=s{idx}\n"
            ),
        )

    client = FakeMailboxClient(messages)
    run = poll_mailbox(db_session_factory, settings=settings, mailbox_client=client)

    assert run.status == "success"
    assert run.messages_fetched == 5
    assert run.listings_discovered == 1
    assert run.duplicates_observed == 4

    with db_session_factory() as session:
        assert session.execute(select(func.count(Listing.id))).scalar() == 1
        assert session.execute(select(func.count(ListingObservation.id))).scalar() == 5


def test_regressions_2_and_3_rejected_and_flagged_persist_across_renotifications(
    tmp_db_path: str, db_session_factory
) -> None:
    """Regressions #2 & #3: rejected stays rejected and flagged stays flagged on new notifications."""
    settings = make_test_settings(tmp_db_path, delete_source_messages=False)
    initial_mail = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "enclosed"',
        plain_body=(
            "Trailer A - $3,200 (Reno)\n"
            "https://reno.craigslist.org/tro/d/reno-trailer-a/7810000001.html\n\n"
            "Trailer B - $5,900 (Sparks)\n"
            "https://reno.craigslist.org/tro/d/sparks-trailer-b/7810000002.html\n"
        ),
    )
    poll_mailbox(
        db_session_factory,
        settings=settings,
        mailbox_client=FakeMailboxClient({1: initial_mail}),
    )

    with db_session_factory() as session:
        listing_a = session.execute(
            select(Listing).where(Listing.external_id == "7810000001")
        ).scalar_one()
        listing_b = session.execute(
            select(Listing).where(Listing.external_id == "7810000002")
        ).scalar_one()
        listing_a.review_status = ListingReviewStatus.FLAGGED.value
        listing_b.review_status = ListingReviewStatus.REJECTED.value
        session.commit()

    # Subsequent notification with a price drop on Trailer B and another hit on Trailer A.
    followup_mail = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "6x12"',
        plain_body=(
            "Trailer A - $3,200 (Reno)\n"
            "https://reno.craigslist.org/tro/d/reno-trailer-a/7810000001.html\n\n"
            "Trailer B - $5,400 (Sparks)\n"
            "https://reno.craigslist.org/tro/d/sparks-trailer-b/7810000002.html\n"
        ),
    )
    poll_mailbox(
        db_session_factory,
        settings=settings,
        mailbox_client=FakeMailboxClient({2: followup_mail}),
    )

    with db_session_factory() as session:
        listing_a = session.execute(
            select(Listing).where(Listing.external_id == "7810000001")
        ).scalar_one()
        listing_b = session.execute(
            select(Listing).where(Listing.external_id == "7810000002")
        ).scalar_one()
        assert listing_a.review_status == ListingReviewStatus.FLAGGED.value
        assert listing_b.review_status == ListingReviewStatus.REJECTED.value
        # Price tracking still captures the updated asking price while retaining original price.
        assert listing_b.original_asking_price == 5900
        assert listing_b.asking_price == 5400


def test_regression_5_cl_account_verification_not_mistaken_for_search_alert(
    tmp_db_path: str, db_session_factory
) -> None:
    """Regression #5: CL account verification/admin email is forwarded and never treated as search alert."""
    settings = make_test_settings(tmp_db_path)
    verify_mail = build_raw_email(
        sender="noreply@craigslist.org",
        subject="Please verify your email address for craigslist",
        plain_body=(
            "Click here to confirm your email and finish setting up your account:\n"
            "https://accounts.craigslist.org/login/verify/abc123\n"
        ),
    )
    forwarder = FakeForwarder()
    poll_mailbox(
        db_session_factory,
        settings=settings,
        mailbox_client=FakeMailboxClient({1: verify_mail}),
        forwarder=forwarder,
    )

    assert len(forwarder.sent) == 1
    with db_session_factory() as session:
        msg = session.execute(select(EmailMessage)).scalar_one()
        assert msg.classification == EmailClassification.CL_ADMIN.value
        assert msg.processing_state == EmailProcessingState.FORWARDED.value
        assert session.execute(select(func.count(Listing.id))).scalar() == 0


def test_regression_6_malformed_notification_retained_and_reprocessable(
    tmp_db_path: str, db_session_factory
) -> None:
    """Regression #6: malformed search alert is retained with parse_failed and can be reprocessed."""
    settings = make_test_settings(tmp_db_path)
    malformed = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "enclosed trailer"',
        plain_body="Unexpected format with zero listing links.",
    )
    poll_mailbox(
        db_session_factory,
        settings=settings,
        mailbox_client=FakeMailboxClient({1: malformed}),
    )

    with db_session_factory() as session:
        row = session.execute(select(EmailMessage)).scalar_one()
        assert row.classification == EmailClassification.MALFORMED_NOTIFICATION.value
        assert row.processing_state == EmailProcessingState.PARSE_FAILED.value
        assert row.raw_rfc822 is not None
        assert session.execute(select(func.count(ProcessingError.id))).scalar() == 1

        # Simulate updating raw payload or parser succeeding on reprocess.
        row.raw_rfc822 = build_raw_email(
            sender="alerts@craigslist.org",
            subject='New results for "enclosed trailer"',
            plain_body=(
                "Recovered 6x12 Cargo Trailer - $3,800 (Reno)\n"
                "https://reno.craigslist.org/tro/d/reno-recovered/7855551111.html\n"
            ),
        )
        session.commit()

        stats = reprocess_email(session, email_id=row.id, settings=settings)
        assert stats.listings_discovered == 1
        session.refresh(row)
        assert row.processing_state == EmailProcessingState.PROCESSED.value
        err = session.execute(select(ProcessingError)).scalar_one()
        assert err.resolved_at_utc is not None


def test_regression_7_forwarding_failure_retains_email_and_retries_and_prevents_loops(
    tmp_db_path: str, db_session_factory
) -> None:
    """Regression #7: forwarding failure never drops mail, retry succeeds, loops are blocked."""
    settings = make_test_settings(tmp_db_path)
    seller_mail = build_raw_email(
        sender="abc123@sale.craigslist.org",
        subject="Re: 6x12 Enclosed Trailer",
        plain_body="Yes, it has a Dexter 3500 lb axle and ramp door.",
    )
    loop_mail = build_raw_email(
        sender="someone@example.com",
        subject="[Needlebox] Fwd: Loop test",
        plain_body="Already forwarded",
        extra_headers={"X-Needlebox-Forwarded": "true"},
    )

    forwarder = FakeForwarder(fail_times=1)
    poll_mailbox(
        db_session_factory,
        settings=settings,
        mailbox_client=FakeMailboxClient({1: seller_mail, 2: loop_mail}),
        forwarder=forwarder,
    )

    with db_session_factory() as session:
        rows = session.execute(select(EmailMessage).order_by(EmailMessage.id.asc())).scalars().all()
        seller_row, loop_row = rows[0], rows[1]

        assert seller_row.classification == EmailClassification.SELLER_CORRESPONDENCE.value
        assert seller_row.processing_state == EmailProcessingState.FORWARD_FAILED.value
        assert seller_row.raw_rfc822 is not None

        assert loop_row.processing_state == EmailProcessingState.REQUIRES_REVIEW.value
        loop_events = session.execute(
            select(ForwardingEvent).where(ForwardingEvent.email_message_id == loop_row.id)
        ).scalars().all()
        assert len(loop_events) == 1
        assert loop_events[0].status == "skipped_loop"

        # Retry forwarding succeeds on second attempt.
        retry_forward_email(session, email_id=seller_row.id, settings=settings, forwarder=forwarder)
        session.refresh(seller_row)
        assert seller_row.processing_state == EmailProcessingState.FORWARDED.value
        assert len(forwarder.sent) == 1

        events = session.execute(
            select(ForwardingEvent)
            .where(ForwardingEvent.email_message_id == seller_row.id)
            .order_by(ForwardingEvent.attempt_number.asc())
        ).scalars().all()
        assert [e.status for e in events] == ["failed", "sent"]


def test_regression_11_sparse_listing_remains_reviewable(
    tmp_db_path: str, db_session_factory
) -> None:
    """Regression #11: listing missing price and location stays NEW and reviewable."""
    settings = make_test_settings(tmp_db_path)
    sparse = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "enclosed"',
        plain_body="Trailer\nhttps://reno.craigslist.org/tro/d/trailer/7822223333.html\n",
    )
    poll_mailbox(
        db_session_factory,
        settings=settings,
        mailbox_client=FakeMailboxClient({1: sparse}),
    )
    with db_session_factory() as session:
        listing = session.execute(select(Listing)).scalar_one()
        assert listing.review_status == ListingReviewStatus.NEW.value
        assert listing.asking_price is None
        assert listing.location is None


def test_regression_12_persistence_across_restart(tmp_db_path: str) -> None:
    """Regression #12: review states and notes survive engine disposal and restart."""
    settings = make_test_settings(tmp_db_path)
    engine1 = create_db_engine(tmp_db_path)
    Base.metadata.create_all(engine1)
    sf1 = create_session_factory(engine1)

    mail = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "6x12"',
        plain_body=(
            "2020 Haulmark 6x12 - $3,995 (Reno)\n"
            "https://reno.craigslist.org/tro/d/reno-haulmark/7833334444.html\n"
        ),
    )
    poll_mailbox(sf1, settings=settings, mailbox_client=FakeMailboxClient({1: mail}))

    with sf1() as session:
        listing = session.execute(select(Listing)).scalar_one()
        listing.review_status = ListingReviewStatus.FLAGGED.value
        session.add(ListingNote(listing_id=listing.id, body="Check brake flanges in person"))
        session.commit()
    engine1.dispose()

    # Simulate fresh container / process start pointing at the same SQLite file.
    engine2 = create_db_engine(tmp_db_path)
    sf2 = create_session_factory(engine2)
    with sf2() as session:
        listing = session.execute(select(Listing)).scalar_one()
        assert listing.review_status == ListingReviewStatus.FLAGGED.value
        assert len(listing.notes) == 1
        assert listing.notes[0].body == "Check brake flanges in person"
    engine2.dispose()


def test_testing_mode_leaves_messages_on_server(tmp_db_path: str, db_session_factory) -> None:
    """Testing/analysis mode (delete_source_messages=False) must never delete from IMAP."""
    settings = make_test_settings(tmp_db_path, delete_source_messages=False)
    mail = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "enclosed"',
        plain_body="6x12 Trailer - $3,500\nhttps://reno.craigslist.org/tro/d/x/7844441111.html\n",
    )
    client = FakeMailboxClient({10: mail})
    poll_mailbox(db_session_factory, settings=settings, mailbox_client=client)

    assert client.deleted_uids == []
    assert 10 in client.messages
    with db_session_factory() as session:
        row = session.execute(select(EmailMessage)).scalar_one()
        assert row.deleted_from_server_at_utc is None


def test_production_mode_deletes_strictly_after_durable_commit_and_recovers(
    tmp_db_path: str, db_session_factory
) -> None:
    """Production mode (delete_source_messages=True) commits raw email first, then deletes on IMAP."""
    settings = make_test_settings(tmp_db_path, delete_source_messages=True)
    good_mail = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "enclosed"',
        plain_body="6x12 Trailer - $3,500\nhttps://reno.craigslist.org/tro/d/x/7844442222.html\n",
    )
    huge_mail = build_raw_email(
        sender="someone@example.com",
        subject="Huge attachment",
        plain_body="x" * 2048,
    )

    client = FakeMailboxClient({10: good_mail, 11: huge_mail}, oversized_uids={11})
    poll_mailbox(db_session_factory, settings=settings, mailbox_client=client)

    # Good email was durably committed and deleted from server; oversized email was NOT deleted.
    assert client.deleted_uids == [10]
    assert 10 not in client.messages
    assert 11 in client.messages

    with db_session_factory() as session:
        row = session.execute(select(EmailMessage)).scalar_one()
        assert row.raw_rfc822 == good_mail
        assert row.deleted_from_server_at_utc is not None

    # Re-polling the exact same raw bytes under a new UIDVALIDITY does not duplicate EmailMessage.
    client_reset = FakeMailboxClient({99: good_mail}, uidvalidity=2002)
    poll_mailbox(db_session_factory, settings=settings, mailbox_client=client_reset)
    with db_session_factory() as session:
        assert session.execute(select(func.count(EmailMessage.id))).scalar() == 1


def test_production_mode_never_deletes_if_sqlite_commit_fails(
    tmp_db_path: str, db_session_factory, monkeypatch
) -> None:
    """If Phase 1 SQLite commit raises, Phase 2 IMAP deletion MUST NOT execute."""
    settings = make_test_settings(tmp_db_path, delete_source_messages=True)
    mail = build_raw_email(
        sender="alerts@craigslist.org",
        subject='New results for "enclosed"',
        plain_body="6x12 Trailer - $3,500\nhttps://reno.craigslist.org/tro/d/x/7844449999.html\n",
    )
    client = FakeMailboxClient({42: mail})

    real_commit = db_session_factory.class_.commit
    calls = {"n": 0}

    def flaky_commit(self):
        calls["n"] += 1
        # Commit #1 creates PollRun; Commit #2 is Phase 1 raw EmailMessage persist.
        if calls["n"] == 2:
            raise RuntimeError("Simulated disk full during Phase 1 SQLite commit")
        return real_commit(self)

    monkeypatch.setattr(db_session_factory.class_, "commit", flaky_commit)
    run = poll_mailbox(db_session_factory, settings=settings, mailbox_client=client)

    assert run.status == "failed"
    assert client.deleted_uids == []
    assert 42 in client.messages
