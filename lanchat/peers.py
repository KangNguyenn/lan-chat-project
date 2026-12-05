"""Thread-safe peer discovery state and chat/unread history."""
import threading
import time
from dataclasses import dataclass


PRESENCE_LABELS = {"online": "Trực tuyến", "away": "Vắng mặt", "offline": "Ngoại tuyến"}


# Bản ghi một phiên của peer. port là cổng TCP để kết nối tới peer đó.
@dataclass
class Peer:
    peer_id: str
    name: str
    ip: str
    port: int
    status: str = "online"
    last_seen: float = 0.0


# PeerStore giữ thông tin peer còn được xem là hiện diện.
class PeerStore:
    def __init__(self, notify, emit=None):
        self._peers = {}
        self._lock = threading.RLock()
        self._notify = notify
        self._emit = emit

    # Kiểm tra dữ liệu nhận được trước khi cập nhật bảng. bool bị loại dù Python xem nó là kiểu con của int.
    def observe(self, peer_id, name, ip, port, status="online"):
        if not isinstance(peer_id, str) or not 1 <= len(peer_id) <= 80:
            return
        if not isinstance(name, str) or not 1 <= len(name) <= 60:
            return
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            return
        # online và away là trạng thái peer tự quảng bá. offline được suy ra khi bản ghi quá hạn.
        if status not in ("online", "away"):
            return
        # Chỉ báo khi gặp ID mới hoặc trạng thái thay đổi. Mỗi lần gặp lại đều làm mới last_seen.
        change = None
        with self._lock:
            # UUID là khóa bảng. Hai người cùng tên vẫn ở hai mục, và khởi động lại tạo một mục ID mới.
            prev = self._peers.get(peer_id)
            if prev is None:
                change = f"[*] {name} đã vào mạng ({ip}:{port}) · {PRESENCE_LABELS[status]}"
            elif prev.status != status:
                change = f"[*] {name} đã đổi trạng thái sang {PRESENCE_LABELS[status]}."
            # Dùng đồng hồ monotonic để việc đo khoảng thời gian ít bị ảnh hưởng khi đồng hồ hệ thống đổi.
            # time.monotonic() chỉ cần để lấy hiệu hai mốc. Không dùng giá trị đó như giờ trên đồng hồ.
            self._peers[peer_id] = Peer(peer_id, name, ip, port, status, time.monotonic())
        # Gọi hàm thông báo sau khi thả lock để callback không giữ bảng trong lúc chạy.
        if change:
            self._notify(change)
            if self._emit is not None:
                self._emit("peer_status", name=name, status=status)

    # Quét các peer quá hạn rồi xóa khỏi danh sách đang hiện diện.
    def expire(self, timeout=10):
        now = time.monotonic()
        with self._lock:
            # Duyệt để gom trước các mục hết hạn, sau đó mới xóa khỏi dict.
            gone = [p for p in self._peers.values() if now - p.last_seen > timeout]
            for p in gone:
                self._peers.pop(p.peer_id, None)
        # Phát sự kiện offline sau khi đã giải phóng lock.
        for p in gone:
            self._notify(f"[*] {p.name} đã ngoại tuyến (quá thời gian chờ).")
            if self._emit is not None:
                # GUI có cache riêng, nên vẫn có thể vẽ hàng xám cho peer vừa bị xóa ở đây.
                self._emit("peer_status", name=p.name, status="offline")

    # Trả bản sao để bên gọi có thể đọc mà không sửa đối tượng trong bảng dùng chung.
    def get(self, peer_id):
        with self._lock:
            p = self._peers.get(peer_id)
            return Peer(**vars(p)) if p else None

    def list(self):
        with self._lock:
            return [Peer(**vars(p)) for p in self._peers.values()]


# ChatStore giữ dữ liệu chat trong RAM. current là ID cuộc chat đang xem.
class ChatStore:
    def __init__(self):
        self.lock = threading.RLock()
        self.current = None
        # histories và directions dùng cùng chỉ số để biết mỗi tin được gửi hay nhận.
        self.histories = {}
        self.directions = {}
        self.unread = {}

    # Chọn chat và lấy ra danh sách tin chưa đọc trong cùng một lần giữ lock.
    def select(self, peer_id):
        with self.lock:
            self.current = peer_id
            # pop() lấy danh sách chưa đọc và đồng thời xóa nó khỏi bảng.
            unseen = self.unread.pop(peer_id, [])
        return unseen

    # Bỏ lựa chọn hiện tại và trả lại ID để bên gọi có thể đóng socket tương ứng.
    def leave(self):
        with self.lock:
            peer = self.current
            self.current = None
            return peer

    # Tin đến luôn vào lịch sử. Nếu chat chưa được chọn thì lưu thêm vào danh sách chưa đọc.
    def receive(self, peer_id, name, text):
        with self.lock:
            self.histories.setdefault(peer_id, []).append((name, text))
            self.directions.setdefault(peer_id, []).append("incoming")
            # Cắt phần cũ của cả hai danh sách để giữ tối đa 1.000 tin lịch sử theo peer.
            if len(self.histories[peer_id]) > 1000:
                del self.histories[peer_id][:-1000]
                del self.directions[peer_id][:-1000]
            # Nếu current trùng peer_id, người dùng đang xem đúng chat nên không thêm vào unread.
            active = self.current == peer_id
            if not active:
                inbox = self.unread.setdefault(peer_id, [])
                # Ví dụ hai tin từ B trong lúc đang xem A sẽ làm len(unread[B]) tăng lên 2.
                inbox.append((name, text))
                return False, len(inbox)
            return True, 0

    # Tin do mình gửi cũng được lưu lịch sử cùng hướng outgoing.
    def sent(self, peer_id, name, text):
        with self.lock:
            self.histories.setdefault(peer_id, []).append((name, text))
            # Hai danh sách được cập nhật cùng lúc dưới lock để snapshot không ghép lệch hướng.
            self.directions.setdefault(peer_id, []).append("outgoing")
            if len(self.histories[peer_id]) > 1000:
                del self.histories[peer_id][:-1000]
                del self.directions[peer_id][:-1000]

    # Ghép tên, nội dung, hướng thành một snapshot riêng cho GUI đọc.
    def snapshot(self, peer_id):
        with self.lock:
            history = self.histories.get(peer_id, ())
            directions = self.directions.get(peer_id, ())
            return [(name, message, direction) for (name, message), direction
                    in zip(history, directions)]

    # GUI chỉ cần đếm tin chưa đọc cho mỗi hàng người dùng.
    def unread_counts(self):
        with self.lock:
            # unread_counts() chỉ đưa số lượng cho GUI, không chia sẻ danh sách tin có thể bị sửa.
            return {peer_id: len(messages) for peer_id, messages in self.unread.items()}

    # Socket vừa ngắt chỉ được bỏ lựa chọn nếu nó thuộc đúng peer đang xem.
    def reset_if_current(self, peer_id):
        with self.lock:
            if self.current == peer_id:
                self.current = None
                return True
            return False
