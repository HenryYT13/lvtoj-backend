"""CLI runner for Themis-style test directory import."""

import argparse
import os
import sys

# Add backend directory to sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.database import Base, SessionLocal, engine
from app.themis_importer import import_themis_contest_db, inspect_themis_directory


def main():
    parser = argparse.ArgumentParser(description="Nhập đề thi Themis & test cases vào LVTOJ")
    parser.add_argument("path", help="Đường dẫn tới thư mục Test hoặc thư mục đề thi")
    parser.add_argument("--category", default="Đề thi HSG Bắc Ninh 2025 - 2026", help="Nhóm / Danh mục bài tập")
    parser.add_argument("--private", action="store_true", help="Đặt bài ở chế độ riêng tư (chỉ mở trong kỳ thi)")
    args = parser.parse_args()

    Base.metadata.create_all(bind=engine)
    print(f"Đang quét thư mục: {args.path}")

    db = SessionLocal()
    try:
        imported = import_themis_contest_db(
            db=db,
            directory_path=args.path,
            category=args.category,
            is_public=not args.private,
        )
        print("\n" + "=" * 50)
        print(f"HOÀN TẤT: Đã nhập {len(imported)} bài tập!")
        for item in imported:
            print(f"- {item['code']} ({item['title']}): {item['test_count']} tests (I/O: {item['io_filename']})")
        print("=" * 50)
    finally:
        db.close()


if __name__ == "__main__":
    main()
