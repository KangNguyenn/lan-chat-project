"""Bidirectional chat connections, handshake and deterministic deduplication."""
import socket
import threading

from .protocol import ProtocolError, recv_frame, send_frame


# Bọc một socket chat hai chiều và lưu hướng mở kết nối so với máy hiện tại.
class ChatConnection:
    def __init__(self, peer_id, sock, direction):
        self.peer_id = peer_id
        self.sock = sock
        self.direction = direction
        # Lock ở ChatConnection bảo vệ từng lượt gửi trên socket này. Manager có lock riêng cho bảng UUID → socket.
        self.lock = threading.Lock()
        self.closed = False

    # Lock của socket giữ các khung do nhiều thread gửi khỏi chen byte vào nhau.
    def send(self, frame):
        if self.closed:
            raise ConnectionError("Kết nối trò chuyện đã đóng.")
        send_frame(self.sock, frame, self.lock)

    def close(self, goodbye=False):
        if self.closed:
            return
        self.closed = True
        # BYE báo đóng ở tầng ứng dụng. Shutdown sau đó đánh thức thao tác đọc đang chờ.
        # Khi người dùng rời chat qua /leave, close_peer() chủ động gửi BYE trước khi dọn.
        if goodbye:
            try:
                send_frame(self.sock, {"type": "BYE"}, self.lock)
            except OSError:
                pass
        # SHUT_RDWR yêu cầu dừng cả đọc lẫn ghi. Máy kia có thể thấy EOF khi đọc.
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


