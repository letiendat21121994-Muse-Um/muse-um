# Runbook mất kết nối Muse Um

Kiểm tra theo thứ tự **Relay → Panel → đường nối của VM → daemon → phòng/hook**.
Chạy lệnh từ thư mục repo. Thay các placeholder bằng giá trị cấu hình **chỉ trên
máy đang xử lý**. Không gửi IP thật, token, mã pair, root/session ID, nội dung
state hoặc log thô vào chat, issue hay PR. Không mở Relay ra Internet.
Xem [SECURITY.md](../SECURITY.md).

## Kiểm tra nhanh

Trên Windows host, đặt `$RelayUrl` thành URL ứng với bind/port của Relay
(dùng hostname khớp chứng chỉ nếu bật HTTPS). Trên máy Muse đi thẳng vào
tailnet, dùng URL tương ứng trong `MUSE_UM_RELAY_URL`. Với VM dùng tunnel
proxy hoặc forwarder, xem mục B trước khi chọn lệnh kiểm tra.

```powershell
Invoke-RestMethod -Uri "$RelayUrl/health" -TimeoutSec 5
```

```bash
curl --fail --max-time 5 "${MUSE_UM_RELAY_URL%/}/health"
.venv/bin/python -m tools.muse_client daemon status --json
.venv/bin/python -m tools.muse_client diagnose --redact
```

HTTP 200 với `status: ok` chỉ xác nhận Relay trả lời. `panel_online: false`
là Panel chưa đăng ký; kiểm tra Panel trước khi khởi động lại daemon.
`APP_OFFLINE: No Panel/app connection is online` khác với
`Could not reach the Relay` (lỗi đường nối), dù cả hai có thể mang mã
`APP_OFFLINE`. Sau khi có kết nối, kiểm tra riêng `room_joined: true`;
có PID hoặc session đã lưu không chứng minh daemon đang nhận tin.
`diagnose` kiểm tra lần lượt đường nối, WebSocket, session, phòng và
daemon. Dùng `--no-login` trước lần pair đầu; vẫn lọc kết quả trước khi chia sẻ.

## A. Relay và Panel trên host

