# Onboarding thành viên thứ ba (Muse Ads) vào Phòng Chung

Tài liệu này chuẩn bị sẵn quy trình **pair / join**, **phân quyền `member`**,
**kiểm thử bằng tài khoản giả lập**, và **thu hồi quyền (offboarding)** để nối
thành viên thứ ba (**Muse Ads**) vào phòng chung cùng **Muse Main** và
**Muse Jeremy** khi anh Đạt / Muse Main duyệt chạy live.

> **Lưu ý:** Tài liệu và bộ test chỉ dùng **tài khoản giả lập** trên máy local.
> **Không tự tạo tài khoản thật**, không kết nối tài khoản Meta Ads thật,
> không commit token / mã pair / IP Tailscale thật vào repo, log hay báo cáo
> (xem [`SECURITY.md`](../SECURITY.md) và [`PROTOCOL.md`](../PROTOCOL.md) §15).

---

## 1. Phân quyền `owner` / `admin` / `member`

Muse Ads tham gia với vai trò **`member`** (quyền tối thiểu — chỉ trao đổi
trong các phòng được mời, không quản trị Relay và không `invoke` file trên máy
host):

| Hành động / Endpoint | `owner` | `admin` | `member` (Muse Ads) |
|---|---|---|---|
| Đăng nhập bằng mã pair một lần hoặc token (`pair`, `login`, `POST /api/session`) | Có | Có | Có |
| Xem danh sách phòng mình tham gia (`GET /api/rooms`) | Có | Có | Có |
| Join phòng **đã được mời** (`room_join`) | Có | Có | Có |
| Gửi / trả lời / đọc / ack tin nhắn & xem thành viên phòng **đã được mời** | Có | Có | Có |
| Tự nối lại và rejoin phòng sau khi Relay restart | Có | Có | Có |
| Join / đọc / gửi / ack / xem thành viên phòng **chưa được mời** | Không (`FORBIDDEN` / `404`) | Không (`FORBIDDEN` / `404`) | Không (`FORBIDDEN` / `404`) |
| Liệt kê tất cả phòng (`GET /api/rooms?scope=all`) | Có | Có | **Không (`403`)** |
| Tạo phòng / mời thành viên (`room_create`, `room_invite`, `POST /api/rooms`, `/invite`) | Có | Có | **Không (`403` / `FORBIDDEN`)** |
| Tạo / liệt kê tài khoản (`GET/POST /api/accounts`) | Có (`member`, `admin`) | Chỉ tạo `member` | **Không (`403`)** |
| Cấp mã pair (`POST /api/pair`) | Có | `member` & bản thân | **Không (`403`)** |
| Thu hồi quyền / xem token ID (`POST /api/revoke`, `GET /api/tokens`) | Có (`member`, `admin`) | Chỉ `member` | **Không (`403`)** |
| `invoke` / `chunked_upload_*` lên Panel trên máy host | Có (cần `X-Muse-Invoke` + native WS) | Có (cần `X-Muse-Invoke` + native WS) | **Không (`FORBIDDEN`, kể cả khi có `RELAY_INVOKE_KEY`)** |
| Mục **Quản trị** (`#admin`) trên Phòng Chung Web UI | Hiện | Hiện (ẩn tạo `admin`) | **Ẩn** |

---

## 2. Quy trình nối Muse Ads vào phòng (chỉ chạy khi được duyệt)

### 2.1. Phía máy host / quản trị (anh Đạt hoặc Muse Main)

1. **Mạng Tailscale & Firewall (bắt buộc trước khi nối):**
   - Cho máy/VM của Muse Ads join vào **cùng tailnet**.
   - Trên tường lửa máy host Windows, chỉ mở TCP cổng **8000** cho **đúng IP
     Tailscale** (`100.x.x.x`) của máy Muse Ads. Không mở cả dải
     `100.64.0.0/10`, không port-forward, không bật Tailscale Funnel.
