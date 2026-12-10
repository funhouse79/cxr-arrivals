# Chuyến bay đến Sân bay Cam Ranh (CXR) – ước tính lượng khách

Web app tĩnh hiển thị các chuyến bay **đến** sân bay Cam Ranh (nội địa và quốc tế), ước tính số khách theo loại máy bay,
và tự cập nhật **mỗi 6 tiếng** bằng GitHub Actions. Miễn phí hoàn toàn (GitHub Actions + GitHub Pages).

## Cấu trúc
| Đường dẫn | Nội dung |
|---|---|
| `fetcher/fetch.py` | Lấy dữ liệu, ước tính khách, ghi `data/flights.json` và `web/data.js` (chỉ dùng thư viện chuẩn Python) |
| `config/seats.json` | Số ghế theo loại máy bay / theo hãng, hệ số lấp đầy (load factor) – **chỉnh ở đây để ước tính sát hơn** |
| `config/airlines.json`, `config/icao_prefix_country.json` | Bảng tra hãng bay, quốc gia theo mã sân bay |
| `data/official_stats.json` | Nhập tay số liệu khách quốc tế chính thức theo tháng để đối chiếu |
| `web/index.html` | Dashboard |
| `.github/workflows/update.yml` | Chạy 6 tiếng/lần, lưu dữ liệu và đăng lên GitHub Pages |

## Nguồn dữ liệu
1. **AeroDataBox** (khuyên dùng) – có số hiệu, hãng, loại máy bay, nơi khởi hành, cả lịch bay sắp tới.
   Đăng ký tại RapidAPI (tìm "AeroDataBox"), gói Basic miễn phí. Mỗi lần chạy gọi 2 lần (12h trước + 12h tới) → ~180 lần/tháng.
   Nếu vượt hạn mức, đặt `ADB_FUTURE_HOURS=0` trong workflow để chỉ còn ~90 lần/tháng.
2. **OpenSky Network** (miễn phí, tự dùng khi không có khoá) – trễ ~1 ngày, không có lịch tương lai, có thể thiếu chuyến.
   Nên tạo tài khoản và API client để có hạn mức cao hơn.
3. `SOURCE=sample` – dữ liệu giả lập để xem giao diện.

## Cài đặt (khoảng 10 phút)
1. Tạo repo mới trên GitHub, đẩy thư mục này lên.
2. **Settings → Secrets and variables → Actions → New repository secret**: thêm `RAPIDAPI_KEY`
   (tuỳ chọn thêm `OPENSKY_CLIENT_ID`, `OPENSKY_CLIENT_SECRET`).
3. **Settings → Pages → Source: GitHub Actions**.
4. **Actions → "Cập nhật chuyến bay CXR" → Run workflow** để chạy lần đầu. Sau đó tự chạy lúc 07:17, 15:17, 23:17 giờ VN.
5. Web ở địa chỉ `https://<tên-github>.github.io/<tên-repo>/`.

Chạy thử trên máy: `SOURCE=sample python fetcher/fetch.py` rồi mở `web/index.html`.

## Dữ liệu lịch sử & so sánh cùng kỳ
- Dữ liệu lưu theo tháng trong `data/flights/YYYY-MM.json`; web dùng bản tổng hợp gọn (`web/data.js`), chi tiết từng chuyến chỉ giữ 60 ngày gần nhất.
- Lấy dần lịch sử (lùi từ hôm qua về `BACKFILL_FROM`, mặc định 2025-01-01), tiến độ lưu ở `data/backfill_state.json`:
  - Chạy tay: Actions → Run workflow → nhập `backfill_days` (vd. 30 = 60 lần gọi API).
  - Tự động: tạo biến repo `BACKFILL_DAYS` (Settings → Secrets and variables → Actions → Variables), mỗi lần chạy (6 tiếng/lần) lấy thêm tối đa chừng ấy ngày (mặc định 2), tự dừng để chừa đủ hạn mức RapidAPI.
- Khi hết hạn mức API, phần lấy lịch sử tự dừng và tiếp tục ở lần sau.

## Cách ước tính khách
`khách = số ghế (theo loại máy bay, ưu tiên cấu hình riêng của hãng) × hệ số lấp đầy` (mặc định nội địa 80%, quốc tế 85%).
Chuyến huỷ = 0. Số ghế là cấu hình phổ biến, có thể lệch vài chục ghế tuỳ máy bay cụ thể.

## Xuất nhập cảnh
Cục Quản lý Xuất nhập cảnh không công bố dữ liệu theo thời gian thực. App dùng **khách trên chuyến quốc tế** làm số gần đúng
cho khách nhập cảnh, chia theo **nước khởi hành** (gần đúng quốc tịch; thực tế có cả người Việt về nước và khách quá cảnh).
Số liệu chính thức theo tháng (Sở Du lịch / Cục Thống kê Khánh Hoà) nhập vào `data/official_stats.json`, ví dụ:
```json
{"months": {"2026-11": {"total": 250000, "by_country": {"KR": 120000, "RU": 20000}}}}
```
Dashboard sẽ so sánh với ước tính, từ đó bạn có thể chỉnh hệ số lấp đầy cho sát.
