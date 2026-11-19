"""Migrate all existing SQLite data from data/oj.db into PocketBase lvtoj_* collections."""

from app.database import SessionLocal
from app.models import (
    Comment,
    Contest,
    ContestParticipant,
    ContestProblem,
    Exam,
    ExamProblem,
    Problem,
    Submission,
    TestCase,
    User,
)
from app.pb_client import PocketBaseClient
from app.pb_sync import MODEL_TO_COLLECTION, serialize_model


def main():
    pb = PocketBaseClient()
    if not pb.enabled:
        raise SystemExit("Missing POCKETBASE_URL / POCKETBASE_ADMIN_EMAIL / POCKETBASE_ADMIN_PASSWORD")

    print(f"Connecting to PocketBase: {pb.base_url} ...")
    pb.auth_admin()
    pb.ensure_collections()
    print("Collections ready.")

    order = [
        User,
        Problem,
        TestCase,
        Exam,
        ExamProblem,
        Contest,
        ContestProblem,
        ContestParticipant,
        Submission,
        Comment,
    ]
    with SessionLocal() as db:
        for model_cls in order:
            col = MODEL_TO_COLLECTION[model_cls]
            rows = db.query(model_cls).order_by(model_cls.id).all()
            print(f"Migrating {len(rows)} rows -> {col} ...")
            for idx, obj in enumerate(rows, 1):
                pb.upsert_by_legacy_id(col, int(obj.id), serialize_model(obj))
                if idx % 100 == 0:
                    print(f"  {col}: {idx}/{len(rows)}")
            print(f"  Done {col} ({len(rows)} rows).")

    print("Migration to PocketBase completed successfully!")


if __name__ == "__main__":
    main()
