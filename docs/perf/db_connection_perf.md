# Kết nối SQL Warehouse — đo trước và sau

Số trong hai bảng dưới là **chưa đo**. Phiên này không mở SQL Warehouse và không chạy Streamlit với dữ liệu thật. Không điền thời gian ước lượng.

File này gộp baseline và lần đo sau (đổi tên từ `db_connection_baseline.md` vì cùng một chỗ ghi cả hai).

## Môi trường

| Mục | Giá trị |
|---|---|
| Ngày ghi chú | 2026-11-30 |
| Nơi chạy app | Máy local (Windows). Không đo trên Streamlit Cloud |
| Warehouse | Chưa đo loại và cỡ (serverless hay classic, kích thước) |
| Connector | `databricks-sql-connector` 4.9.0, `threadsafety = 1` |
| Nhánh | `perf/db-connection-reuse` |

## Cách thu số

1. Trong `.env` hoặc secrets, đặt `DB_TIMING=1`. Tắt thì không ghi log (`0` hoặc bỏ biến).
2. Chạy app từ gốc repo:

```powershell
$env:DB_TIMING = "1"
python -m streamlit run src\frontend\app.py
```

3. Log ra stderr, logger `olist.db`, một dòng mỗi lần gọi:

```text
db timing name=<comment SQL đầu tiên hoặc dòng SQL đầu> cache=hit|miss connect_ms=... execute_ms=... fetch_ms=... rows=...
```

`name` lấy dòng comment `-- ...` đầu tiên trong câu SQL. Hàm `query()` không nhận tên file, nên không có tên file thì dùng dòng SQL đầu (tối đa 120 ký tự). Token nếu lọt vào chuỗi đó được thay bằng `[token]`.

4. Với một lần tải trang, cộng `connect_ms`, `execute_ms`, `fetch_ms` của các dòng `cache=miss` sinh ra trong lần đó. Tổng thời gian là khoảng từ dòng đầu đến dòng cuối của lần đó (đồng hồ tường), không phải tổng ba cột, vì các lần gọi chạy nối tiếp và còn thời gian khác.
5. `cache=hit` có `connect_ms=0`: kết quả lấy từ `st.cache_data`, không mở cursor.

### Ba kịch bản

- **Kho lạnh, mở KPI lần đầu:** tắt SQL Warehouse trên Databricks, mở app, vào trang Tổng quan kinh doanh. Lần này gồm cả thời gian warehouse thức dậy.
- **Kho ấm, mở KPI lần đầu:** warehouse đang chạy. Tắt app rồi mở lại (để session mới). Bấm **Làm mới** không đủ để đo connect lần đầu, vì nút đó chỉ xóa `st.cache_data`, không đóng connection.
- **Đổi một bộ lọc:** trên cùng phiên, đổi bộ lọc và áp dụng. Chỉ cộng các dòng miss của lần áp dụng đó.

Đo **sau** bằng nhánh này. Đo **trước** không làm được trên nhánh này: mỗi câu đọc đã dùng connection chung. Commit `d1554e1` (`main`) vẫn mở connection mới trong từng `query_uncached` / `execute`, và chưa có `DB_TIMING`.

## Trước (chưa đo)

Code lúc đó: `query_uncached` và `execute` gọi `_connect` rồi đóng connection sau mỗi câu.

| Kịch bản | Tổng thời gian | Tổng connect_ms | Tổng execute_ms | Tổng fetch_ms | Số dòng log miss |
|---|---|---|---|---|---|
| KPI, kho lạnh, lần tải đầu | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |
| KPI, kho ấm, lần tải đầu | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |
| KPI, đổi một bộ lọc | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |

## Sau (chưa đo)

Code hiện tại: một connection cho mỗi bộ `(host, http_path, catalog)`, cursor mới mỗi câu, khóa `threading.Lock` quanh lúc dùng connection.

| Kịch bản | Tổng thời gian | Tổng connect_ms | Tổng execute_ms | Tổng fetch_ms | Số dòng log miss |
|---|---|---|---|---|---|
| KPI, kho lạnh, lần tải đầu | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |
| KPI, kho ấm, lần tải đầu | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |
| KPI, đổi một bộ lọc | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |

Kỳ vọng khi đã đo, không phải số liệu: câu đầu còn `connect_ms` của handshake; các câu sau trong cùng phiên có `connect_ms` nhỏ vì chỉ lấy connection đã cache. `execute_ms` không đổi vì SQL không đổi.

## Vì sao không chạy song song các câu trên trang KPI

`databricks.sql` khai báo `threadsafety = 1` (PEP 249: luồng được dùng chung module, không dùng chung connection). App giữ một connection và khóa bằng `threading.Lock`, nên hai cursor không chạy cùng lúc. Gom các `db.query` ở `pages/kpi.py` (khoảng dòng 380–383 và 432–436) vào thread pool sẽ xếp hàng sau cùng một khóa, không bớt thời gian SQL. Không thêm pool, không sửa trang.
