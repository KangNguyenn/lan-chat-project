"""Responsive command line: one output queue and prompt_toolkit redraw."""
import queue
import threading

from .app import LanChatApp
from .peers import PRESENCE_LABELS
from .protocol import ProtocolError
from .startup import StartupConfig, parse_name, parse_port


# Hỏi lại riêng trường đang sai cho đến khi parser chấp nhận.
def _prompt_value(label, parse, default=""):
    while True:
        value = input(label)
        try:
            # value or default dùng mặc định khi input() trả chuỗi rỗng. parse() mới quyết định giá trị hợp lệ.
            return parse(value or default)
        except ValueError as exc:
            print(f"[!] {exc}")


# Enter chọn giá trị mặc định ở những trường đã có mặc định.
def prompt_startup_config():
    print("LAN Chat — Cấu hình khởi động")
    name = _prompt_value("Tên hiển thị: ", parse_name)
    port = _prompt_value(f"Cổng TCP lắng nghe [{StartupConfig.port}]: ", parse_port, StartupConfig.port)
    bcast = input(f"Địa chỉ quảng bá UDP [{StartupConfig.bcast}]: ") or StartupConfig.bcast
    downloads = input(f"Thư mục lưu tệp nhận [{StartupConfig.downloads}]: ") or StartupConfig.downloads
    return StartupConfig(name, port, bcast, downloads)


