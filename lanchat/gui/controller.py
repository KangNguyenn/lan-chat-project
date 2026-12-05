"""Thread-safe adapter between the Tkinter UI and the shared networking backend."""
import logging
import queue
import threading

from ..app import LanChatApp
from ..protocol import ProtocolError


# Controller chuyển thao tác GUI xuống backend và nhận sự kiện phản hồi qua hàng đợi.
class ChatController:
    def __init__(self, name, port, broadcast, downloads):
        # Worker backend đưa dict sự kiện vào queue. Cửa sổ tự lấy ra trên luồng Tk.
        self.events = queue.Queue()
        # Trong GUI, thông báo chữ của backend đi vào debug log. Giao diện đọc các dict sự kiện để vẽ.
        self.app = LanChatApp(name, port, broadcast, notify=logging.getLogger(__name__).debug,
                              downloads=downloads, event_sink=self.events.put)
        self.closing = threading.Event()
        self.workers = set()
        self.workers_lock = threading.Lock()

    def start(self):
        self.app.start()

    # Chạy thao tác có thể chờ socket hoặc đĩa trên worker, để Tk tiếp tục nhận thao tác.
    def _background(self, action, func, *args, **extra):
        if self.closing.is_set():
            return

        # Lỗi thao tác được đưa vào queue cùng thông tin cần cho GUI hiển thị hoặc phục hồi ô nhập.
        def task():
            try:
                # func(*args) là hàm được giao cho thread, chẳng hạn app.send_text_to(peer_id, message).
                func(*args)
            except (OSError, EOFError, ValueError, ProtocolError) as exc:
                logging.getLogger(__name__).debug("GUI action failed: %s", exc)
                if not self.closing.is_set():
                    # Nếu người dùng vẫn đang mở app, gắn mô tả lỗi và dữ liệu bổ sung vào event action_error.
                    self.events.put({"type": "action_error", "action": action,
                                     "error": str(exc), **extra})
            # Worker tự bỏ tên khỏi danh sách theo dõi khi xong.
            finally:
                with self.workers_lock:
                    self.workers.discard(threading.current_thread())

        # Mỗi thao tác nền có một thread. Không gọi widget trong task().
        thread = threading.Thread(target=task, name=f"gui-{action}", daemon=True)
        with self.workers_lock:
            self.workers.add(thread)
        thread.start()

    # Chọn lịch sử chat ngay. Nếu peer còn trong danh sách, thử kết nối TCP ở nền.
    def select(self, peer_id):
        # Chọn chat trong ChatStore cũng xóa số tin chưa đọc của peer cho lần vẽ kế tiếp.
        self.app.chats.select(peer_id)
        peer = self.app.peers.get(peer_id)
        # Nếu hàng đang xem là peer ngoại tuyến, vẫn xem được lịch sử trong RAM.
        if peer is not None:
            self._background("connect", self.app.connections.connect, peer)

    # Truyền kèm peer và nội dung để cửa sổ biết nên phục hồi tin nháp nào nếu gửi lỗi.
    def send_message(self, peer_id, message):
        self._background("send message", self.app.send_text_to, peer_id, message,
                         peer_id=peer_id, message=message)

    # Lệnh gửi tệp ở đây gọi backend. TransferManager tự tạo worker truyền dữ liệu.
    def send_file(self, peer_id, path):
        self._background("send file", self.app.send_file_to, peer_id, path)

    # Ngừng nhận tác vụ mới, dừng backend rồi chờ các tác vụ đã khởi chạy trong thời gian giới hạn.
    def stop(self):
        if self.closing.is_set():
            return
        # closing báo cho các lời gọi sau rằng GUI đang thoát, đồng thời chặn đăng lỗi lên GUI đang đóng.
        self.closing.set()
        self.app.stop()
        with self.workers_lock:
            # Copy tập worker để việc chờ bên ngoài lock không cản finally tự xóa worker.
            pending = list(self.workers)
        for thread in pending:
            if thread is not threading.current_thread():
                thread.join(timeout=0.2)
