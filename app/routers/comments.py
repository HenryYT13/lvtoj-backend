from typing import List

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import get_db
from ..models import Comment, Problem, User
from ..moderation_service import moderate_content
from ..schemas import CommentCreate, CommentOut

router = APIRouter(tags=["comments"])


@router.get("/api/problems/{problem_id}/comments", response_model=List[CommentOut])
def list_problem_comments(problem_id: int, db: Session = Depends(get_db)):
    """Fetch comments for a specific problem."""
    prob = db.get(Problem, problem_id)
    if not prob:
        raise HTTPException(404, "Không tìm thấy bài tập")

    comments = db.scalars(
        select(Comment)
        .where(Comment.problem_id == problem_id)
        .order_by(Comment.created_at.desc())
    ).all()

    result = []
    for c in comments:
        result.append(
            CommentOut(
                id=c.id,
                problem_id=c.problem_id,
                user_id=c.user_id,
                username=c.user.username if c.user else "Ẩn danh",
                user_role=c.user.role if c.user else "student",
                content=c.content,
                created_at=c.created_at,
            )
        )
    return result


@router.post("/api/problems/{problem_id}/comments", response_model=CommentOut, status_code=201)
def create_problem_comment(
    problem_id: int,
    body: CommentCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Post a comment on a problem. Moderated by Groq AI; violating content results in immediate ban."""
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tài khoản của bạn đã bị khóa (banned).")

    prob = db.get(Problem, problem_id)
    if not prob:
        raise HTTPException(404, "Không tìm thấy bài tập")

    # Groq AI moderation (consumes minimal tokens, < 30 tokens)
    is_clean, reason = moderate_content(body.content, content_type="bình luận")
    if not is_clean:
        # Auto-ban the user immediately as requested
        user.is_banned = True
        user.role = "banned"
        db.commit()
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Bình luận bị từ chối do vi phạm quy chuẩn học đường: {reason}. "
            "Tài khoản của bạn đã bị khóa (banned) do phát tán nội dung không phù hợp.",
        )

    comment = Comment(
        problem_id=problem_id,
        user_id=user.id,
        content=body.content.strip(),
    )
    db.add(comment)
    db.commit()
    db.refresh(comment)

    return CommentOut(
        id=comment.id,
        problem_id=comment.problem_id,
        user_id=comment.user_id,
        username=user.username,
        user_role=user.role,
        content=comment.content,
        created_at=comment.created_at,
    )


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

    db.delete(comment)
    db.commit()
    return Response(status_code=204)
