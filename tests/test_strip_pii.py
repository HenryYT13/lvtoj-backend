import unittest
from unittest.mock import patch
from app.pdf2md_service import strip_student_pii, validate_no_remaining_pii
from app.testgen_service import generate_tests_with_groq


class TestStripStudentPII(unittest.TestCase):
    def test_sample_1_standard_exam_header(self):
        """Mẫu 1: Đề thi có nhãn chuẩn (Họ và tên thí sinh, SBD, Phòng thi, Giám thị, Email, SĐT)."""
        sample = (
            "SỞ GIÁO DỤC VÀ ĐÀO TẠO\n"
            "KỲ THI CHỌN HỌC SINH GIỎI TIN HỌC\n"
            "Họ và tên thí sinh: Nguyễn Văn An\n"
            "Số báo danh: 123456\n"
            "Phòng thi: 05\n"
            "Giám thị 1: Trần Thị Bình\n"
            "Liên hệ ban tổ chức: btc.hsg@school.edu.vn hoặc 0912345678\n"
            "Bài 1: Tính tổng hai số nguyên A và B.\n"
        )
        cleaned = strip_student_pii(sample)
        print("\n--- SAMPLE 1 CLEANED ---\n" + cleaned)
        # Kiểm tra các nhãn chuẩn đã bị xóa
        self.assertNotIn("Nguyễn Văn An", cleaned)
        self.assertNotIn("123456", cleaned)
        self.assertNotIn("Phòng thi: 05", cleaned)
        self.assertNotIn("Trần Thị Bình", cleaned)
        self.assertNotIn("btc.hsg@school.edu.vn", cleaned)
        self.assertNotIn("0912345678", cleaned)
        self.assertIn("Bài 1: Tính tổng hai số nguyên A và B.", cleaned)

    def test_sample_2_unlabeled_names_and_table(self):
        """Mẫu 2: Đề có tên thí sinh không nhãn hoặc dạng bảng điểm/danh sách."""
        sample = (
            "DANH SÁCH THÍ SINH PHÒNG 12\n"
            "STT | Họ tên | Trường | SBD\n"
            "1 | Lê Thị Cúc | THCS Lê Văn Tám | HSG001\n"
            "2 | Phạm Minh Đức | THCS Nguyễn Du | HSG002\n"
            "Học sinh thực hiện bài làm: Hoàng Văn Em\n"
            "Bài 2: Đếm số nguyên tố trong đoạn [L, R].\n"
        )
        cleaned = strip_student_pii(sample)
        print("\n--- SAMPLE 2 CLEANED ---\n" + cleaned)
        self.assertNotIn("Lê Thị Cúc", cleaned)
        self.assertNotIn("Phạm Minh Đức", cleaned)
        self.assertNotIn("Hoàng Văn Em", cleaned)
        self.assertNotIn("HSG001", cleaned)
        self.assertNotIn("HSG002", cleaned)
        self.assertIn("Bài 2: Đếm số nguyên tố trong đoạn [L, R].", cleaned)

    def test_sample_3_mixed_pii_formats(self):
        """Mẫu 3: Tên không nhãn đứng riêng, SĐT có dấu chấm/khoảng trắng, email viết hoa."""
        sample = (
            "Đề thi thử Tin học 2026\n"
            "Thí sinh: Võ Thị Hoa\n"
            "SBD: 998877\n"
            "Giám thị: Đặng Quốc Bảo - SĐT: 0987.654.321\n"
            "Email nộp bài: NOPBAI@GMAIL.COM\n"
            "Người ra đề: Thầy Hùng\n"
            "Bài 3: Tìm đường đi ngắn nhất.\n"
        )
        cleaned = strip_student_pii(sample)
        print("\n--- SAMPLE 3 CLEANED ---\n" + cleaned)
        self.assertNotIn("Võ Thị Hoa", cleaned)
        self.assertNotIn("998877", cleaned)
        self.assertNotIn("0987.654.321", cleaned)
        self.assertNotIn("NOPBAI@GMAIL.COM", cleaned)
        self.assertNotIn("@", cleaned)
        self.assertNotIn("Thầy Hùng", cleaned)
        self.assertIn("Bài 3: Tìm đường đi ngắn nhất.", cleaned)

    def test_block_external_ai_if_pii_remains(self):
        """Nhánh chặn: nếu sau lọc vẫn còn mẫu email/SĐT/SBD thì phải raise ValueError và KHÔNG gọi Groq/DeepSeek."""
        with self.assertRaises(ValueError):
            validate_no_remaining_pii("Đề bài có chứa SBD: HSG999")
        with self.assertRaises(ValueError):
            validate_no_remaining_pii("Liên hệ test@example.com")
        with self.assertRaises(ValueError):
            validate_no_remaining_pii("SĐT: 0912.345.678")

        with patch("urllib.request.urlopen") as mock_url:
            with self.assertRaises(ValueError):
                generate_tests_with_groq("Bài tập có chứa SBD: 123456 ở giữa dòng.", api_key="gsk_fake_key")
            self.assertEqual(mock_url.call_count, 0)

    def test_latex_preserved(self):
        """Xác nhận các ký tự LaTeX (\\leq, \\lambda, \\frac) còn nguyên sau khi lọc PII."""
        sample = r"Cho $1 \leq n \leq 10^5$, $\lambda = \frac{a}{b}$."
        cleaned = strip_student_pii(sample)
        self.assertIn(r"\leq", cleaned)
        self.assertIn(r"\lambda", cleaned)
        self.assertIn(r"\frac{a}{b}", cleaned)

    def test_false_positive_clean_problem_with_table_and_hsg(self):
        """Đề thật không có PII, có bảng ví dụ input/output và chữ 'HSG' không bị chặn hay mất dòng."""
        sample = (
            "### Bài 1: Kỳ thi HSG Tin học\n"
            "Cho mảng $A$ gồm $n$ số nguyên ($1 \\leq n \\leq 10^5$).\n"
            "| Input | Output |\n"
            "| --- | --- |\n"
            "| 3 5 | 8 |\n"
            "| 10 20 | 30 |\n"
        )
        cleaned = strip_student_pii(sample)
        validate_no_remaining_pii(cleaned)
        for line in sample.strip().splitlines():
            self.assertIn(line, cleaned)


if __name__ == "__main__":
    unittest.main()
