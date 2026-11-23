"""Automatic and manual badge awarding for LVTOJ."""

from typing import List

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Problem, Submission, UserBadge
from .notify_service import push_notification

BADGE_CATALOG = [
    ("first_ac", "🎯", "Bước đầu tiên", "Giải thành công bài tập đầu tiên (AC)."),
    ("ac_10", "⚡", "Chiến binh 10+", "Giải thành công ít nhất 10 bài tập khác nhau."),
    ("ac_30", "🏆", "Cao thủ 30+", "Giải thành công ít nhất 30 bài tập khác nhau."),
    ("hard_solver", "💎", "Phá đảo Hard", "Giải thành công một bài tập độ khó Hard."),
    ("streak_3", "🔥", "Bền bỉ 3 ngày", "Duy trì chuỗi luyện tập AC 3 ngày liên tiếp."),
    ("streak_7", "🌋", "Cháy 7 ngày", "Duy trì chuỗi luyện tập AC 7 ngày liên tiếp."),
    ("clean_sweep", "💯", "Hoàn hảo", "Đạt AC 100% trên một bài có từ 10 test trở lên."),
]


def award_badge(
    db: Session,
    user_id: int,
    badge_key: str,
    icon: str,
    title: str,
    description: str,
) -> bool:
    """Award a badge if not already earned. Returns True if newly awarded."""
    existing = db.scalar(
        select(UserBadge.id).where(UserBadge.user_id == user_id, UserBadge.badge_key == badge_key)
    )
    if existing:
        return False
    db.add(
        UserBadge(
            user_id=user_id,
            badge_key=badge_key,
            icon=icon[:16],
            title=title[:120],
            description=description[:255],
        )
    )
    db.commit()
    push_notification(
        db,
        user_id,
        f"{icon} Nhận huy hiệu mới: {title}",
        description,
        kind="badge",
        link="/profile",
    )
    return True


def evaluate_and_award_badges(db: Session, user_id: int, streak_days: int = 0) -> List[str]:
    """Check user's AC submissions and streak, awarding any newly earned badges."""
    ac_subs = db.scalars(
        select(Submission).where(Submission.user_id == user_id, Submission.verdict == "AC")
    ).all()
    if not ac_subs and streak_days <= 0:
        return []

    solved_pids = {s.problem_id for s in ac_subs}
    newly_awarded: List[str] = []

    def _try(key: str, icon: str, title: str, desc: str) -> None:
        if award_badge(db, user_id, key, icon, title, desc):
            newly_awarded.append(key)

    if len(solved_pids) >= 1:
        _try("first_ac", "🎯", "Bước đầu tiên", "Giải thành công bài tập đầu tiên (AC).")
    if len(solved_pids) >= 10:
        _try("ac_10", "⚡", "Chiến binh 10+", "Giải thành công ít nhất 10 bài tập khác nhau.")
    if len(solved_pids) >= 30:
        _try("ac_30", "🏆", "Cao thủ 30+", "Giải thành công ít nhất 30 bài tập khác nhau.")

    if any((s.total_tests or 0) >= 10 and s.passed_tests == s.total_tests for s in ac_subs):
        _try("clean_sweep", "💯", "Hoàn hảo", "Đạt AC 100% trên một bài có từ 10 test trở lên.")

    if solved_pids:
        has_hard = db.scalar(
            select(Problem.id).where(Problem.id.in_(solved_pids), Problem.difficulty == "hard")
        )
        if has_hard:
            _try("hard_solver", "💎", "Phá đảo Hard", "Giải thành công một bài tập độ khó Hard.")

    if streak_days >= 3:
        _try("streak_3", "🔥", "Bền bỉ 3 ngày", "Duy trì chuỗi luyện tập AC 3 ngày liên tiếp.")
    if streak_days >= 7:
        _try("streak_7", "🌋", "Cháy 7 ngày", "Duy trì chuỗi luyện tập AC 7 ngày liên tiếp.")

    return newly_awarded