# Bảng kết nối dùng UUID làm khóa và được chia sẻ giữa các thread.
class ConnectionManager:
    def __init__(self, app):
        self.app = app
        self.lock = threading.RLock()
        self.connections = {}

    def get(self, peer_id):
        # Socket đã đánh dấu closed bị xem như không có, để lần gửi sau có thể mở lại nếu peer còn hiện diện.
        with self.lock:
            session = self.connections.get(peer_id)
            return session if session and not session.closed else None

    # Chỉ giữ một kết nối chat cho mỗi peer. Có hai socket thì cả hai máy chọn cùng một socket.
    def _register(self, conn):
        with self.lock:
            # Nếu chưa có socket cũ còn mở, giữ luôn kết nối mới dù do bên nào mở.
            existing = self.connections.get(conn.peer_id)
            if existing and not existing.closed:
                # Máy có UUID nhỏ ưu tiên chiều đi. Máy có UUID lớn ưu tiên chiều đến của chính socket đó.
                # Each side chooses the SAME physical socket if both connected at once.
                # Ví dụ ID A nhỏ hơn B và cả hai cùng bấm chat. A chọn socket nó mở tới B.
                # Ở B, chính socket này đi vào qua accept(), nên B chọn chiều incoming.
                preferred = "outgoing" if self.app.identity < conn.peer_id else "incoming"
                if existing.direction == preferred or conn.direction != preferred:
                    conn.close()
                    return False
                # Thay mapping trước khi đóng socket cũ để reader cũ không xóa mapping mới.
                self.connections[conn.peer_id] = conn
                existing.close()
            else:
                self.connections[conn.peer_id] = conn
        return True

    def _on_disconnect(self, conn):
        removed = False
        was_current = False
        with self.lock:
            # Reader cũ có thể kết thúc muộn. Chỉ xóa bảng nếu mục hiện tại vẫn trỏ đúng socket này.
            if self.connections.get(conn.peer_id) is conn:
                # Kiểm tra bằng is vì cùng UUID có thể đã trỏ tới một ChatConnection khác.
                self.connections.pop(conn.peer_id, None)
                was_current = self.app.chats.reset_if_current(conn.peer_id)
                removed = True
        conn.close()
        if removed:
            self.app.emit("connection_closed", peer_id=conn.peer_id)
        if was_current:
            p = self.app.peers.get(conn.peer_id)
            self.app.notice(f"[*] Đã ngắt kết nối với {p.name if p else conn.peer_id}.")

    # Một reader đọc lần lượt các khung trên một socket chat, xử lý đến khi ngắt kết nối.
    def _read_loop(self, conn):
        try:
            while not self.app.stop_event.is_set():
                # recv_frame() có thể chờ dữ liệu. Mỗi socket có reader riêng nên không giữ vòng nhận chung của listener.
                frame = recv_frame(conn.sock)
                # BYE là tín hiệu rời chat, còn các khung MSG mới mang nội dung.
                if frame["type"] == "BYE":
                    break
                if frame["type"] == "MSG":
                    text = frame.get("text")
                    # Chat chỉ chấp nhận nội dung MSG kiểu str và trong giới hạn byte UTF-8.
                    if not isinstance(text, str) or len(text.encode("utf-8")) > 65536:
                        raise ProtocolError("Nội dung tin nhắn không hợp lệ.")
                    # Lấy tên hiển thị từ PeerStore rồi cập nhật lịch sử và số tin chưa đọc.
                    peer = self.app.peers.get(conn.peer_id)
                    name = peer.name if peer else conn.peer_id[:8]
                    # receive() trả active và count để quyết định in nội dung hay chỉ báo có tin chưa đọc.
                    active, count = self.app.chats.receive(conn.peer_id, name, text)
                    self.app.emit("message_received", peer_id=conn.peer_id,
                                  name=name, text=text, unread=count)
                    # Báo nội dung nếu đang mở đúng chat. Các chat khác chỉ báo số tin mới ở CLI.
                    if active:
                        self.app.notice(f"[{name}] {text}")
                    else:
                        self.app.notice(f"[*] Tin nhắn mới từ {name} ({count} tin chưa đọc).")
                else:
                    # Một khung lạ bị xem là lỗi giao thức chat, rồi finally dọn socket.
                    raise ProtocolError("Nhận được khung dữ liệu không đúng loại trong cuộc trò chuyện.")
        # Khi lỗi, chỉ báo mất kết nối nếu socket vẫn là phiên chat hiện tại.
        except (EOFError, OSError, ProtocolError) as exc:
            if not self.app.stop_event.is_set() and self.get(conn.peer_id) is conn:
                self.app.notice(f"[!] Mất kết nối trò chuyện: {exc}")
        finally:
            self._on_disconnect(conn)

    # Worker đã được listener tạo sẵn nên có thể chạy vòng đọc ngay trên thread đó.
    def accept(self, sock, hello, addr):
        peer_id = hello["id"]
        conn = ChatConnection(peer_id, sock, "incoming")
        if self._register(conn):
            self._read_loop(conn)  # already on TCP accept worker

    # Dùng lại socket đang hoạt động trước khi thử kết nối mới đến IP và cổng của peer.
    def connect(self, peer):
        # Chọn người đang có kết nối mở sẽ đi thẳng qua nhánh old, không tạo TCP mới.
        old = self.get(peer.peer_id)
        if old:
            return old
        # create_connection() hoàn tất kết nối TCP của hệ điều hành trước khi send_frame() chạy.
        sock = socket.create_connection((peer.ip, peer.port), timeout=4)
        try:
            # Trao đổi HELLO trên TCP đã kết nối, rồi kiểm tra đúng ID và đúng loại chat.
            sock.settimeout(5)
            send_frame(sock, self.app.hello("chat"))
            response = recv_frame(sock)
            self.app.validate_hello(response, expected_id=peer.peer_id, kind="chat")
            # Bỏ timeout HELLO sau khi bắt tay ứng dụng, để một chat yên lặng vẫn chờ tin được.
            sock.settimeout(None)
            conn = ChatConnection(peer.peer_id, sock, "outgoing")
            # Socket chiều đi cần một thread đọc mới để luồng gọi có thể tiếp tục gửi.
            if self._register(conn):
                threading.Thread(target=self._read_loop, args=(conn,), daemon=True).start()
                return conn
            # Nếu vừa thua bước chọn socket trùng, lấy socket đang được giữ hoặc kết nối lại nếu nó đã mất.
            # Lúc hai phía cùng mở chat, hàm có thể trả về socket khác với socket vừa tạo.
            return self.get(peer.peer_id) or self.connect(peer)
        except Exception:
            sock.close()
            raise

    # Khi chưa có socket chat, thử mở qua endpoint vẫn còn trong danh sách peer.
    def send_message(self, peer_id, text):
        conn = self.get(peer_id)
        if not conn:
            peer = self.app.peers.get(peer_id)
            if not peer:
                raise ConnectionError("Người dùng đã ngoại tuyến.")
            conn = self.connect(peer)
        # Khung chỉ mang type và text. Bên nhận xác định người gửi nhờ ID đã gắn với socket lúc HELLO.
        conn.send({"type": "MSG", "text": text})

    # Gửi BYE cho một peer rồi dọn phiên chat và socket cục bộ.
    def close_peer(self, peer_id):
        conn = self.get(peer_id)
        if conn:
            # Graceful application-layer close; avoid a stray error on the peer.
            try:
                conn.send({"type": "BYE"})
            except OSError:
                pass
            self._on_disconnect(conn)

    # Tách danh sách dưới lock rồi đóng các socket bên ngoài lock.
    def stop(self):
        with self.lock:
            sessions = list(self.connections.values())
            # Xóa mapping trước để các reader đang thoát không xử lý lại phiên trong bảng.
            self.connections.clear()
        for session in sessions:
            session.close()