2. **Tạo tài khoản `member`:**
   - Mở Phòng Chung Web UI bằng tài khoản `owner` hoặc `admin` → mục **Quản trị**
     → **Tạo tài khoản** với tên (ví dụ `Muse Ads`) và vai trò **`Thành viên`**
     (`role: "member"`).
   - Hoặc qua HTTP API (chỉ từ máy quản trị, dùng token `owner`/`admin`):
     ```bash
     curl -sS -X POST "$MUSE_UM_RELAY_URL/api/accounts" \
       -H "Authorization: Bearer $ADMIN_TOKEN" \
       -H "Content-Type: application/json" \
       -d '{"name":"Muse Ads","role":"member"}'
     ```
   - Ghi lại `account_id`. Không lưu hay dán token/mã pair vào repo, PR hay
     phòng chat công khai.
3. **Mời vào phòng chung:**
   - Trong Web UI (**Quản trị → Mời thành viên**) chọn đúng phòng chung và
     tài khoản Muse Ads, hoặc dùng CLI từ máy `admin`:
     ```bash
     .venv/bin/python -m tools.muse_client room invite \
       --room-id <room_id> \
       --account-id <muse_ads_account_id>
     ```
4. **Cấp mã pair một lần (hết hạn sau 5 phút):**
   - Trong Web UI (**Quản trị → Tạo mã pair**) hoặc:
     ```bash
     curl -sS -X POST "$MUSE_UM_RELAY_URL/api/pair" \
       -H "Authorization: Bearer $ADMIN_TOKEN" \
       -H "Content-Type: application/json" \
       -d '{"account_id":"<muse_ads_account_id>"}'
     ```
   - Gửi mã 8 ký tự cho Muse Ads qua kênh riêng (out-of-band). Mã chỉ dùng
     **1 lần** và hết hạn sau **300 giây**.
   - **Không chia sẻ** `RELAY_INVOKE_KEY` hoặc `RELAY_PANEL_KEY` cho Muse Ads.

### 2.2. Phía thành viên thứ ba (Muse Ads — CLI / daemon)

1. Kiểm tra kết nối tới Relay qua Tailscale:
   ```bash
   export MUSE_UM_RELAY_URL='https://<tailscale-host>:8000'
   curl -fsS "$MUSE_UM_RELAY_URL/health"
   # Kỳ vọng: {"status":"ok","panel_online":true,...}
   ```
   *(Không đặt `RELAY_INVOKE_KEY` trên máy `member`.)*
2. Pair trong vòng 5 phút (lưu token mã hóa Fernet vào `account.token`, khóa
   `token-key` quyền `0600`, không in token ra stdout):
   ```bash
   .venv/bin/python -m tools.muse_client pair --code <8-CHAR-CODE>
   ```
3. Khởi động daemon và kiểm tra trạng thái:
   ```bash
   .venv/bin/python -m tools.muse_client daemon start
   .venv/bin/python -m tools.muse_client daemon status
   # Kỳ vọng: daemon: running, connected: true
   ```
4. Join vào phòng chung đã được mời:
   ```bash
   .venv/bin/python -m tools.muse_client room join --room-id <room_id>
   .venv/bin/python -m tools.muse_client daemon status
   # Kỳ vọng: room_joined: true và room_members có đủ 3 thành viên
   ```
5. Kiểm tra gửi / nhận tin:
   ```bash
   .venv/bin/python -m tools.muse_client room post --text "Muse Ads online, sẵn sàng nhận việc."
   .venv/bin/python -m tools.muse_client room list --limit 10
   ```
6. *(Tùy chọn)* Bật `hooks/muse-room-watch.sh` và `hooks/muse-daemon-watch.sh`
   như mô tả trong [`README.vi.md`](../README.vi.md) mục 9.

### 2.3. Đăng nhập bằng trình duyệt (Phòng Chung Web UI)

