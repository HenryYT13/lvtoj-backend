# Báo cáo Cập nhật Bảo vệ Quyền riêng tư & Quản lý Dữ liệu

**Hệ thống**: LVTOJ (Lê Văn Tám Online Judge)  
**Ngày cập nhật**: 17/11/2026  
**Mục tiêu**: Báo cáo trung thực, chuẩn xác và có thể kiểm chứng về phạm vi xử lý dữ liệu, các luồng gọi mạng và trạng thái mã nguồn trước khi duyệt commit.

---

## 1. Định nghĩa Phạm vi & Bản chất Xử lý Dữ liệu (Không dùng thuật ngữ sai "100% on-premise")

Khẳng định toàn bộ hệ thống "100% on-premise" là **không chính xác**. Hệ thống LVTOJ hiện tại vận hành theo mô hình lai (hybrid), cụ thể:

- **Dữ liệu học sinh (Xử lý cục bộ trên máy chủ nội bộ - Không gọi mạng):**
  - Hệ thống chỉ thu thập tên đăng nhập và mật khẩu. Không thu thập email, họ tên, số điện thoại, ngày sinh, địa chỉ.
  - Tên đăng nhập (`username`) khi đăng ký tài khoản.
  - Nội dung thảo luận / bình luận bài tập (`comments`).
  - Luồng bình luận và đăng ký không gửi dữ liệu ra ngoài (chỉ kiểm duyệt cục bộ bằng bộ tách từ và regex ranh giới từ trên máy chủ). Luồng tách đề và sinh test gửi nội dung đề (đã lọc PII một phần) tới Groq/DeepSeek.
- **Nội dung đề bài do giáo viên nạp (Gửi tới nhà cung cấp AI nước ngoài):**
  - Luồng bóc tách đề thi từ tệp PDF/Word (`/api/problems/pdf2md`) trong `app/pdf2md_service.py`.
  - Luồng sinh bộ test case mẫu (`/api/problems/generate-tests`) trong `app/testgen_service.py`.
  - Hai luồng này gửi nội dung văn bản đề bài ra ngoài tới các nhà cung cấp AI (Groq API, DeepSeek API) để xử lý Markdown và thuật toán sinh test.

**Tuyên bố chính xác dùng cho điều khoản và chính sách:**
> *"Bình luận và tên đăng nhập của học sinh được xử lý trên máy chủ nội bộ. Nội dung đề do giáo viên nạp được gửi tới nhà cung cấp AI nước ngoài để tách đề và sinh test."*

---

## 2. Quy tắc Quản lý Dữ liệu Đề thi & Hạn chế của Lọc PII

- **Hạn chế kỹ thuật của `strip_student_pii`:**
  - Hàm `strip_student_pii` trong `app/pdf2md_service.py` sử dụng regex dựa trên nhãn từ khóa (ví dụ: `Họ tên thí sinh:`, `SBD:`, `Phòng thi:`).
  - Phương pháp này **không thể bảo đảm 100%** lọc sạch thông tin cá nhân trong các trường hợp: tên học sinh xuất hiện dạng bảng điểm, cột danh sách không có nhãn tiền tố, bài làm của thí sinh, hoặc chữ ký viết tay.
- **Biện pháp kỹ thuật bổ sung (Defense-in-depth):**
  - Đã tích hợp `strip_student_pii` vào cả luồng sinh test `generate_tests_with_groq` (`app/testgen_service.py`) để lọc trước khi gửi `statement_md` sang Groq/DeepSeek.
- **Quy tắc bắt buộc cho Ban Quản trị và Giáo viên (Admin Policy):**
  - **CHỈ TẢI ĐỀ TRẮNG:** Giáo viên chỉ tải lên tệp văn bản chứa nội dung đề bài thuần túy.
  - **TUYỆT ĐỐI KHÔNG TẢI:** Danh sách thí sinh, danh sách phòng thi, bảng điểm, bài làm của học sinh hoặc các tài liệu có chứa thông tin cá nhân khác.
  - Cảnh báo quy tắc bảo mật này đã được bổ sung trực tiếp vào giao diện tải tệp tại trang Quản trị (`src/pages/AdminPage.jsx`).

