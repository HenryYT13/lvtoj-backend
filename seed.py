"""Idempotent seed: default admin + sample problems (public & private) + locked contest."""
from datetime import datetime, timedelta
from sqlalchemy import select

from app.auth import hash_password
from app.config import ADMIN_PASSWORD, ADMIN_USERNAME
from app.database import Base, SessionLocal, engine
from app.models import Contest, ContestProblem, Problem, TestCase, User

APLUSB_MD = r"""Cho hai số nguyên $a$ và $b$. Hãy tính $a + b$.

### Input
Một dòng gồm hai số nguyên $a, b$ $(|a|, |b| \le 10^9)$.

### Output
In ra một số nguyên duy nhất là $a + b$.
"""

SUMSEQ_MD = r"""Cho dãy gồm $n$ số nguyên $a_1, a_2, \ldots, a_n$. Tính tổng
$$S = \sum_{i=1}^{n} a_i$$

**Lưu ý:** Bài này dùng **file I/O**: đọc từ `SUMSEQ.INP`, ghi ra `SUMSEQ.OUT`.

### Input
- Dòng 1: số nguyên $n$ $(1 \le n \le 10^5)$.
- Dòng 2: $n$ số nguyên $a_i$ $(|a_i| \le 10^9)$.

### Output
Một số nguyên $S$.
"""

NUM_MD = r"""**Bài 1. Thẻ số**

Một cửa hàng có $n$ thẻ, trên mỗi thẻ ghi một số nguyên dương. Để đánh giá độ phức tạp của mã số trên thẻ, người ta gọi $\omega(x)$ là số lượng các **ước nguyên tố khác nhau** của số nguyên dương $x$. Ví dụ: $\omega(12) = 2$ vì $12 = 2 \times 2 \times 3$; $\omega(30) = 3$ vì $30 = 2 \times 3 \times 5$; riêng $\omega(1) = 0$.

**Yêu cầu:** Hãy xác định giá trị $\omega$ lớn nhất trong các thẻ và số lượng thẻ đạt giá trị lớn nhất đó.

**Dữ liệu vào:** từ tệp văn bản `num.inp`
- Dòng đầu chứa số nguyên $n$ ($1 \le n \le 2 \times 10^5$);
- Dòng thứ hai chứa $n$ số nguyên dương $a_1, a_2, \dots, a_n$ ($1 \le a_i \le 10^7$).

**Kết quả:** ghi ra tệp văn bản `num.out` gồm một dòng chứa hai số nguyên: giá trị $\omega$ lớn nhất và số lượng thẻ đạt giá trị đó.

*Các số trên một dòng của dữ liệu vào được ghi cách nhau bởi một dấu cách.*

**Ràng buộc:**
- **Ràng buộc 1:** $30\%$ số test có $n \le 1000, a_i \le 1000$;
- **Ràng buộc 2:** $30\%$ số test có $a_i \le 10^6$;
- **Ràng buộc 3:** $40\%$ số test còn lại không có ràng buộc gì thêm.
"""


def tc(i, o, sample=False, idx=0):
    return TestCase(input_data=i, expected_output=o, is_sample=sample, order_index=idx)


