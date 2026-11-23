from datetime import datetime, timedelta
from typing import List, Union

from fastapi import APIRouter, Depends
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from .. import config
from ..auth import get_dt_lvt_locked_problem_ids
from ..database import get_db
from ..models import Submission, User
from ..schemas import LeaderboardRow

router = APIRouter(prefix="/api/leaderboard", tags=["leaderboard"])


def _compute_leaderboard(db: Session, since: datetime = None) -> List[LeaderboardRow]:
    locked_pids = get_dt_lvt_locked_problem_ids(db)
    sub_filter = Submission.problem_id.notin_(locked_pids) if locked_pids else True
    if since is not None:
        sub_filter = and_(sub_filter, Submission.created_at >= since)
    # Best partial score per (user, problem): 100 * passed / total
    ratio = func.max(Submission.passed_tests * 100.0 / func.nullif(Submission.total_tests, 0))
    best = (select(Submission.user_id, Submission.problem_id,
                   func.coalesce(ratio, 0).label("best"),
                   func.max(func.iif(Submission.verdict == "AC", 1, 0)).label("ac"),
                   func.count().label("cnt"))
            .where(sub_filter)
            .group_by(Submission.user_id, Submission.problem_id).subquery())
    rows = db.execute(
        select(User.id, User.username,
               func.coalesce(func.sum(best.c.ac), 0),
               func.coalesce(func.sum(best.c.best), 0.0),
               func.coalesce(func.sum(best.c.cnt), 0))
        .join(best, best.c.user_id == User.id)
        .group_by(User.id)
    ).all()
    rows = sorted(rows, key=lambda r: (-r[2], -r[3], r[1].lower()))
    out, prev, rank = [], None, 0
    for i, (uid, name, solved, score, cnt) in enumerate(rows, 1):
        key = (solved, round(score, 2))
        if key != prev:
            rank, prev = i, key
        out.append(LeaderboardRow(rank=rank, user_id=uid, username=name, solved=int(solved),
                                  score=round(float(score), 2), submissions=int(cnt)))
    return out


@router.get("/monthly", response_model=Union[List[LeaderboardRow], dict])
def monthly_leaderboard(db: Session = Depends(get_db)):
    if not config.RANKING_ENABLED:
        return {"enabled": False, "message": "Bảng xếp hạng tạm tắt."}
    now_vn = datetime.utcnow() + timedelta(hours=7)
    month_start_vn = now_vn.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_start_utc = month_start_vn - timedelta(hours=7)
    return _compute_leaderboard(db, since=month_start_utc)


@router.get("", response_model=Union[List[LeaderboardRow], dict])
def leaderboard(db: Session = Depends(get_db)):
    if not config.RANKING_ENABLED:
        return {
            "enabled": False,
            "message": "Bảng xếp hạng tạm tắt vì kết quả chưa được chấm trên máy chủ.",
        }
    return _compute_leaderboard(db)