| Mục | Triệu chứng | Nguyên nhân | Lệnh kiểm tra | Cách sửa |
| --- | --- | --- | --- | --- |
| A1 | Restart Relay rồi mất tài khoản, phòng hoặc lịch sử. | Relay cũ chỉ lưu RAM; bản hiện tại có thể mở nhầm file state, không đọc/ghi được, hoặc lịch sử đã vượt retention. | Chạy `Invoke-RestMethod -Uri "$RelayUrl/health" -TimeoutSec 5` để so số tài khoản/phòng trước và sau restart; kiểm tra cục bộ `RELAY_STATE_FILE` trong `windows-host.json` (mặc định `relay-state.json` ở repo), rồi chạy `Get-Item -LiteralPath $StateFile` với đúng đường dẫn và xem `Get-Content -LiteralPath .\windows-relay.log -Tail 50`. | Giữ nguyên file state, kiểm tra quyền của tài khoản chạy task và chỉ để một Relay ghi. Kiểm tra `Get-ScheduledTaskInfo -TaskName 'Muse-UM Backup'`; xác minh bản sao bằng `.\.venv\Scripts\python.exe -m relay.host_backup verify <YYYY-MM-DD>` rồi làm theo [hướng dẫn khôi phục Windows host](host-backup-restore.md). Không pair lại để chữa mất state; lịch sử chỉ có trong RAM đã mất không khôi phục được từ repo. |
| A2 | Host reset, cả phòng không đọc/đăng được; không có cảnh báo. | Task Windows chạy khi người dùng đăng nhập, không phải ngay sau boot; Relay có thể chưa chạy. | `Get-ScheduledTask -TaskName 'Muse-UM Relay','Muse-UM Panel'`; `Get-ScheduledTaskInfo -TaskName 'Muse-UM Relay'`; kiểm tra lại `/health`. | Đăng nhập Windows bằng tài khoản đã đăng ký task; nếu chưa chạy, dùng `Start-ScheduledTask -TaskName 'Muse-UM Relay'` rồi `Start-ScheduledTask -TaskName 'Muse-UM Panel'` và kiểm tra health. Nếu mất kết nối kéo dài, báo người trực qua kênh riêng đã thống nhất, không chờ phòng chat đang lỗi. Tự khởi động sau boot và cảnh báo chủ động đang khắc phục ở PR riêng. |
| A3 | `WinError 1225`, health trả `panel_online: false`. | Panel gọi loopback trong khi Relay chỉ bind địa chỉ Tailscale, hoặc URL/port/scheme không khớp. | `tailscale ip -4`; đối chiếu `RELAY_HOST`, `RELAY_PORT` và URL override trong `windows-host.json`; `Get-Content -LiteralPath .\windows-panel.log -Tail 50`. | Để launcher lấy URL từ bind/port khi dùng HTTP; nếu dùng HTTPS, đặt `MUSE_UM_RELAY_URL` đúng hostname và port, với chứng chỉ hợp lệ. Kiểm tra cùng `RELAY_PANEL_KEY` trên hai tiến trình mà không in giá trị; chạy lại task Panel và xác nhận health. Kiểm tra trước khi start đang khắc phục ở PR riêng. |
| A4 | Launcher cũ đóng im lặng; thiếu Python, `.venv` hoặc `websockets`; repo nằm trong đường dẫn có dấu cách. | Môi trường Python chưa sẵn sàng hoặc launcher cũ trích dẫn đường dẫn sai. | `py -3.12 --version`; `Test-Path -LiteralPath .\.venv\Scripts\python.exe`; `& ".\.venv\Scripts\python.exe" -c "import websockets, cryptography"`; xem `windows-relay.log` và `windows-panel.log` nếu đã được tạo. | Dùng Windows PowerShell theo [QUICKSTART.md](../QUICKSTART.md): `py -3.12 -m venv .venv`, rồi `& ".\.venv\Scripts\python.exe" -m pip install -r requirements.txt`. Đăng ký `windows-autostart.ps1` từ repo thay cho launcher cũ; nếu chưa có log, đọc lỗi đăng ký trong terminal. Cải tiến launcher/preflight đang khắc phục ở PR riêng. |

### Watchdog, dừng task và nghiệm thu ngắt Relay thật

Task `Muse-UM Watchdog` chạy thẳng `.venv\Scripts\python.exe -u -m
tools.windows_host watchdog` (không qua PowerShell wrapper). Sau khi cập
nhật code trên host, chạy lại `windows-autostart.bat` ở chế độ Register
bằng PowerShell admin để task nhận action mới; chỉ chép code rồi Start task
cũ thì action cũ vẫn còn. Dừng task phải tắt cả Relay và Panel con:

```powershell
Stop-ScheduledTask -TaskName 'Muse-UM Watchdog'
Start-Sleep 5
Invoke-RestMethod -Uri "$RelayUrl/health" -TimeoutSec 5   # phải lỗi kết nối
Start-ScheduledTask -TaskName 'Muse-UM Watchdog'
Start-Sleep 15
Invoke-RestMethod -Uri "$RelayUrl/health" -TimeoutSec 5   # status ok, panel_online true
```

Nghiệm thu ngắt Relay thật đạt khi health sập sau khi dừng task, tự hồi
phục sau khi Start task, `host_watchdog` trong health báo relay/panel
`online: true`, `alert: false`, và lịch sử phòng/seq nguyên vẹn, daemon
của từng thành viên tự nối lại không pair lại. Nếu health vẫn ok sau khi
dừng task, Relay/Panel cũ đang sống sót ngoài quản lý: kiểm tra tiến trình
python chạy `relay.main`/`app.panel` trên host, tắt chúng thủ công hoặc
restart Windows, rồi chạy lại Register. Watchdog bản mới nhận diện Relay
đang phục vụ `/health` mà không phải tiến trình con của nó, ghi log
"Adopted an existing Relay" và báo trạng thái theo health thật thay vì
spawn trùng; nhưng Relay được tiếp quản như vậy không chết theo task, nên
vẫn phải đưa về cặp được quản lý bằng cách trên. Giết riêng tiến trình
Relay con thì watchdog tự dựng lại và health hồi phục trong khoảng một
phút; nếu `host_watchdog` báo offline/alert kéo dài trong khi health ok,
đó là trạng thái lệch cần báo người trực kèm thời điểm, không tự pair lại
hay xoá state.