def main():
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        # 1. Admin
        if not db.scalar(select(User).where(User.username == ADMIN_USERNAME)):
            db.add(User(username=ADMIN_USERNAME, password_hash=hash_password(ADMIN_PASSWORD), role="admin"))
            print(f"[seed] created admin user '{ADMIN_USERNAME}'")

        # 2. Public problem: APLUSB
        p1 = db.scalar(select(Problem).where(Problem.code == "APLUSB"))
        if not p1:
            p1 = Problem(
                code="APLUSB",
                title="A cộng B",
                statement_md=APLUSB_MD,
                difficulty="easy",
                tags="math,implementation",
                category="Lập trình cơ bản C++",
                points=100.0,
                is_public=True,
                time_limit_ms=1000,
                io_filename=None,
                sample_input="1 2\n",
                sample_output="3\n",
            )
            p1.test_cases = [
                tc("1 2\n", "3\n", True, 0),
                tc("-5 10\n", "5\n", True, 1),
                tc("1000000000 1000000000\n", "2000000000\n", False, 2),
                tc("-1000000000 -1000000000\n", "-2000000000\n", False, 3),
                tc("0 0\n", "0\n", False, 4),
            ]
            db.add(p1)
            print("[seed] created problem APLUSB")

        # 3. Public problem: SUMSEQ
        p2 = db.scalar(select(Problem).where(Problem.code == "SUMSEQ"))
        if not p2:
            p2 = Problem(
                code="SUMSEQ",
                title="Tổng dãy số (File I/O)",
                statement_md=SUMSEQ_MD,
                difficulty="easy",
                tags="implementation,file-io",
                category="Lập trình cơ bản C++",
                points=100.0,
                is_public=True,
                time_limit_ms=1000,
                io_filename="SUMSEQ",
                sample_input="3\n1 2 3\n",
                sample_output="6\n",
            )
            p2.test_cases = [
                tc("3\n1 2 3\n", "6\n", True, 0),
                tc("1\n-7\n", "-7\n", False, 1),
                tc("5\n1000000000 1000000000 1000000000 1000000000 1000000000\n", "5000000000\n", False, 2),
            ]
            db.add(p2)
            print("[seed] created problem SUMSEQ")

        # 4. Public problem: hsbn
        p3 = db.scalar(select(Problem).where(Problem.code == "hsbn"))
        if not p3:
            p3 = Problem(
                code="hsbn",
                title="Hàm số bậc nhất",
                statement_md="Cho hàm số $y = ax + b$ và điểm $x_0$. Hãy tính giá trị $y(x_0)$.\n\n### Input\nBa số nguyên $a, b, x_0$.\n\n### Output\nMột số nguyên duy nhất là kết quả.",
                difficulty="easy",
                tags="math",
                category="CHLOJ",
                points=50.0,
                is_public=True,
                time_limit_ms=1000,
                io_filename=None,
                sample_input="2 3 5\n",
                sample_output="13\n",
            )
            p3.test_cases = [
                tc("2 3 5\n", "13\n", True, 0),
                tc("0 7 10\n", "7\n", False, 1),
                tc("-3 4 -2\n", "10\n", False, 2),
            ]
            db.add(p3)
            print("[seed] created problem hsbn")

        # 5. PRIVATE problem: NUM (Thẻ số) - is_public = False!
        p_num = db.scalar(select(Problem).where(Problem.code == "NUM"))
        if not p_num:
            p_num = Problem(
                code="NUM",
                title="Thẻ số (Bài thi)",
                statement_md=NUM_MD,
                difficulty="medium",
                tags="sieve,number-theory,file-io",
                category="Đề thi chọn HSG",
                points=100.0,
                is_public=False,  # PRIVATE: Only accessible via Contest or Admin!
                time_limit_ms=1000,
                io_filename="num",
                sample_input="8\n1 12 30 7 18 49 210 11\n",
                sample_output="4 1\n",
            )
            p_num.test_cases = [
                tc("8\n1 12 30 7 18 49 210 11\n", "4 1\n", True, 0),
                tc("6\n6 10 15 21 22 26\n", "2 6\n", True, 1),
                tc("5\n1 4 8 16 32\n", "1 4\n", True, 2),
                tc("50\n" + "1 " * 50 + "\n", "0 50\n", False, 3),
                tc("1\n210\n", "4 1\n", False, 4),
            ]
            db.add(p_num)
            print("[seed] created PRIVATE problem NUM")

        db.flush()

        # 6. Sample contest: locked with password "olp2026"
        c = db.scalar(select(Contest).where(Contest.code == "thithu_olp"))
        if not c:
            now = datetime.utcnow()
            c = Contest(
                code="thithu_olp",
                title="Kỳ thi Thử Olympic Tin học 2026",
                description="Chào mừng các bạn đến với Kỳ thi Thử Olympic Tin học 2026.\n\n- Thời gian làm bài: **180 phút**.\n- Đề thi bao gồm 2 bài tập.\n- **Lưu ý:** Bài số 2 (NUM) là bài độc quyền cho kỳ thi, bài giải phải sử dụng file I/O `num.inp` / `num.out`.\n- Mật khẩu tham gia kỳ thi: `olp2026`",
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(days=7),
                password_hash=hash_password("olp2026"),  # Password locked!
                is_public=True,
            )
            db.add(c)
            db.flush()

            # Add APLUSB (problem A) and NUM (problem B)
            db.add(ContestProblem(contest_id=c.id, problem_id=p1.id, points=100.0, order_index=0))
            db.add(ContestProblem(contest_id=c.id, problem_id=p_num.id, points=100.0, order_index=1))
            print("[seed] created sample contest 'thithu_olp' with password 'olp2026'")

        db.commit()
    finally:
        db.close()


if __name__ == "__main__":
    main()