---

## 3. Báo cáo Nguyên văn Hàm `scan_users_violations` trong `app/routers/users.py`

Hàm `scan_users_violations` được giữ lại phục vụ Ban Giám hiệu / Quản trị viên rà soát các tên tài khoản nghi vấn vi phạm văn hóa học đường.

### Nguyên văn mã nguồn:
```python
@router.post("/scan-violations")
def scan_users_violations(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    """Review usernames to report suspicious accounts for manual Admin review (No auto-ban)."""
    users = db.scalars(select(User).where(User.id != admin.id)).all()
    results = []
    for u in users:
        is_clean, reason = moderate_content(u.username, content_type="tên đăng nhập")
        if not is_clean:
            results.append({"id": u.id, "username": u.username, "flagged": True, "reason": reason})
        else:
            results.append({"id": u.id, "username": u.username, "flagged": False, "reason": "Hợp lệ"})
    return {
        "scanned_count": len(users),
        "flagged_count": sum(1 for r in results if r["flagged"]),
        "results": results,
    }
```

### Đánh giá và Xác nhận Kỹ thuật:
1. **Không tự động khóa tài khoản (Zero Auto-Ban):**
   - Không có bất kỳ dòng lệnh nào thay đổi `u.is_banned` hay `u.role`.
   - Không thực hiện lệnh `db.commit()` ghi đè cơ sở dữ liệu đối với người dùng.
2. **Không gọi mạng ra ngoài:**
   - Hàm gọi `moderate_content()`, vốn chỉ sử dụng bộ lọc từ ngữ cục bộ (token-based regex) trên máy chủ nội bộ.
3. **Mục đích:**
   - Trả về danh sách tổng hợp định dạng JSON (`flagged: True/False`) để Admin xem xét thủ công bằng mắt, hỗ trợ bảo vệ quyền lợi học tập của học sinh và tránh lỗi Scunthorpe.

---

## 4. Đính chính về Nguyên nhân Lỗi 503

- **Đính chính:** Lỗi `503 No capacity available for model gemini-...` xuất hiện trong quá trình làm việc là lỗi quá tải tạm thời từ hạ tầng API của công cụ lập trình / AI assistant (Gemini), **hoàn toàn không phải lỗi từ server production của LVTOJ**.
- Khẳng định trước đây cho rằng lỗi do "gửi request tới prod" là suy đoán không có cơ sở kỹ thuật và đã được loại bỏ khỏi toàn bộ tài liệu.

---

## 5. Giới hạn của Bộ Kiểm thử & Yêu cầu Kiểm tra Mạng Production

- **Giới hạn của kiểm thử cục bộ (`backend/tests/test_moderation_privacy.py`):**
  - Cả 4 test case đều chạy trên môi trường phát triển cục bộ với cơ sở dữ liệu SQLite in-memory.
  - `test_c` sử dụng `unittest.mock` để đếm số lần gọi `urllib.request.urlopen`. Việc test pass chỉ chứng minh code chạy trong kịch bản test không phát sinh lời gọi qua thư viện `urllib`.
  - Bộ test này **không chứng minh được** cấu hình mạng thực tế hay mã nguồn đang chạy trên production.
- **Yêu cầu bắt buộc sau khi Deploy:**
  - Đội ngũ kỹ thuật phải trực tiếp kiểm tra log lưu lượng mạng ra (egress traffic / firewall logs / tcpdump) trên máy chủ production để giám sát và xác nhận không có kết nối bất thường từ tiến trình backend trong các phiên học sinh đăng nhập và bình luận.

---

## 6. Kết quả Xây dựng Giao diện (Frontend Build)

### Kiểm tra Import `Spinner`:
- Thành phần `Spinner` trong `src/pages/AdminPage.jsx` **vẫn đang được sử dụng hợp lệ tại 10 vị trí khác nhau** (trạng thái tải danh sách, lưu bài tập, lưu kỳ thi, xuất bản dữ liệu). Việc giữ lại `Spinner` trong file import là đúng và cần thiết.

