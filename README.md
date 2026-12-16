# Voucher Alert Bot VN (Shopee · Lazada · Sendo)

Bot Python **không cần cài thư viện ngoài** (`Python 3.12+` stdlib), tự động theo dõi voucher/mã giảm giá từ **các nguồn chính thống** (ACCESSTRADE Vietnam API, Shopee Affiliate Open API, Lazada Open Platform API, RSS/Atom, JSON feeds), chống báo trùng bằng SQLite WAL và bắn thông báo tức thì về **Telegram**, **Discord**, **Console** và **Windows Toast**.

> Lưu ý kỹ thuật: Bot **không** vượt CAPTCHA / chống bot (Shopee/Lazada/Sendo chặn scrape trực tiếp ở cổng người mua). Dùng API Affiliate/ACCESSTRADE hoặc RSS/JSON feed giúp bot chạy bền 24/7 và hợp lệ.

## Cấu trúc thư mục
- `voucher_bot.py` — Bot chính (parser mã/giảm giá/đơn tối thiểu, SQLite dedup, 5 nguồn dữ liệu, 4 kênh thông báo, backoff tự động khi lỗi).
- `config.json` — Chu kỳ quét, bộ lọc từ khóa/mức giảm, danh sách nguồn RSS/JSON, bật/tắt kênh thông báo.
- `.env.example` — Mẫu điền token/API key (sao chép thành `.env`).
- `run.cmd` — Lệnh chạy nhanh trên Windows.
- `tests/test_bot.py` — Bộ unit test kiểm chứng parser, chữ ký API, SQLite dedup, filter, RSS/Atom/JSON và payload thông báo.

## Chạy thử ngay (không cần API key)
```cmd
cd /d D:\Liqi\voucher-bot
run.cmd demo
run.cmd test
```
Chạy `run.cmd demo` lần 2 sẽ thấy **`sent=0 duplicates=5`** — chứng minh SQLite chống spam trùng hoạt động chuẩn.

## Cài đặt nhận thông báo thật trên Telegram (khuyên dùng)
1. Sao chép `.env.example` thành `.env`.
2. Trên Telegram mở **`@BotFather`** → gửi `/newbot` → lấy `TELEGRAM_BOT_TOKEN` dán vào `.env`.
3. Gửi 1 tin nhắn bất kỳ cho bot vừa tạo, rồi mở `https://api.telegram.org/bot<TOKEN>/getUpdates` để lấy `chat.id` → dán vào `TELEGRAM_CHAT_ID`.
4. (Tùy chọn) Gắn `DISCORD_WEBHOOK_URL` nếu muốn báo song song vào kênh Discord.
5. Kiểm tra kết nối:
   ```cmd
   run.cmd test-notify
   ```

## Cắm nguồn lấy voucher Shopee, Lazada, Sendo
Điền 1 hoặc nhiều nguồn bạn có tài khoản trong `.env` / `config.json`:
1. **ACCESSTRADE Vietnam API v1** (khuyên dùng nhất — 1 key gom cả 3 sàn): điền `ACCESSTRADE_API_KEY`. Có thể đối chiếu `merchant` slug thực tế bằng `GET https://api.accesstrade.vn/v1/offers_informations/merchant_list`.
2. **Shopee Affiliate Open API (GraphQL)**: điền `SHOPEE_AFFILIATE_APP_ID` và `SHOPEE_AFFILIATE_SECRET` (bot tự ký `SHA256 Credential=...,Timestamp=...,Signature=...`).
3. **Lazada Open Platform API**: điền `LAZADA_APP_KEY`, `LAZADA_APP_SECRET`, `LAZADA_ACCESS_TOKEN` (bot tự ký HMAC-SHA256 chữ hoa).
4. **RSS / Atom / JSON Feed riêng**: thêm vào mảng `rss_feeds` hoặc `json_feeds` trong `config.json`:
   ```json
   "rss_feeds": [
     { "name": "feed-ma-giam-gia", "url": "https://example.com/feed.xml", "platform": "unknown", "enabled": true }
   ]
   ```

## Lệnh sử dụng
- `run.cmd` — Chạy nền liên tục (mặc định `300s`/lượt + random jitter, tự backoff khi 1 nguồn lỗi).
- `run.cmd once` — Quét đúng 1 lượt rồi thoát (hợp gắn **Windows Task Scheduler**).
- `run.cmd stats` — Xem tổng số voucher đã lưu theo từng sàn.
- `run.cmd test-notify` — Gửi tin nhắn kiểm tra tới Telegram/Discord/Windows Toast.
- `run.cmd demo` — Chạy dữ liệu mẫu Shopee/Lazada/Sendo để kiểm tra luồng.
- `run.cmd test` — Chạy unit test.