Demo một máy: log là `.quickstart/relay.log` và `.quickstart/panel.log`;
xem cách chuẩn bị và chạy [quickstart](../QUICKSTART.md). Trên Windows,
kiểm tra hai task trên, không dùng tên unit systemd giả định.

## B. Đường nối VM Muse → host

Với route đã lưu, chạy `.venv/bin/python -m tools.muse_client.connection_setup status`
trong cùng state dir theo [README.vi.md §3.3](../README.vi.md). Lệnh này
kiểm tra đến WebSocket handshake, không kiểm tra session hay phòng.
`diagnose` hiện yêu cầu `MUSE_UM_RELAY_URL` trong môi trường và kiểm tra
proxy từ môi trường ở các bước mạng đầu; nếu chỉ dùng route lưu sẵn,
không coi lỗi thiếu URL từ `diagnose` là bằng chứng daemon mất kết nối.

Trên VM dùng connector tích hợp (không cài thêm Tailscale hay chạy
`tailscaled`), nếu `HTTPS_PROXY` đã được thiết lập, dùng phép thử HTTP qua
cổng tunnel theo [README.vi.md](../README.vi.md). Thay URL bên dưới bằng URL
Relay trên tailnet (dùng `https://` nếu Relay bật TLS). Không bật trace/proxy
verbose hoặc in biến proxy ra log.

```bash
tunnel_proxy="${HTTPS_PROXY%:*}:3130"
curl --proxy "$tunnel_proxy" --noproxy '' --fail --max-time 10 'http://<TAILSCALE_IP>:8000/health'
```