### Output đầy đủ của lệnh `npm run build`:
```bash
$ cd frontend && npm run build

> lvtoj-frontend@1.0.0 build
> vite build

vite v8.3.6 building client environment for production...
transforming (250) node_modules/mdast-util-to-markdown/lib/handle/code.js
transforming (251) node_modules/mdast-util-to-markdown/lib/util/track.js
transforming (252) node_modules/mdast-util-to-markdown/lib/handle/image.js
transforming (249) node_modules/mdast-util-to-markdown/lib/handle/heading.js
transforming (330) src/index.css
✓ 331 modules transformed.
rendering chunks (1)...computing gzip size...
dist/index.html                                         0.49 kB │ gzip:   0.32 kB
dist/assets/pyodideWorker-CRGq1VQi.js                   2.71 kB
dist/assets/cppWorker-BFhQpQCE.js                       3.07 kB
dist/assets/KaTeX_Size3-Regular-CTq5MqoE.woff           4.42 kB
dist/assets/cppRunnerWorker-D_C-SQMN.js                 4.44 kB
dist/assets/KaTeX_Size4-Regular-Dl5lxZxV.woff2          4.92 kB
dist/assets/KaTeX_Size2-Regular-Dy4dx90m.woff2          5.20 kB
dist/assets/KaTeX_Size1-Regular-mCD8mA8B.woff2          5.46 kB
dist/assets/KaTeX_Size4-Regular-BF-4gkZK.woff           5.98 kB
dist/assets/KaTeX_Size2-Regular-oD1tc_U0.woff           6.18 kB
dist/assets/KaTeX_Size1-Regular-C195tn64.woff           6.49 kB
dist/assets/KaTeX_Caligraphic-Regular-Di6jR-x-.woff2    6.90 kB
dist/assets/KaTeX_Caligraphic-Bold-Dq_IR9rO.woff2       6.91 kB
dist/assets/KaTeX_Size3-Regular-DgpXs0kz.ttf            7.58 kB
dist/assets/KaTeX_Caligraphic-Regular-CTRA-rTL.woff     7.65 kB
dist/assets/KaTeX_Caligraphic-Bold-BEiXGLvX.woff        7.71 kB
dist/assets/KaTeX_Script-Regular-D3wIWfF6.woff2         9.64 kB
dist/assets/KaTeX_SansSerif-Regular-DDBCnlJ7.woff2     10.34 kB
dist/assets/KaTeX_Size4-Regular-DWFBv043.ttf           10.36 kB
dist/assets/KaTeX_Script-Regular-D5yQViql.woff         10.58 kB
dist/assets/KaTeX_Fraktur-Regular-CTYiF6lA.woff2       11.31 kB
dist/assets/KaTeX_Fraktur-Bold-CL6g_b3V.woff2          11.34 kB
dist/assets/KaTeX_Size2-Regular-B7gKUWhC.ttf           11.50 kB
dist/assets/KaTeX_SansSerif-Italic-C3H0VqGB.woff2      12.02 kB
dist/assets/KaTeX_SansSerif-Bold-D1sUS0GD.woff2        12.21 kB
dist/assets/KaTeX_Size1-Regular-Dbsnue_I.ttf           12.22 kB
dist/assets/KaTeX_SansSerif-Regular-CS6fqUqJ.woff      12.31 kB
dist/assets/KaTeX_Caligraphic-Regular-wX97UBjC.ttf     12.34 kB
dist/assets/KaTeX_Caligraphic-Bold-ATXxdsX0.ttf        12.36 kB
dist/assets/KaTeX_Fraktur-Regular-Dxdc4cR9.woff        13.20 kB
dist/assets/KaTeX_Fraktur-Bold-BsDP51OF.woff           13.29 kB
dist/assets/KaTeX_Typewriter-Regular-CO6r4hn1.woff2    13.56 kB
dist/assets/KaTeX_SansSerif-Italic-DN2j7dab.woff       14.11 kB
dist/assets/KaTeX_SansSerif-Bold-DbIhKOiC.woff         14.40 kB
dist/assets/KaTeX_Typewriter-Regular-C0xS9mPB.woff     16.02 kB
dist/assets/KaTeX_Math-BoldItalic-CZnvNsCZ.woff2       16.40 kB
dist/assets/KaTeX_Math-Italic-t53AETM-.woff2           16.44 kB
dist/assets/KaTeX_Script-Regular-C5JkGWo-.ttf          16.64 kB
dist/assets/KaTeX_Main-BoldItalic-DxDJ3AOS.woff2       16.78 kB
dist/assets/KaTeX_Main-Italic-NWA7e6Wa.woff2           16.98 kB
dist/assets/KaTeX_Math-BoldItalic-iY-2wyZ7.woff        18.66 kB
dist/assets/KaTeX_Math-Italic-DA0__PXp.woff            18.74 kB
dist/assets/KaTeX_Main-BoldItalic-SpSLRI95.woff        19.41 kB
dist/assets/KaTeX_SansSerif-Regular-BNo7hRIc.ttf       19.43 kB
dist/assets/KaTeX_Fraktur-Regular-CB_wures.ttf         19.57 kB
dist/assets/KaTeX_Fraktur-Bold-BdnERNNW.ttf            19.58 kB
dist/assets/KaTeX_Main-Italic-BMLOBm91.woff            19.67 kB
dist/assets/KaTeX_SansSerif-Italic-YYjJ1zSn.ttf        22.36 kB
dist/assets/KaTeX_SansSerif-Bold-CFMepnvq.ttf          24.50 kB
dist/assets/KaTeX_Main-Bold-Cx986IdX.woff2             25.32 kB
dist/assets/KaTeX_Main-Regular-B22Nviop.woff2          26.27 kB
dist/assets/KaTeX_Typewriter-Regular-D3Ib7_Hf.ttf      27.55 kB
dist/assets/KaTeX_AMS-Regular-BQhdFMY1.woff2           28.07 kB
dist/assets/KaTeX_Main-Bold-Jm3AIy58.woff              29.91 kB
dist/assets/KaTeX_Main-Regular-Dr94JaBh.woff           30.77 kB
dist/assets/KaTeX_Math-BoldItalic-B3XSjfu4.ttf         31.19 kB
dist/assets/KaTeX_Math-Italic-flOr_0UB.ttf             31.30 kB
dist/assets/KaTeX_Main-BoldItalic-DzxPMmG6.ttf         32.96 kB
dist/assets/KaTeX_AMS-Regular-DMm9YOAa.woff            33.51 kB
dist/assets/KaTeX_Main-Italic-3WenGoN9.ttf             33.58 kB
dist/assets/KaTeX_Main-Bold-waoOVXN0.ttf               51.33 kB
dist/assets/KaTeX_Main-Regular-ypZvNtVU.ttf            53.58 kB
dist/assets/KaTeX_AMS-Regular-DRggAlZN.ttf             63.63 kB
dist/assets/index-Cojr5ygE.css                         90.55 kB │ gzip:  18.32 kB
dist/assets/index-B7GUy2wM.js                         911.31 kB │ gzip: 263.42 kB

✓ built in 604ms
Exit Code: 0
```

---

## 7. Các Công việc Tồn đọng Cần Thực hiện (Checklist)

1. **Rotate GROQ API Key ngay lập tức:**
   - Do GROQ Key từng xuất hiện trong log/báo cáo trước đây, Ban Quản trị cần truy cập bảng điều khiển Groq, thu hồi (revoke) key hiện tại và khởi tạo key mới.
   - Cấu hình key mới vào biến môi trường bí mật trên máy chủ (`.env`), không commit lên git repository.
2. **Xác định Cán bộ Chịu trách nhiệm Quản lý Dữ liệu (Data Protection Officer):**
   - Ban Giám hiệu trường THCS Lê Văn Tám cần phân công cụ thể cán bộ quản lý phê duyệt nội dung đề thi khi giáo viên tải lên hệ thống nhằm tuân thủ Nghị định 13/2023/NĐ-CP.
