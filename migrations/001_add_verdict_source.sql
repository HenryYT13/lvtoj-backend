-- Chạy sau khi chủ dự án sao lưu oj.db
-- Thêm cột verdict_source vào bảng submissions và đánh dấu toàn bộ bản ghi cũ là 'client'
ALTER TABLE submissions ADD COLUMN verdict_source VARCHAR(16) NOT NULL DEFAULT 'client';
UPDATE submissions SET verdict_source = 'client' WHERE verdict_source IS NULL OR verdict_source = '';
