from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..auth import get_current_user, get_optional_user, require_admin
from ..database import get_db
from ..discord_notify import format_user_label, notify_discord
from ..models import Comment, Contest, ContestParticipant, ContestProblem, Problem, User
from ..moderation_service import moderate_content
from ..notify_service import push_notification
from ..schemas import CommentCreate, CommentOut

router = APIRouter(tags=["comments"])


def _to_comment_out(c: Comment) -> CommentOut:
    return CommentOut(
        id=c.id,
        problem_id=c.problem_id,
        problem_code=c.problem.code if c.problem else None,
        problem_title=c.problem.title if c.problem else None,
        user_id=c.user_id,
        username=c.user.username if c.user else "Ẩn danh",
        user_role=c.user.role if c.user else "student",
        content=c.content,
        is_approved=bool(getattr(c, "is_approved", True)),
        created_at=c.created_at,
    )


@router.get("/api/problems/{problem_id}/comments", response_model=List[CommentOut])
def list_problem_comments(
    problem_id: int,
    contest_id: Optional[int] = None,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    """Fetch comments for a specific problem (approved comments + author's own pending comments; admins see all)."""
    prob = db.get(Problem, problem_id)
    if not prob:
        raise HTTPException(404, "Không tìm thấy bài tập")

    if not user or user.role != "admin":
        now = datetime.utcnow()
        if contest_id is not None:
            c = db.get(Contest, contest_id)
            if c and c.start_time <= now <= c.end_time:
                return []
        if user is not None:
            active_in_contest = db.scalar(
                select(Contest.id)
                .join(ContestParticipant, ContestParticipant.contest_id == Contest.id)
                .join(ContestProblem, ContestProblem.contest_id == Contest.id)
                .where(
                    ContestParticipant.user_id == user.id,
                    ContestProblem.problem_id == problem_id,
                    Contest.start_time <= now,
                    Contest.end_time >= now,
                )
            )
            if active_in_contest:
                return []

    stmt = select(Comment).where(Comment.problem_id == problem_id)
    if user is None:
        stmt = stmt.where(Comment.is_approved == True)
    elif user.role != "admin":
        stmt = stmt.where(or_(Comment.is_approved == True, Comment.user_id == user.id))

    comments = db.scalars(stmt.order_by(Comment.created_at.desc())).all()
    return [_to_comment_out(c) for c in comments]


@router.post("/api/problems/{problem_id}/comments", response_model=CommentOut, status_code=201)
def create_problem_comment(
    problem_id: int,
    body: CommentCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Post a comment on a problem. Moderated by local server filter; non-admin comments require Admin approval."""
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tài khoản của bạn đã bị khóa (banned).")
    muted_until = getattr(user, "comment_muted_until", None)
    if muted_until and muted_until > datetime.utcnow() and user.role != "admin":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Bạn đang bị tạm tắt quyền bình luận đến {muted_until.strftime('%H:%M %d/%m/%Y')} UTC.",
        )

    prob = db.get(Problem, problem_id)
    if not prob:
        raise HTTPException(404, "Không tìm thấy bài tập")

    # Local server-side content filter (No auto-ban, safe educational environment)
    is_clean, reason = moderate_content(body.content, content_type="bình luận")
    if not is_clean:
        raise HTTPException(
            status_code=400,
            detail=f"Bình luận chưa thể đăng do chứa từ ngữ chưa phù hợp: {reason}. Vui lòng chỉnh sửa lại câu từ.",
        )

    comment = Comment(
        problem_id=problem_id,
        user_id=user.id,
        content=body.content.strip(),
        is_approved=(user.role == "admin"),
    )
    db.add(comment)
    db.commit()
    db.refresh(comment)

    notify_discord(
        f"💬 Bình luận mới — [{prob.code}] {prob.title}",
        description=comment.content[:1000],
        color=0xA855F7,
        fields=[
            {"name": "Người dùng", "value": format_user_label(user)},
            {"name": "Trạng thái", "value": "Đã duyệt (Admin)" if comment.is_approved else "Chờ Admin duyệt"},
        ],
        moderation=("approve_comment", "reject_comment", comment.id) if not comment.is_approved else None,
    )

    return _to_comment_out(comment)


@router.get("/api/comments/pending", response_model=List[CommentOut])
def list_pending_comments(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """List all unapproved comments awaiting Admin review."""
    comments = db.scalars(
        select(Comment).where(Comment.is_approved == False).order_by(Comment.created_at.desc())
    ).all()
    return [_to_comment_out(c) for c in comments]


@router.post("/api/comments/{comment_id}/approve", response_model=CommentOut)
def approve_comment(
    comment_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    comment = db.get(Comment, comment_id)
    if not comment:
        raise HTTPException(404, "Không tìm thấy bình luận")
    comment.is_approved = True
    db.commit()
    db.refresh(comment)
    push_notification(
        db,
        comment.user_id,
        "💬 Bình luận của bạn đã được duyệt",
        f"Bình luận của bạn ở bài #{comment.problem_id} đã được hiển thị.",
        kind="approval",
        link=f"/problems/{comment.problem_id}",
    )
    return _to_comment_out(comment)


@router.delete("/api/comments/{comment_id}", status_code=204)
def delete_comment(
    comment_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Delete a comment (only author or admin can delete)."""
    comment = db.get(Comment, comment_id)
    if not comment:
        raise HTTPException(404, "Không tìm thấy bình luận")

    if comment.user_id != user.id and user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Bạn không có quyền xóa bình luận này")

    target_uid = comment.user_id
    pid = comment.problem_id
    db.delete(comment)
    db.commit()
    if user.role == "admin" and target_uid != user.id:
        push_notification(
            db,
            target_uid,
            "❌ Bình luận của bạn đã bị xóa",
            f"Quản trị viên đã từ chối hoặc xóa bình luận của bạn ở bài #{pid}.",
            kind="approval",
            link=f"/problems/{pid}",
        )
    return Response(status_code=204)