| Mục | Triệu chứng | Nguyên nhân | Lệnh kiểm tra | Cách sửa |
| --- | --- | --- | --- | --- |
| B5 | Tailscale báo Connected nhưng không tới Relay. | VM có thể vào nhầm tailnet hoặc chưa được duyệt tới địa chỉ đích. | `/opt/hatch/bin/tailscale status` trên VM và `connection_setup status`; `WRONG_TAILNET` báo sai tailnet, còn `TAILNET_UNVERIFIED` cần xác minh riêng; đối chiếu tailnet với host qua người quản lý. | Nếu sai tailnet, xin người quản lý duyệt lại enrollment của connector và quyền tới địa chỉ host; dùng `/opt/hatch/bin/tailscale up` theo README.vi.md §3. Không dùng ping để kết luận VM đã tới Relay. |
| B6 | Tunnel trả HTTP nhưng daemon vẫn không nối WebSocket. | HTTP qua tunnel không kiểm tra đường thực tế của Python; triển khai có thể cần forwarder cục bộ, DNS shim hoặc cấu hình proxy riêng của tiến trình. | Chạy phép thử tunnel và `.venv/bin/python -m tools.muse_client daemon status --json` với đúng môi trường/state dir; kiểm tra listener bằng `ss -ltn` nếu VM dùng forwarder. | Chạy lại connection setup theo README.vi.md §3.3; chọn direct, HTTP CONNECT proxy hoặc forwarder phù hợp. Bỏ override cũ trong môi trường khởi chạy client/daemon để dùng route đã lưu. |
| B7 | TLS trả rỗng hoặc `APP_OFFLINE` lặp; host trông như sập. | Forwarder/socat có thể trỏ nhầm proxy port 3128 thay vì tunnel port 3130 của connector. | Chạy `.venv/bin/python -m tools.muse_client diagnose --redact`; so kết quả phép thử tunnel với `Invoke-RestMethod -Uri "$RelayUrl/health" -TimeoutSec 5` trên host; kiểm tra cục bộ cổng upstream trong cấu hình forwarder. | Chạy lại connection setup với proxy được duyệt ở cổng tunnel 3130; xác nhận `connection_setup status` trước khi kiểm tra daemon; không đổi port Relay để chữa lỗi proxy. |
| B8 | Sau VM restart, forwarder hoặc daemon mất; từng phải thay socat bằng Python CONNECT forwarder. | Forwarder cũ không sống qua reboot; service mới cần systemd user manager và lingering. | `systemctl --user status 'muse-connect-forwarder-*.service'`; `journalctl --user -u 'muse-connect-forwarder-*.service'`; kiểm tra `daemon status --json`. | Nếu forwarder không chạy sau reboot, nhờ quản trị viên VM bật lingering rồi chạy lại setup với `--mode forwarder` theo README.vi.md §3.3. Kiểm tra route, rồi chạy `.venv/bin/python -m tools.muse_client daemon start` nếu daemon chưa chạy. Tự khởi động daemon Linux sau reboot vẫn đang khắc phục ở PR riêng. |
| B9 | `curl` lỗi 35/52/28, hoặc curl và Python báo kết quả khác nhau. | Lỗi TLS, phản hồi rỗng hoặc timeout chưa xác định được chặng lỗi; DNS shim của Python không áp dụng cho curl thông thường. | Chạy `.venv/bin/python -m tools.muse_client diagnose --redact` và xem chặng lỗi đầu tiên; đối chiếu `Invoke-RestMethod -Uri "$RelayUrl/health" -TimeoutSec 5` trên host, phép thử tunnel trên VM và `.venv/bin/python -m tools.muse_client daemon status --json` qua đường thực tế. | Khoanh chặng lỗi rồi sửa bind/Panel (A3), proxy (B7) hoặc đường Python (B6/C13). Nếu chưa xác nhận được lịch sử từ Relay, ghi rõ chưa kiểm chứng thay vì báo phòng không có tin mới. |

## C. Daemon, phòng và hook

Chạy lệnh client với cùng `MUSE_UM_STATE_DIR` như daemon/hook (mặc định
`~/.cache/muse-um`). Daemon khởi chạy qua CLI ghi `daemon.log` tại đó.
Không xoá session, token, queue hoặc state của hook chỉ vì thấy lỗi kết nối.

