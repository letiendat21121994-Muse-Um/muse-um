# Sao lưu và khôi phục Windows host

## Bật sao lưu tự động

Đăng nhập bằng tài khoản Windows chạy Relay. Hoàn thành
[Windows Quickstart](../QUICKSTART.md#windows-host-tự-chạy-relay--panel-khi-khởi-động),
bao gồm bootstrap để tạo state và đăng ký các task bằng `windows-autostart.bat`.
Task `Muse-UM Backup` chạy lúc
**03:00 giờ địa phương** và lúc tài khoản này đăng nhập. Task sử dụng phiên
đăng nhập tương tác, không chạy khi tài khoản đã đăng xuất; khi
đăng nhập lại, task sao lưu cho ngày hiện tại, không tạo bản cho các ngày đã bỏ lỡ.

```powershell
Start-ScheduledTask -TaskName 'Muse-UM Backup'
# Chờ task hoàn thành rồi kiểm tra lần chạy gần nhất (LastTaskResult phải là 0):
Get-ScheduledTaskInfo -TaskName 'Muse-UM Backup'
# Nếu lỗi, chạy trực tiếp từ repo để xem chẩn đoán không chứa dữ liệu sao lưu:
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\windows-autostart.ps1 -Mode Backup
Get-Content -LiteralPath .\windows-backup-launcher.log -Tail 20
```

- Bản sao lưu nằm ngoài repo tại `%LOCALAPPDATA%\Muse-UM-Backups\daily-YYYY-MM-DD`.
  ACL của thư mục gốc chỉ cấp quyền cho tài khoản chạy task, kế thừa xuống các
  bản sao. Không đặt thư mục này trên ổ dùng chung hoặc đồng bộ đám mây.
- Mỗi bản chứa state Relay (đường dẫn `RELAY_STATE_FILE` hoặc mặc định
  `relay-state.json`), `windows-host.json`, và nếu bật TLS, chứng chỉ/khóa
  (`tls-cert.pem`, `tls-key.pem`). Tên trong bản sao cố định dù tệp gốc có tên khác.
  Đường dẫn trong cấu hình được xử lý như khi chạy Relay từ repo; biến môi trường
  được dùng nếu trường cấu hình tương ứng không được đặt. Nếu dùng thiết lập
  chỉ qua biến môi trường, lưu riêng hướng dẫn cấu hình lại chúng trong kho
  bí mật của bạn; task không sao lưu môi trường hoặc trạng thái máy client.
- Script chỉ công bố một bản sau khi sao chép thử sang thư mục tạm riêng,
  kiểm tra SHA-256, nạp state bằng bộ đọc của Relay, đọc JSON cấu hình và nạp
  cặp chứng chỉ/khóa nếu có. Cùng ngày, task giữ bản thành công đầu tiên.
  Sau mỗi lần thành công, task chỉ giữ **14 ngày gần nhất có bản sao**.
  Không cần dừng Relay khi sao lưu vì Relay thay file state nguyên tử.
  Không sửa cấu hình hoặc xoay chứng chỉ/khóa đồng thời với lần sao lưu.
- State có lịch sử phòng và hash token; cấu hình có thể chứa capability
  keys và bản TLS chứa private key. Không commit, chia sẻ, hoặc in nội dung
  các tệp. Đây là bản sao cục bộ, không bảo vệ khỏi mất ổ đĩa hay mất máy.

## Diễn tập (không ghi vào trạng thái đang chạy)

Từ repo, thay ngày ví dụ bằng ngày có bản sao:

```powershell
.\.venv\Scripts\python.exe -m relay.host_backup verify 2026-12-01
```

Kết quả thành công là `Host backup restore verified: YYYY-MM-DD.` (exit
code 0). Lệnh chỉ dùng bản sao đã chọn và xóa thư mục thử sau khi kiểm tra;
không cần file state, cấu hình hoặc khóa đang chạy. Nếu kiểm tra thất bại,
giữ bản lỗi để điều tra và thử ngày trước; không chép bản lỗi vào Relay.

## Khôi phục thật

1. Chọn ngày đã kiểm chứng. Tạm vô hiệu hóa task Backup, dừng task
   `Muse-UM Watchdog` và mọi bản Panel/Relay chạy thủ công. Giữ bản riêng tư của các file hiện tại nếu
   còn đọc được. Không chạy bootstrap song song với Relay.
2. Từ thư mục `daily-YYYY-MM-DD` đã chọn, chép `windows-host.json` về thư mục
   repo, và `relay-state.json` về đường dẫn `RELAY_STATE_FILE` trong cấu hình
   đó (mặc định là thư mục repo). Nếu có TLS, chép `tls-cert.pem` và
   `tls-key.pem` tới các đường dẫn `RELAY_TLS_CERT` và `RELAY_TLS_KEY`.
   Nếu chuyển máy hoặc đổi đường dẫn, cập nhật cấu hình cục bộ và đặt lại
   biến môi trường cần thiết. **Trước khi chép**, bảo đảm thư mục đích và các
   file đích hiện có có ACL riêng tư, không cấp quyền cho tài khoản không
   được phép. Không dùng thư mục chia sẻ hoặc thư mục backup ngày làm đích
   cho file đang chạy.
3. Xác nhận địa chỉ/URL Tailnet hiện tại và chứng chỉ còn hạn, khớp tên DNS.
   Giữ nguyên giới hạn truy cập Tailnet; không bật Funnel hay chuyển tiếp
   cổng. Khởi động task `Muse-UM Watchdog`, kiểm tra `/health` và
   `panel_online: true`, rồi đăng nhập kiểm tra phòng, thành viên và lịch sử.
   Phiên web/mã pair không được lưu; cần đăng nhập lại. Snapshot cũ cũng
   có thể hoàn tác lần thu hồi tài khoản/token sau ngày sao lưu; rà soát và
   áp dụng lại các thu hồi trước khi cho thành viên truy cập.
4. Bật lại task Backup. Các cập nhật sau bản được chọn không có trong bản
   khôi phục. Nếu snapshot hiện tại không còn dùng được, chuyển riêng
   snapshot đó ra ngoài thư mục backup (vẫn giữ ACL riêng tư) trước khi
   chạy lại Backup; task không tự ghi đè bản cùng ngày.

## Test local

```bash
.venv/bin/python -m unittest discover -s tests -p test_host_backup.py -v
```

Test dùng dữ liệu giả và kiểm chứng khôi phục khi file gốc đã bị xóa. Nếu
máy có OpenSSL CLI, test tạo chứng chỉ/khóa tạm thời để thử khôi phục TLS.
