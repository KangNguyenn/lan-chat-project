"""Orchestrates UDP discovery, TCP chat and file worker threads."""
import socket
import threading
import uuid

from .connections import ConnectionManager
from .discovery import Discovery
from .peers import PRESENCE_LABELS, ChatStore, PeerStore
from .protocol import ProtocolError, recv_frame, send_frame
from .startup import StartupConfig
from .transfer import TransferManager


# Backend điều phối discovery, chat, truyền tệp và cung cấp API cho cả hai giao diện.
class LanChatApp:
    # Ví dụ A khởi động với port=0. Lớp này mở listener trước để tìm số cổng thật của A.
    # Sau đó Discovery mới gửi UDP HELLO, để B có thể lấy đúng cổng khi gọi connect().
    def __init__(self, name, port=StartupConfig.port, broadcast="255.255.255.255", notify=print,
                 downloads=StartupConfig.downloads, event_sink=None):
        if not name or len(name) > 60:
            raise ValueError("Tên hiển thị phải có từ 1 đến 60 ký tự.")
        # Mỗi lần mở app tạo một ID mới. Hai người trùng tên vẫn được lưu riêng.
        self.identity = uuid.uuid4().hex
        self.name = name
        # self.port ban đầu là cổng yêu cầu. start() thay nó bằng cổng mà hệ điều hành đã bind.
        self.port = port
        self.broadcast = broadcast
        self.notice = notify
        self.event_sink = event_sink
        # Các vòng lặp mạng đọc chung cờ dừng. Lock bảo vệ trạng thái online/away.
        self.stop_event = threading.Event()
        self.status_lock = threading.Lock()
        self._status = "online"
        # Tách dữ liệu peer, lịch sử chat, socket chat và socket truyền tệp thành các đối tượng riêng.
        self.peers = PeerStore(notify, self.emit)
        # ChatStore giữ lịch sử kể cả khi socket được mở lại. ConnectionManager chỉ giữ phiên TCP đang kết nối.
        self.chats = ChatStore()
        self.connections = ConnectionManager(self)
        self.transfers = TransferManager(self, downloads)
        self.listener = None
        self.discovery = None
        self.accept_thread = None
        # Theo dõi worker xử lý kết nối đến để có thể chờ chúng khi thoát.
        self.workers = set()
        self.workers_lock = threading.Lock()

    # GUI nhận sự kiện có cấu trúc qua event_sink. notice dùng cho thông báo dạng chữ.
    def emit(self, event_type, **data):
        if self.event_sink is not None:
            # Mỗi event là một dict như {"type": "message_received", "peer_id": ..., "text": ...}.
            # Hàm emit() không vẽ widget. GUI nhận dict qua queue rồi tự xử lý ở _tick().
            self.event_sink({"type": event_type, **data})

    def get_status(self):
        with self.status_lock:
            return self._status

    # Đổi trạng thái cục bộ. Gói UDP định kỳ tiếp theo sẽ lấy giá trị mới qua get_status().
    def set_status(self, status):
        if status not in ("online", "away"):
            raise ValueError("Dùng /status online để đặt trạng thái Trực tuyến hoặc /status away để đặt Vắng mặt.")
        with self.status_lock:
            self._status = status
        self.notice(f"[*] Trạng thái của bạn: {PRESENCE_LABELS[status]}")

    # HELLO tầng ứng dụng chạy sau khi TCP đã kết nối. kind cho biết socket dùng để chat hay gửi tệp.
    def hello(self, kind):
        # HELLO này là JSON trong khung TCP, gồm cả version và kind. UDP HELLO do discovery.py tạo.
        # Một máy có thể nhận hai kết nối vào cùng cổng. kind quyết định kết nối chat hay truyền tệp.
        return {"type": "HELLO", "version": 1, "id": self.identity,
                "name": self.name, "port": self.port, "kind": kind}

    # Hai phía kiểm tra trường bắt buộc. Bên chủ động còn đối chiếu ID và kind đã yêu cầu.
    @staticmethod
    def validate_hello(value, expected_id=None, kind=None):
        if (value.get("type") != "HELLO" or value.get("version") != 1
                or value.get("kind") not in ("chat", "file")
                or not isinstance(value.get("id"), str) or not 1 <= len(value["id"]) <= 80
                or not isinstance(value.get("name"), str) or not 1 <= len(value["name"]) <= 60
                or not isinstance(value.get("port"), int)
                or isinstance(value.get("port"), bool) or not 1 <= value["port"] <= 65535):
            raise ProtocolError("Bản tin bắt tay HELLO không hợp lệ.")
        # Bên chủ động đã biết ID từ discovery nên kiểm tra ID trong HELLO phản hồi.
        if expected_id is not None and value["id"] != expected_id:
            raise ProtocolError("Mã người dùng không khớp với thông tin đã nhận qua UDP.")
        # Nếu gọi mở socket tệp mà đầu kia trả kind chat, dừng xử lý trước khi gửi byte tệp.
        if kind is not None and value["kind"] != kind:
            raise ProtocolError("Loại kết nối TCP không đúng với yêu cầu.")

    def start(self):
        if self.listener:
            return
        # Một TCP listener nhận cả chat lẫn tệp. Mỗi accept() tạo socket kết nối riêng.
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # SO_REUSEADDR hỗ trợ bind lại địa chỉ theo quy tắc của hệ điều hành.
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            # Bind trên mọi địa chỉ IPv4 cục bộ. Cổng cấu hình 0 để hệ điều hành chọn cổng trống.
            server.bind(("", self.port))
            # listen(16) đặt backlog, tức tham số hàng đợi kết nối chờ accept.
            server.listen(16)
            # Timeout cho phép vòng accept quay lại kiểm tra cờ dừng.
            server.settimeout(1)
            # Lấy cổng thực tế trước khi quảng bá cho peer khác.
            self.port = server.getsockname()[1]
            self.listener = server
            # Discovery nhận hàm self.get_status để đọc trạng thái mới ở mỗi lượt phát.
            self.discovery = Discovery(self.identity, self.name, self.port, self.get_status,
                                       self.peers, self.notice, self.broadcast, self.stop_event, self.emit)
            self.discovery.start()
            self.accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
            self.accept_thread.start()
        # Nếu khởi động lỗi giữa chừng, giải phóng socket và các dịch vụ đã mở.
        except Exception:
            server.close()
            self.stop()
            raise
        self.notice(f"[*] {self.name}: TCP {self.port}, UDP 9999, địa chỉ quảng bá {self.broadcast}")

    def _accept_loop(self):
        # Thread accept chỉ nhận socket và giao việc đọc cho worker, rồi tiếp tục chờ kết nối.
        while not self.stop_event.is_set():
            try:
                # listener.accept() trả conn và addr. conn chỉ dùng cho kết nối này.
                # Socket listener tiếp tục đứng chờ những peer khác.
                conn, addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self._incoming, args=(conn, addr), daemon=True)
            with self.workers_lock:
                self.workers.add(thread)
            thread.start()

    def _incoming(self, sock, addr):
        # owned theo dõi ai có trách nhiệm đóng socket nếu xử lý gặp lỗi.
        owned = True
        try:
            # Đặt timeout cho bước nhận HELLO để một kết nối im lặng không giữ worker vô thời hạn.
            # Hệ điều hành đã xử lý bắt tay SYN, SYN/ACK, ACK trước khi ứng dụng đọc HELLO.
            sock.settimeout(6)
            hello = recv_frame(sock)
            self.validate_hello(hello)
            # ID giống self.identity nghĩa là kết nối quay lại chính phiên đang chạy.
            if hello["id"] == self.identity:
                raise ProtocolError("Không thể kết nối với chính mình.")
            # Cập nhật endpoint từ IP nguồn của kết nối và cổng nghe nằm trong HELLO.
            known = self.peers.get(hello["id"])
            # Nếu trước đó đã thấy peer qua discovery, giữ trạng thái online/away đã biết.
            status = known.status if known else "online"
            # addr[0] là IP của phía kết nối. hello["port"] là cổng họ dùng để lắng nghe.
            # Cổng nguồn của kết nối TCP đi thường là cổng tạm, nên không dùng addr[1] làm cổng nghe của peer.
            self.peers.observe(hello["id"], hello["name"], addr[0], hello["port"], status)
            # Trả HELLO cùng kind rồi giao socket cho đúng manager.
            send_frame(sock, self.hello(hello["kind"]))
            sock.settimeout(None)
            # Khi vào manager, socket sẽ được đóng theo vòng đời của chat hoặc của lượt truyền tệp.
            if hello["kind"] == "chat":
                owned = False
                # accept() của ConnectionManager chạy vòng đọc chat trên chính worker này.
                self.connections.accept(sock, hello, addr)
            else:
                owned = False
                # receive_file() đọc metadata và byte tệp đến khi hoàn tất một lượt nhận.
                self.transfers.receive_file(sock, hello)
        except (OSError, EOFError, ProtocolError) as exc:
            if not self.stop_event.is_set():
                self.notice(f"[!] Kết nối TCP không hợp lệ từ {addr[0]}: {exc}")
                self.emit("incoming_error", ip=addr[0])
        # Nếu chưa chuyển socket cho manager, worker này tự đóng trước khi rời danh sách.
        finally:
            if owned:
                sock.close()
            with self.workers_lock:
                self.workers.discard(threading.current_thread())

    # CLI mở hoặc lấy lại kết nối trước khi đổi cuộc chat đang chọn và in tin chưa đọc.
    def select_chat(self, peer):
        self.connections.connect(peer)
        # select() vừa đặt current, vừa lấy toàn bộ danh sách tin chưa đọc để CLI in ra.
        unseen = self.chats.select(peer.peer_id)
        self.notice(f"[*] Đang trò chuyện với {peer.name} ({peer.ip}:{peer.port})")
        if unseen:
            self.notice(f"[*] Có {len(unseen)} tin nhắn chưa đọc:")
            for name, msg in unseen:
                self.notice(f"[{name}] {msg}")

    # Giới hạn tin nhắn theo số byte UTF-8. Một chữ tiếng Việt có thể chiếm nhiều hơn một byte.
    def send_text_to(self, peer_id, text):
        # len(text.encode("utf-8")) là số byte payload chữ. protocol.py còn kiểm tra kích thước cả JSON.
        if not isinstance(text, str) or len(text.encode("utf-8")) > 65536:
            raise ValueError("Tin nhắn vượt quá giới hạn 64 KiB.")
        if not text.strip():
            raise ValueError("Tin nhắn không được để trống.")
        # Chỉ ghi lịch sử gửi sau khi thao tác gửi khung vào socket thành công.
        self.connections.send_message(peer_id, text)
        self.chats.sent(peer_id, self.name, text)
        # Sự kiện gửi thành công nghĩa là ứng dụng cục bộ đã gửi được khung vào socket.
        # Giao thức MSG không có xác nhận rằng người nhận đã mở hay đọc tin.
        self.emit("message_sent", peer_id=peer_id, name=self.name, text=text)
        self.notice(f"[{self.name}] {text}")

    # Đọc peer hiện tại dưới lock. Việc gửi qua mạng diễn ra sau khi thả lock.
    def send_text(self, text):
        with self.chats.lock:
            peer_id = self.chats.current
        if peer_id is None:
            raise ValueError("Bạn chưa chọn người để trò chuyện. Dùng /chat <tên|số>.")
        self.send_text_to(peer_id, text)

    # Kết nối gửi tệp cần endpoint của peer từ danh sách hiện tại.
    def send_file_to(self, peer_id, path):
        peer = self.peers.get(peer_id)
        if peer is None:
            raise ValueError("Người dùng đã ngoại tuyến.")
        self.transfers.send_file(peer, path)

    # Dạng gọi dành cho CLI lấy peer từ cuộc chat hiện tại.
    def send_file(self, path):
        with self.chats.lock:
            peer_id = self.chats.current
        if peer_id is None:
            raise ValueError("Hãy mở cuộc trò chuyện bằng /chat trước khi gửi tệp.")
        self.send_file_to(peer_id, path)

    # Phát tín hiệu dừng trước, đóng dịch vụ mạng rồi chờ các thread với thời hạn.
    def stop(self):
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        if self.discovery:
            # Đóng dịch vụ discovery và listener trước để hạn chế tạo thêm kết nối lúc đang tắt.
            self.discovery.stop()
        if self.listener:
            self.listener.close()
            self.listener = None
        # Manager đóng socket đang dùng. Việc này giúp vòng đọc đang chờ I/O có cơ hội tỉnh dậy và thoát.
        self.connections.stop()
        self.transfers.stop()
        if self.accept_thread:
            # join(timeout=...) chờ tối đa theo từng lần gọi, nên quá thời hạn vẫn tiếp tục dọn phần khác.
            self.accept_thread.join(timeout=1.5)
        # Chụp danh sách worker dưới lock rồi thả lock trước khi join, để worker còn tự xóa mình.
        with self.workers_lock:
            workers = list(self.workers)
        for thread in workers:
            if thread is not threading.current_thread():
                thread.join(timeout=1)