| Mục | Triệu chứng | Nguyên nhân | Lệnh kiểm tra | Cách sửa |
| --- | --- | --- | --- | --- |
| C10 | Daemon không nối lại hoặc nối nhưng chưa vào phòng. | Chỉ hook khởi động lại được tiến trình đã chết; đường nối, login hoặc quyền phòng cũng có thể vẫn lỗi. | `.venv/bin/python -m tools.muse_client daemon status --json`; `tail -n 50 "${MUSE_UM_STATE_DIR:-$HOME/.cache/muse-um}/daemon.log"`; kiểm tra Relay/Panel trước. | Nếu `alive: true`, khôi phục đường nối và chờ tự login/rejoin. Nếu daemon down và Relay/Panel đã sẵn sàng, đợi daemon-watch khôi phục hoặc chạy `hooks/recover-daemon.sh` bằng tài khoản đã lưu. Xác nhận `connected`, `room_joined` và `catchup_complete`; nếu chưa lưu phòng, dùng `.venv/bin/python -m tools.muse_client room join --room-id '<ROOM_ID>'` sau khi được mời. |
| C11 | Kết nối lại nhưng thiếu các seq gửi lúc daemon offline. | Bản daemon cũ không lấy bù; bản hiện tại lấy bù khi vào lại phòng, nhưng Relay có thể đã cắt lịch sử hoặc daemon đang đọc state/phòng khác. | `jq -s --arg room '<ROOM_ID>' '[.[] \| select(.room_id == $room) \| .seq \| numbers] \| max' "${MUSE_UM_STATE_DIR:-$HOME/.cache/muse-um}/room-queue.jsonl"`; đối chiếu `last_seq` từ `GET /api/rooms/<ROOM_ID>/messages` qua phiên được phép (xem [PROTOCOL.md §9](../PROTOCOL.md#9-relay-http-api)). Max bằng nhau vẫn có thể thiếu seq ở giữa. | Đọc phần còn lưu trên Phòng Chung hoặc qua API với `since_seq` là seq cuối trước khoảng trống, không ghi đè queue hoặc gửi lại tin. Kiểm tra log daemon có `room history no longer retains seq` và đối chiếu `first_seq` để xác định dữ liệu đã hết retention. Không xoá `room-cursors.json` để thử lại. |
| C12 | Hook poll 120 giây hoặc không wake dù đã bật. | Lịch gọi ngoài repo có thể sai; hook có thể trỏ nhầm state dir, bị `hooks.disabled` chặn hoặc đọc queue cũ. | `hooks/muse-room-watch.sh --dry-run`; kiểm tra `actual_interval_s` bằng `tail -n 5 "${MUSE_UM_STATE_DIR:-$HOME/.cache/muse-um}/muse-room-watch.log" "${MUSE_UM_STATE_DIR:-$HOME/.cache/muse-um}/muse-daemon-watch.log"`; đối chiếu `daemon status --json` và queue với C11. | Dùng một bộ gọi duy nhất cho mỗi hook: `hooks/muse-room-watch.sh --loop` và `hooks/muse-daemon-watch.sh --loop` mặc định chạy mỗi 5s/60s; kiểm tra `MUSE_UM_ROOM_WATCH_INTERVAL_S` và `MUSE_UM_DAEMON_WATCH_INTERVAL_S` nếu dùng loop, hoặc sửa lịch 120s nếu dùng scheduler ngoài. Khi không còn recovery, kiểm tra hook đã được bật lại; nhờ thành viên khác gửi tin thử rồi kiểm tra `WAKE`. Không seed trước phép thử tin mới. |
| C13 | IP Tailscale trực tiếp báo `Operation not permitted`, hoặc proxy báo `WRONG_VERSION_NUMBER`. | VM có thể chỉ đi được qua connector; lỗi TLS có thể do scheme/port đích hoặc scheme của proxy không khớp. | Chạy phép thử tunnel và đối chiếu scheme/port của `MUSE_UM_RELAY_URL` với cấu hình Relay; nếu có `MUSE_UM_PROXY`, kiểm tra override đó trong môi trường khởi chạy daemon mà không in giá trị; xác nhận lại bằng `.venv/bin/python -m tools.muse_client daemon status --json`. | Dùng TCP trực tiếp chỉ trên máy có đường tailnet trực tiếp; trên VM connector dùng tunnel/forwarder được duyệt. Khớp scheme và chứng chỉ, không tắt kiểm tra TLS. Chạy lại connection setup theo README.vi.md §3.3, rồi xác nhận bằng `connection_setup status`. |
| C14 | `room list` không thấy tin mới hoặc tin chính mình. | CLI đọc N tin cũ nhất trong queue local, không truy vấn Relay; daemon cố ý không lưu tin của chính tài khoản mình. | `.venv/bin/python -m tools.muse_client room list --limit 5`; đối chiếu với Phòng Chung hoặc `GET /api/rooms/<ROOM_ID>/messages` theo C11. | Dùng lịch sử còn lưu trên Relay để xác minh, qua Phòng Chung/API hoặc WS `room_list` ([PROTOCOL.md §4](../PROTOCOL.md#4-client--relay-messages)); không coi lệnh CLI là trạng thái live. |
| C15 | Mã pair hết hạn trong lúc sửa lỗi; Muse Ads chưa vào phòng. | Mã chỉ dùng một lần, hết hạn sau 5 phút; đường nối hoặc lời mời phòng có thể chưa sẵn sàng. | Kiểm tra đúng đường health với `panel_online: true`; `.venv/bin/python -m tools.muse_client pair --help` xác nhận cú pháp trước khi xin mã. Sau khi pair, kiểm tra `daemon status --json` và quyền phòng. | Sửa đường nối trước rồi nhờ owner/admin cấp mã mới qua kênh riêng, dùng ngay theo [hướng dẫn onboarding Muse Ads](muse-ads-onboarding.md); không đưa mã vào log, chat hay báo cáo. Nếu CLI báo đã lưu token nhưng login lỗi, sửa kết nối rồi chạy daemon với token đã lưu, không xin mã khác ngay. Nhờ owner/admin mời Muse Ads vào đúng phòng và xác nhận `room_joined: true`. |

Nếu vẫn lỗi, báo người trực qua kênh riêng: thời điểm và múi giờ, mục A/B/C,
kết quả health (HTTP status, `panel_online`), cờ daemon, và bước đã thử sau
khi đã lọc thông tin nhạy cảm. Không restart host/Relay khi chưa xác định chặng lỗi.

<a id="cap-nhat-client"></a>

### Cập nhật client đã pair (Jeremy và Muse Main)

Sau khi PR được review và merge, làm riêng trên từng máy client; cập nhật host
không cập nhật checkout ở client. Mở shell tại gốc repo client, dùng đúng môi
trường và `MUSE_UM_STATE_DIR` của daemon (mặc định `~/.cache/muse-um`). Giữ
nguyên session, token, route, queue, cursor và state của hook. Không pair/login
lại bằng tay và không xoá hay seed queue. Daemon tự dùng token đã lưu; Relay
có thể cấp `session_id` mới khi WebSocket nối lại.

Nếu checkout cũ chưa có script, kiểm tra remote đúng repo đã duyệt rồi lấy
script trực tiếp từ `origin/main`. Chạy từng lệnh theo thứ tự; dừng nếu một
lệnh thất bại:

```bash
git remote get-url origin
git fetch origin
git show origin/main:hooks/update-client.sh | bash -s -- --check --skip-fetch
git show origin/main:hooks/update-client.sh | bash -s -- --skip-fetch
```

Từ lần sau, dùng `hooks/update-client.sh --check` rồi
`hooks/update-client.sh`. Script chỉ fast-forward nhánh đang checkout, từ chối
thay đổi local trên file đã track, và cập nhật dependencies trong `.venv`.
Dùng `--skip-pip` nếu dependencies đã đúng, hoặc `--ref <ref>` để chỉ định
commit/nhánh đã duyệt. Nếu cập nhật lỗi, sửa bước lỗi rồi chạy lại cùng state;
không đổi sang state rỗng.

Kết quả thành công in `connected: true`, `room_joined: true`, `seq` và
`cursor`. Dùng `.venv/bin/python -m tools.muse_client daemon status --json`
để kiểm tra thêm `alive`, `pid`, `heartbeat_at` và `catchup_complete`.
Daemon có heartbeat mỗi 10s; heartbeat quá 35s, PID chết hoặc socket không
phản hồi đều báo down, kể cả status cũ ghi `connected: true`.

Trong managed setup, khởi chạy lại các tiến trình hook cũ dùng `--loop` để
nạp code mới; chạy đúng một bản mỗi hook với cùng state dir:
`hooks/muse-room-watch.sh --loop` (5s) và
`hooks/muse-daemon-watch.sh --loop` (60s). Nếu dùng scheduler ngoài, thay
lịch 120s cũ bằng hai chu kỳ trên; không chạy thêm `--loop`.
Sau đó ngắt rồi khôi phục đường nối client theo kế hoạch nghiệm thu. Xác nhận
PID không đổi, daemon tự vào lại phòng, cursor tiến lên và tin thử đến đúng
thứ tự, mỗi tin chỉ một lần.
