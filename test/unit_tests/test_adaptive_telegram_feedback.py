"""Adaptive source-quality training must distinguish Telegram inbox from events."""
from datetime import datetime, timedelta, timezone

from davai_s_nami_bot import crud
from davai_s_nami_bot.adaptive_scoring import calculate_adaptive_config
from davai_s_nami_bot.city_context import use_city
from davai_s_nami_bot.database.models import Events2Posts, EventsNotApproved


def test_adaptive_telegram_uses_review_decisions_not_inbox_or_stale_candidates(db_session_fixture):
    db = db_session_fixture
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=8)
    upcoming = now + timedelta(days=10)

    def inbox(event_id, source, status, explored=old, when=upcoming):
        return EventsNotApproved(
            event_id=event_id, title=event_id, source=source, status=status,
            url="https://example.invalid", ticket_url="", explored_date=explored,
            from_date=when, to_date=when,
        )

    def positive(source, i):
        return Events2Posts(
            event_id=f"positive-{source}-{i}", title="approved event",
            source=source, status="ReadyToPost", url="https://example.invalid",
            ticket_url="", explored_date=old, from_date=upcoming, to_date=upcoming,
        )

    with use_city("kzn"):
        db.add_all([
            inbox("raw-new", "TG", "new", when=None),
            inbox("raw-not-event", "TG", "not_event", when=None),
            inbox("raw-extracted", "TG", "extracted", when=None),
            inbox("raw-rejected", "TG", "rejected", when=None),
            inbox("raw-spam", "TG", "spam", when=None),
            inbox("tg-new-stale", "telegram", "new"),
            inbox("tg-new-recent", "telegram", "new", explored=now),
            inbox("tg-rejected", "telegram", "rejected"),
            inbox("tg-spam", "telegram", "spam"),
            inbox("timepad-stale", "timepad", "new"),
            inbox("timepad-recent", "timepad", "new", explored=now),
            inbox("timepad-rejected", "timepad", "rejected"),
            inbox("timepad-duplicate", "timepad", "duplicate"),
            inbox("timepad-outside-window", "timepad", "rejected",
                  explored=now - timedelta(days=31)),
            *[positive("telegram", i) for i in range(5)],
            *[positive("timepad", i) for i in range(5)],
            *[positive("TG", i) for i in range(3)],
        ])
        db.commit()
        data = crud.get_adaptive_scoring_data(db, days=30)

    assert {event["event_id"] for event in data["negative"]} == {
        "tg-rejected", "tg-spam", "timepad-stale",
        "timepad-rejected", "timepad-duplicate",
    }
    assert len(data["positive"]) == 10
    assert all(event["source"] != "TG" for event in data["positive"])

    config = calculate_adaptive_config(data["positive"], data["negative"], {})
    assert config["source_scores"] == {
        "telegram": int(30 + 65 * 5 / 7),
        "timepad": int(30 + 65 * 5 / 8),
    }
    assert config["negative_count"] == 5


def test_taste_excludes_legacy_raw_tg_from_both_label_classes(db_session_fixture, monkeypatch):
    from pgvector.sqlalchemy import Vector
    from sqlalchemy import literal
    from davai_s_nami_bot.database.models import EMBEDDING_DIMENSIONS

    db = db_session_fixture
    embedding = [0.1] * EMBEDDING_DIMENSIONS

    # SQLite has no pgvector cosine operator. Equal, fixed distances let us
    # exercise the real ORM selection/filters and weighting without emulating
    # cosine similarity or connecting to PostgreSQL.
    monkeypatch.setattr(Vector.comparator_factory, "cosine_distance",
                        lambda self, other: literal(0.1))

    def event(event_id, source, status):
        return Events2Posts(
            event_id=event_id, title=event_id, source=source, status=status,
            url="https://example.invalid", ticket_url="",
            post_url="https://example.invalid/post" if status == "Posted" else None,
            embedding=embedding, embedding_model="test",
        )

    with use_city("kzn"):
        db.add_all([
            event("legit-positive-telegram", "telegram", "Posted"),
            event("legit-negative-telegram", "telegram", "Spam"),
            event("legit-positive-timepad", "timepad", "Posted"),
            event("raw-ineligible-spam", "TG", "Spam"),
            event("raw-ineligible-spam-2", "TG", "Spam"),
            event("raw-ineligible-posted", "TG", "Posted"),
        ])
        db.commit()
        assert crud.compute_taste_score(db, embedding, "test") == 67


def test_null_sources_keep_previous_adaptive_and_taste_policy(monkeypatch):
    from pgvector.sqlalchemy import Vector
    from sqlalchemy import create_engine, literal
    from sqlalchemy.orm import Session
    from davai_s_nami_bot.database.models import Base, EMBEDDING_DIMENSIONS

    engine = create_engine("sqlite:///:memory:")
    # The ORM declares source NOT NULL; older production schemas can differ.
    # Permit NULL only when constructing this isolated legacy-schema fixture.
    with monkeypatch.context() as legacy_schema:
        legacy_schema.setattr(Events2Posts.__table__.c.source, "nullable", True)
        legacy_schema.setattr(EventsNotApproved.__table__.c.source, "nullable", True)
        Base.metadata.create_all(engine)

    monkeypatch.setattr(Vector.comparator_factory, "cosine_distance",
                        lambda self, other: literal(0.1))
    now = datetime.now(timezone.utc)
    stale = now - timedelta(days=8)
    embedding = [0.1] * EMBEDDING_DIMENSIONS

    with Session(engine) as db, use_city("kzn"):
        db.add_all([
            Events2Posts(
                event_id="unknown-source-posted", source=None, status="Posted",
                title="unknown source", url="", ticket_url="", post_url="post",
                explored_date=stale, embedding=embedding, embedding_model="test",
            ),
            Events2Posts(
                event_id="normal-spam", source="telegram", status="Spam",
                title="actual event", url="", ticket_url="", explored_date=stale,
                embedding=embedding, embedding_model="test",
            ),
            EventsNotApproved(
                event_id="unknown-source-stale", source=None, status="new",
                title="stale", url="", ticket_url="", explored_date=stale,
            ),
            EventsNotApproved(
                event_id="unknown-source-rejected", source=None, status="rejected",
                title="rejected", url="", ticket_url="", explored_date=now,
            ),
            EventsNotApproved(
                event_id="unknown-source-recent", source=None, status="new",
                title="recent", url="", ticket_url="", explored_date=now,
            ),
            EventsNotApproved(
                event_id="raw-message-rejected", source="TG", status="rejected",
                title="raw", url="", ticket_url="", explored_date=stale,
            ),
            EventsNotApproved(
                event_id="telegram-unreviewed", source="telegram", status="new",
                title="candidate", url="", ticket_url="", explored_date=stale,
            ),
        ])
        db.commit()
        data = crud.get_adaptive_scoring_data(db)
        assert {event["event_id"] for event in data["positive"]} == {
            "unknown-source-posted", "normal-spam",
        }
        assert {event["event_id"] for event in data["negative"]} == {
            "unknown-source-stale", "unknown-source-rejected",
        }
        assert crud.compute_taste_score(db, embedding, "test", min_neighbors=2) == 50
    engine.dispose()
