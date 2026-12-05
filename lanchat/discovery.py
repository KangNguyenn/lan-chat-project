"""Presence announcements over UDP broadcast."""
import json
import socket
import threading

# Mọi phiên tìm peer qua cùng cổng UDP đích, độc lập với cổng TCP riêng của từng phiên.
UDP_PORT = 9999


class Discovery:
    def __init__(self, identity, name, port, status, peers, notify, broadcast, stop_event, emit=None):
        self.identity = identity
        self.name = name
        self.port = port
        self.status = status
        self.peers = peers
        self.notify = notify
        self.emit = emit
        self.broadcast = broadcast
        self.stop_event = stop_event
        self.sock = None
        self.threads = []

    def start(self):
        # Socket nhận lắng nghe trên mọi địa chỉ IPv4. Các tùy chọn reuse hỗ trợ dùng chung cổng khi hệ điều hành cho phép.
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        try:
            listener.bind(("", UDP_PORT))
        except OSError:
            listener.close()
            raise
        # Timeout làm vòng nhận quay lại kiểm tra hết hạn ngay cả khi không có gói mới.
        listener.settimeout(1)
        self.sock = listener
        # Tách luồng nhận và phát để hai việc chạy độc lập.
        for fn in (self._listen, self._broadcast):
            thread = threading.Thread(target=fn, daemon=True)
            thread.start()
            self.threads.append(thread)

    def _broadcast(self):
        # Dùng socket gửi riêng và bật quyền gửi UDP broadcast.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            while not self.stop_event.is_set():
                # Quảng bá ID, tên, cổng TCP thực tế và trạng thái để peer có đủ thông tin kết nối.
                payload = {"type": "HELLO", "id": self.identity, "name": self.name,
                           "port": self.port, "status": self.status()}
                try:
                    sock.sendto(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                (self.broadcast, UDP_PORT))
                except OSError as exc:
                    self.notify(f"[!] Không thể gửi gói quảng bá UDP: {exc}")
                    if self.emit is not None:
                        self.emit("discovery_error")
                # Chờ 3 giây sau mỗi lượt gửi. Event có thể đánh thức sớm khi tắt app.
                self.stop_event.wait(3)

    def _listen(self):
        while not self.stop_event.is_set():
            try:
                # Đọc từng datagram. addr chứa IP và cổng nguồn của gói UDP.
                data, addr = self.sock.recvfrom(4096)
                obj = json.loads(data.decode("utf-8"))
                # Chỉ xét gói HELLO của phiên khác. Broadcast có thể quay về chính máy gửi.
                if not isinstance(obj, dict) or obj.get("type") != "HELLO":
                    continue
                if obj.get("id") == self.identity:
                    continue
                # Dùng IP nguồn và cổng TCP từ JSON. PeerStore kiểm tra các trường rồi mới lưu.
                self.peers.observe(obj.get("id"), obj.get("name"), addr[0],
                                   obj.get("port"), obj.get("status"))
            # Timeout và gói lỗi đi qua bước quét hết hạn ở cuối lượt. Hai nhánh continue phía trên bỏ qua lượt quét này.
            except socket.timeout:
                pass
            except (ValueError, UnicodeError, TypeError):
                pass  # Malformed untrusted datagram: discard.
            except OSError:
                if self.stop_event.is_set():
                    break
            self.peers.expire()

    # Đóng socket nhận và chờ hai thread trong thời gian giới hạn.
    def stop(self):
        if self.sock:
            self.sock.close()
        for thread in self.threads:
            thread.join(timeout=1.5)
