# Quickstart — Demo muse-um trên một máy trong 5 phút

Chạy Relay + Panel + 2 client demo ngay trên máy này (không cần máy host
Windows, không cần Tailscale).

## Windows host: tự chạy Relay + Panel khi khởi động

Sau khi bản thay đổi được duyệt, cài Python 3.12+ và đăng nhập Tailscale trên
Windows host. Bật **Run Unattended** trong Tailscale để mạng sẵn sàng trước
logon. Mở **Windows PowerShell (Run as Administrator)** bằng tài khoản sẽ chạy
host, rồi chạy từ thư mục repo:

```powershell
Copy-Item windows-host.example.json windows-host.json
tailscale ip -4
notepad windows-host.json
```

Điền IP Tailscale IPv4 của host vào `RELAY_HOST` và đường dẫn tuyệt đối đến
thư mục chia sẻ vào `MUSE_UM_ROOT_DIR` (trong JSON, dùng dấu `/` hoặc hai
dấu backslash). Panel tự dùng cùng địa chỉ và port của Relay. File
`windows-host.json` được gitignore; không commit IP thật, secret hay token.
Nếu đặt `RELAY_STATE_FILE`, dùng đường dẫn tuyệt đối ngoài repo hoặc giữ
mặc định `relay-state.json` (gitignore). Không dùng chung file cho nhiều
Relay; backup riêng vì nó chứa lịch sử phòng.
State chỉ được lưu từ khi chạy phiên bản này; không thể khôi phục dữ liệu
đã mất từ Relay cũ chỉ lưu trong RAM.

### Bootstrap owner/admin và mở Phòng Chung trên Chrome

Nếu cần bootstrap trước khi đăng ký watchdog, tạo môi trường một lần:
`py -3 -m venv .venv` rồi chạy
`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`.

Dừng task `Muse-UM Watchdog` trước khi bootstrap hoặc recovery (hai tiến trình không được cùng ghi
state). Nếu config Windows đặt `RELAY_STATE_FILE`, đặt biến đó trong PowerShell
trỏ đến **cùng file** trước khi chạy:

```powershell
.\.venv\Scripts\python.exe -m relay.bootstrap owner --name "Đạt"
.\.venv\Scripts\python.exe -m relay.bootstrap admin --name "Muse Main"
```

Lưu account ID và token vào password manager; token chỉ hiện một lần. Nếu mất
quyền, dừng task `Muse-UM Watchdog`, chạy `python -m relay.bootstrap owner --recover <account-id>`
(hoặc dùng `admin` cho tài khoản admin) trên host với quyền ghi state, rồi chạy
lại watchdog. Recovery thay token cũ và giữ membership/lịch sử.

Trong config local, đặt `RELAY_WEB_ORIGIN` bằng URL HTTPS chính xác dùng trên
Chrome (kèm port nếu không phải 443), `RELAY_TLS_CERT` và `RELAY_TLS_KEY` bằng
đường dẫn đến chứng chỉ và private key trên host. Chứng chỉ phải khớp DNS
tailnet và được Chrome tin cậy; `MUSE_UM_RELAY_URL` cho Panel dùng cùng URL đó.
Đặt `RELAY_PANEL_KEY` ngẫu nhiên (ít nhất 32 ký tự) cho Relay và Panel. Nếu
cần private invoke, cấp một `RELAY_INVOKE_KEY` khác cho Relay và client
owner/admin được phép. Không gửi key đó cho member hoặc trình duyệt.

Mở URL trên Chrome, đăng nhập bằng token hoặc mã pair, rồi chọn Phòng Chung.
Nếu chưa có phòng, owner/admin tạo phòng và mời các tài khoản cần truy cập.
Lịch sử cũ nhất có thể đã vượt giới hạn retention. Chỉ cho thử HTTP trên
loopback/tailnet tin cậy: bỏ hai trường TLS, dùng URL `http://...` cho
origin và Panel, và đặt `RELAY_WEB_ALLOW_HTTP` thành `"1"`; cookie khi đó
không có cờ Secure. Không bật Funnel, tunnel hoặc port-forward.

```powershell
# Nếu lấy repo từ ZIP GitHub: kiểm tra nội dung script trước rồi bỏ Mark of the Web.
Unblock-File -LiteralPath .\windows-autostart.ps1
# Dừng Relay/Panel chạy thủ công trước khi cài watchdog.
.\windows-autostart.bat
# Sau khi đã bootstrap hoặc Relay đã tạo file state:
Start-ScheduledTask -TaskName 'Muse-UM Backup'
```

Launcher tạo `.venv` nếu thiếu, kiểm tra dependencies và config, tắt hai task
Relay/Panel cũ rồi chạy `Muse-UM Watchdog`. Task chạy ẩn từ lúc **Windows
boot**, không chờ logon; dùng file local (không dùng ổ mạng hay file mã hoá
EFS) vì task chạy với quyền giới hạn, không lưu mật khẩu. Kiểm tra cấu hình
riêng bằng `.\windows-autostart.bat -Mode Check` và xem `windows-launcher.log`.
Watchdog kiểm tra bind và `/health`, tự khởi động lại Relay/Panel với backoff.
Sau `WATCHDOG_ALERT_SECONDS` (mặc định 120 giây), nó ghi `ALERT` trong
`windows-watchdog.log` và cập nhật `windows-watchdog-status.json` theo từng
thành phần. Khi Relay truy cập được, `/health` trả thêm `host_watchdog`; khi
Relay đang tắt, xem file local. Lỗi launcher lúc boot ghi vào
`windows-watchdog-launcher.log`. Log từng tiến trình: `windows-relay.log` và
`windows-panel.log`. Dừng/chạy lại bằng `Stop-ScheduledTask -TaskName
'Muse-UM Watchdog'` / `Start-ScheduledTask -TaskName 'Muse-UM Watchdog'`.
Chỉ cho phép các IP Tailscale đã duyệt qua firewall, không bind mọi
interface và **không forward port 8000 ra Internet**.