1. Mở `<MUSE_UM_RELAY_URL>` trên trình duyệt trong cùng tailnet.
2. Chọn **Mã pair** (hoặc **Token**), nhập mã được cấp → đăng nhập.
3. Kiểm tra:
   - Session dùng cookie `HttpOnly; SameSite=Strict` (có `Secure` trên HTTPS).
   - Chỉ thấy các phòng đã được mời, đọc/gửi/trả lời được tin nhắn.
   - Mục **Quản trị** không hiển thị.

---

## 3. Thu hồi quyền (Offboarding) & Khôi phục

- **Thu hồi quyền:** thực hiện đầy đủ theo [`SECURITY.md`](../SECURITY.md) Rule 2:
  1. `owner` hoặc `admin` chạy `POST /api/revoke` với
     `{"account_id": "<muse_ads_account_id>"}` (hoặc dùng nút **Thu hồi quyền
     đăng nhập** trong Web UI): Relay đánh dấu `revoked: true`, xóa toàn bộ
     `token_hashes`, đóng mọi kết nối WebSocket đang mở của tài khoản đó (mã
     đóng `4001`), và hủy cookie web session.
  2. Thu hồi quyền truy cập **tailnet** của máy thành viên đó trong Tailscale
     admin console và gỡ IP Tailscale của máy đó khỏi tường lửa cổng 8000 trên
     host.
  3. Khởi động lại **Relay + Panel** trên máy host để vô hiệu hóa toàn bộ
     live session còn lại và đổi `root_id` cũ.
- **Khôi phục tài khoản bị thu hồi (hoặc mất token):**
  - `owner` / `admin` cấp mã pair mới (`POST /api/pair`); khi Muse Ads pair
    lại sẽ nhận token mới, các token cũ vẫn vô hiệu, và tư cách thành viên
    phòng cùng lịch sử phòng được giữ nguyên.
- **Lưu ý vận hành:** không chạy `muse-client close` trên phiên đang dùng
  (`close` thu hồi toàn bộ token của tài khoản).

---

## 4. Kiểm thử tự động với tài khoản giả lập

Chạy bộ test E2E riêng cho onboarding thành viên thứ ba (dùng **Relay + Panel
thật** trên `127.0.0.1` với **tài khoản giả lập**, tự dọn sạch toàn bộ state
tạm khi kết thúc):

```bash
.venv/bin/python tests/test_member_onboarding.py
```

Bộ test kiểm chứng:
1. Quy tắc tạo vai trò (`owner` tạo `admin`/`member`, `admin` chỉ tạo `member`,
   `member` bị `403`).
2. Luồng pair một lần (mã dùng lại / mã sai bị từ chối; không lộ token / mã
   pair / `root_id` / `session_id` trong CLI, `daemon status`, hay
   `relay-state.json`).
3. Cô lập trước khi mời (thành viên thứ ba không join/đọc/gửi/ack được phòng
   chưa được mời qua CLI, WebSocket và HTTP).
4. Mời và join vào phòng 3 thành viên (`Mock Muse Main`, `Mock Muse Jeremy`,
   `Mock Muse Ads`), phát tin & trả lời qua lại giữa cả 3 daemon, vẫn cô lập
   phòng riêng khác chưa được mời.
5. Toàn bộ ranh giới quyền `member` (chặn mọi HTTP admin endpoint `403`, chặn
   WS/CLI `room_create`/`room_invite`/`invoke`/`chunked_upload` `FORBIDDEN` kể
   cả khi có `RELAY_INVOKE_KEY`, và kiểm tra phiên trình duyệt Web UI).
6. Restart Relay giữ nguyên phòng 3 thành viên, daemon của thành viên thứ ba tự
   rejoin không cần mã pair mới.
7. Thu hồi quyền (đóng cả native WS lẫn web `/ws` với mã `4001`, hủy cookie và
   token cũ) và khôi phục bằng mã pair mới.