class Console:
    def __init__(self, name, port, broadcast, downloads):
        # Worker mạng chỉ đưa thông báo vào hàng đợi. Thread in lo phần hiển thị.
        self.events = queue.Queue()
        self.finished = threading.Event()
        # events.put được dùng làm hàm notify. Một thông báo backend sẽ trở thành một mục trong queue.
        self.app = LanChatApp(name, port, broadcast, notify=self.events.put,
                              downloads=downloads)
        self.printer = None

    # In đến khi nhận tín hiệu kết thúc và hàng đợi đã rỗng.
    def _print_events(self):
        while not self.finished.is_set() or not self.events.empty():
            try:
                # Timeout 0,1 giây để thread in có thể quay lại xem finished khi queue đang rỗng.
                print(self.events.get(timeout=0.1), flush=True)
            except queue.Empty:
                pass

    # Có thể chọn theo số trong danh sách hiện tại hoặc tên khớp chính xác.
    def _find_peer(self, target):
        peers = self.app.peers.list()
        # /chat 1 chọn mục đầu tiên vì số hiển thị đếm từ 1 còn list Python đếm từ 0.
        if target.isdecimal():
            index = int(target) - 1
            return peers[index] if 0 <= index < len(peers) else None
        # Nếu trùng tên, yêu cầu người dùng chọn bằng số để phân biệt.
        found = [peer for peer in peers if peer.name == target]
        if len(found) > 1:
            raise ValueError("Có nhiều người dùng trùng tên. Hãy dùng /list rồi chọn theo số thứ tự.")
        return found[0] if found else None

    def _process(self, line):
        # Dòng không mở đầu bằng / được xử lý như tin nhắn thường.
        if not line.startswith("/"):
            if line.strip():
                self.app.send_text(line)
            return True
        # Chỉ tách ở dấu cách đầu tiên để tham số có thể chứa tên hoặc đường dẫn có khoảng trắng.
        cmd, _, param = line.partition(" ")
        # Chuẩn hóa tên lệnh thành chữ thường. Phần tham số chỉ bỏ khoảng trắng ở hai đầu.
        cmd, param = cmd.lower(), param.strip()
        if cmd == "/help":
            self.events.put(
                "Các lệnh\n"
                "  /list                   Xem danh sách người dùng và trạng thái.\n"
                "  /chat <tên|số>          Mở cuộc trò chuyện qua TCP.\n"
                "  <tin nhắn>              Gửi tin nhắn cho người đang trò chuyện.\n"
                "  /send <tệp>             Gửi tệp cho người đang trò chuyện.\n"
                "  /leave                  Rời cuộc trò chuyện hiện tại.\n"
                "  /status <online|away>   Đổi trạng thái qua UDP (trực tuyến hoặc vắng mặt).\n"
                "  /help                   Xem các lệnh.\n"
                "  /quit                   Thoát ứng dụng."
            )
        # Dùng cùng danh sách và thứ tự mà _find_peer() dùng để tra số.
        elif cmd == "/list":
            peers = self.app.peers.list()
            if not peers:
                self.events.put("[*] Chưa có người dùng nào trực tuyến.")
            for i, peer in enumerate(peers, 1):
                self.events.put(f"{i}. {peer.name} ({peer.ip}:{peer.port}) - {PRESENCE_LABELS[peer.status]}")
        # /chat chuyển peer tìm được cho backend để mở TCP và đánh dấu chat hiện tại.
        elif cmd == "/chat":
            peer = self._find_peer(param) if param else None
            if not peer:
                raise ValueError("Không tìm thấy người dùng. Dùng /list để xem danh sách.")
            # select_chat() có thể chờ lúc mở TCP, còn worker nhận tin và thread in vẫn chạy.
            self.app.select_chat(peer)
        # /send chuyển đường dẫn sang backend. Worker truyền tệp sẽ gửi dữ liệu ở nền.
        elif cmd == "/send":
            if not param:
                raise ValueError("Cú pháp: /send <tệp>")
            # Cho phép gõ đường dẫn như /send "anh demo.png" bằng cách bỏ dấu nháy ở hai đầu.
            self.app.send_file(param.strip('"').strip("'"))
        # /status đổi giá trị mà discovery sẽ quảng bá ở các lượt gửi sau.
        elif cmd == "/status":
            self.app.set_status(param)
        # /leave bỏ chat đang chọn và đóng riêng socket chat của peer đó.
        elif cmd == "/leave":
            peer_id = self.app.chats.leave()
            # leave() trả lại UUID vừa bỏ chọn. Dựa vào UUID đó để đóng đúng kết nối.
            if peer_id:
                self.app.connections.close_peer(peer_id)
                self.events.put("[*] Đã rời cuộc trò chuyện.")
            else:
                self.events.put("[*] Bạn chưa mở cuộc trò chuyện nào.")
        # False trả về vòng lặp bên ngoài để thoát toàn ứng dụng.
        elif cmd == "/quit":
            return False
        else:
            raise ValueError("Lệnh không hợp lệ. Dùng /help để xem các lệnh.")
        return True

    def run(self):
        # Chỉ cần prompt_toolkit khi chạy CLI.
        try:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.patch_stdout import patch_stdout
        except ImportError as exc:
            raise RuntimeError("Cần thư viện prompt_toolkit. Hãy cài bằng lệnh python -m pip install -r requirements.txt") from exc
        self.printer = threading.Thread(target=self._print_events, daemon=True)
        self.printer.start()
        try:
            # patch_stdout giúp in thông báo từ thread khác mà vẫn giữ dòng người dùng đang nhập.
            with patch_stdout():
                self.app.start()
                self.events.put("[*] Gõ /help để xem các lệnh.")
                # erase_when_done dọn dòng prompt cũ sau khi nhập xong.
                session = PromptSession(erase_when_done=True)
                # Đây là vòng nhập lệnh. Lỗi một thao tác được in ra rồi quay lại prompt.
                while True:
                    try:
                        # Ctrl+C hoặc EOF thoát ở tầng nhập liệu. /quit thoát sau khi _process() trả False.
                        line = session.prompt("> ")
                    except (KeyboardInterrupt, EOFError):
                        break
                    try:
                        if not self._process(line):
                            break
                    except (ValueError, OSError, EOFError, ProtocolError) as exc:
                        # Đưa lỗi vào cùng hàng đợi để dùng chung luồng in đang phối hợp với prompt.
                        self.events.put(f"[!] {exc}")
        # Dừng backend trước để hạn chế thông báo mới, sau đó cho thread in xả hàng đợi.
        finally:
            self.app.stop()
            self.finished.set()
            if self.printer:
                self.printer.join(timeout=2)