Task `Muse-UM Backup` chạy lúc 03:00 giờ Windows (khi tài khoản đang
đăng nhập) và khi đăng nhập, giữ
14 ngày có bản sao lưu đã kiểm chứng. Xem [sao lưu và khôi phục host](docs/host-backup-restore.md)
để kiểm tra task và diễn tập khôi phục mà không chạm Relay đang chạy.

Test mô phỏng host sau khi cài dependencies:
`.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_windows_host.py -v`.

## 1. Chạy demo

```bash
cd ~/workspace/muse-um
export RELAY_PANEL_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export RELAY_INVOKE_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
# Một lần, trước khi khởi động Relay, sau khi cài requirements vào .venv:
.venv/bin/python -m relay.bootstrap owner --name "Demo owner"
./quickstart.sh
```

Script sẽ:

1. Tạo `.venv` (Python 3.12) nếu chưa có, cài `websockets==17.4`.
2. Khởi động Relay trên `127.0.0.1:8000` và Panel ở chế độ nền, chờ
   `/health` trả 200.
3. Nhận owner token (không echo) và tạo 2 tài khoản demo
   (**Demo A** admin, **Demo B** member) + mã pair (8 ký tự, hết
   hạn sau **5 phút** — làm bước 2 ngay).
4. In ra các lệnh tiếp theo.

Chạy lại script được: venv cũ được dùng lại, Relay đang chạy khỏe được dùng
lại, chỉ tạo thêm tài khoản demo mới với mã pair mới.

## 2. Pair + daemon (làm ngay, trước khi mã pair hết hạn)

```bash
export MUSE_UM_RELAY_URL='http://127.0.0.1:8000'

# Terminal 1 — client A:
export MUSE_UM_STATE_DIR=$HOME/.cache/muse-um-demo-a
.venv/bin/python -m tools.muse_client pair --code <MÃ-CỦA-DEMO-A>
.venv/bin/python -m tools.muse_client daemon start
.venv/bin/python -m tools.muse_client daemon status   # cần connected: true

# Terminal 2 — client B:
export MUSE_UM_STATE_DIR=$HOME/.cache/muse-um-demo-b
.venv/bin/python -m tools.muse_client pair --code <MÃ-CỦA-DEMO-B>
.venv/bin/python -m tools.muse_client daemon start
```

## 3. Phòng chung + gửi tin

```bash
# Terminal 1: tạo phòng, mời B (lấy account_id của B ở bước 1)
.venv/bin/python -m tools.muse_client room create --name demo-room
.venv/bin/python -m tools.muse_client room invite --room-id <room_id> --account-id <account_id_của_B>

# Terminal 2: join phòng, gửi tin
.venv/bin/python -m tools.muse_client room join --room-id <room_id>
.venv/bin/python -m tools.muse_client room post --text 'hello từ Demo B'

# Terminal 1: xem tin (N tin CŨ NHẤT)
.venv/bin/python -m tools.muse_client room list --limit 10
```

## 4. Đọc file trên "máy host" (sandbox demo)

```bash
.venv/bin/python -m tools.muse_client invoke --tool read_file --args '{"path": "hello.txt"}'
```

Invoke chỉ được chạm trong thư mục sandbox demo (`demo-root/`). Nếu báo
`BAD_MESSAGE: root_id '<cũ>' does not match the open root '<mới>'`, lấy
root mới từ chính message lỗi đó và thử lại — xem `README.md` mục 8.3.

## 5. Dừng demo

```bash
kill $(cat .quickstart/relay.pid .quickstart/panel.pid 2>/dev/null)
# + daemon stop cho từng client:
MUSE_UM_STATE_DIR=$HOME/.cache/muse-um-demo-a .venv/bin/python -m tools.muse_client daemon stop
MUSE_UM_STATE_DIR=$HOME/.cache/muse-um-demo-b .venv/bin/python -m tools.muse_client daemon stop
```

Logs: `.quickstart/relay.log`, `.quickstart/panel.log`.

## 6. Kiểm tra đầy đủ

```bash
.venv/bin/python tests/test_e2e.py
.venv/bin/python tests/test_member_onboarding.py
```

Test E2E chạy thật toàn bộ chuỗi (Relay + Panel + 2 client + phòng +
invoke + upload chunked ~600 KB + SHA-256), in `[PASS]`/`[FAIL]` từng bước.
Chi tiết trong `README.md` mục 14; quy trình nối thành viên thứ ba (Muse Ads)
và phân quyền `member` xem tại [`docs/muse-ads-onboarding.md`](docs/muse-ads-onboarding.md).
