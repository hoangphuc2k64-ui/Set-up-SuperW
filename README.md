# Quick Launcher & Local Server Supervisor (`Super + W` — v2.3)

Công cụ GTK3 nhẹ trên Linux để mở nhanh website/ứng dụng và bật/tắt, giám sát các server dự án nội bộ (`toeic`, `news`, ...) từ một cửa sổ trung gian duy nhất.

## Điểm mới ở bản v2.3
- **Khóa an toàn khi Stop tiến trình**: Kiểm tra UID, tên tiến trình được bảo vệ (`gnome-shell`, `systemd`, `Xorg`, `wayland`...) và chỉ dùng `killpg` khi PID thực sự là trưởng nhóm riêng (`pgid == pid != gui_pgid`), chặn triệt để lỗi làm văng desktop session.
- **Tự nhận diện server chạy tay ở ngoài**: Quét `/proc/<pid>/cwd` và `cmdline` của user hiện tại để nhận diện các server dự án được bật từ terminal ngoài.
- **Dọn PID cũ sau khi Power off / Reboot**: So sánh thời gian tạo file `.pid` với `btime` trong `/proc/stat` để xóa sạch PID mồ côi của phiên trước.
- **Tách riêng thao tác chuột trên tab Server**: Chỉ nút `Start` / `Stop` (có khóa chống spam) mới bật/tắt server; nhấn đúp hoặc `Enter` vào tên dự án sẽ mở ngay URL local trong trình duyệt.

## Cài đặt / Cập nhật
```bash
unzip -o Set-up-SuperW-v2.3.zip
cd Set-up-SuperW
chmod +x setup_launcher_gui.sh
bash setup_launcher_gui.sh
```
