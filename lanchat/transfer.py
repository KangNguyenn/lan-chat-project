"""Dedicated TCP stream per file, without blocking chat messages."""
import os
import pathlib
import socket
import threading
import time
import uuid

from .protocol import ProtocolError, recv_exact, recv_frame, send_frame

# Đọc từng khối 64 KiB để truyền tệp mà chỉ phải giữ từng phần dữ liệu trong RAM.
CHUNK_SIZE = 64 * 1024
# 2 GiB là giới hạn cho một tệp, còn 64 KiB là kích thước một khối đọc hoặc ghi.
MAX_FILE_SIZE = 2 * 1024 * 1024 * 1024


# Mỗi lượt gửi dùng socket TCP riêng, nên socket chat vẫn tiếp tục gửi và nhận tin.
class TransferManager:
    def __init__(self, app, downloads="downloads"):
        self.app = app
        self.downloads = pathlib.Path(downloads)
        self.lock = threading.RLock()
        # Theo dõi socket và thread gửi để lúc thoát có thể yêu cầu ngắt I/O và chờ thread đang chạy.
        self.sockets = set()
        self.threads = set()

    # Cập nhật tập socket dưới lock. Khi rút socket khỏi tập thì đóng nó.
    def _add_sock(self, sock):
        with self.lock:
            self.sockets.add(sock)

    def _remove_sock(self, sock):
        with self.lock:
            self.sockets.discard(sock)
        try:
            sock.close()
        except OSError:
            pass

    # Kiểm tra đường dẫn và kích thước trước khi giao việc gửi cho thread nền.
    def send_file(self, peer, path):
        path = pathlib.Path(path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Không tìm thấy tệp: {path}")
        # Chụp kích thước trước khi tạo worker để bên nhận biết phải lấy bao nhiêu byte.
        size = path.stat().st_size
        if size > MAX_FILE_SIZE:
            raise ValueError("Tệp vượt quá giới hạn 2 GiB.")
        thread = threading.Thread(target=self._send_worker, args=(peer, path, size), daemon=True)
        # Ghi nhận worker trước khi chạy nó. Sau khi chạy xong, worker sẽ tự xóa mình trong finally.
        with self.lock:
            self.threads.add(thread)
        thread.start()

    # Cập nhật tiến độ theo mốc tăng 10 điểm phần trăm, theo thời gian hoặc khi đạt 100%.
    def _progress(self, peer_id, direction, name, done, size, state):
        # Dùng số byte thực đã gửi hoặc đã ghi để tính phần trăm. Tệp rỗng có giá trị quy ước 100%.
        percent = 100 if size == 0 else int(done * 100 / size)
        now = time.monotonic()
        if percent == 100 or percent >= state[0] + 10 or now - state[1] > 1:
            # state giữ phần trăm và thời điểm của lần cập nhật trước để giảm số thông báo.
            state[:] = [percent, now]
            label = "Đang gửi" if direction == "Sending" else "Đang nhận"
            self.app.notice(f"[*] {label} {name}: {percent}% ({done}/{size} byte)")
            self.app.emit("transfer_progress", peer_id=peer_id, direction=direction,
                          name=name, done=done, size=size, percent=percent)

    # Worker gửi thực hiện trọn một lượt truyền, từ kết nối tới chờ kết quả lưu từ peer.
    def _send_worker(self, peer, path, size):
        sock = None
        try:
            self.app.emit("transfer_started", peer_id=peer.peer_id, direction="Sending",
                          name=path.name, size=size)
            # Mở TCP tới cùng cổng listener mà chat sử dụng, nhưng trao đổi HELLO với kind=file.
            sock = socket.create_connection((peer.ip, peer.port), timeout=5)
            self._add_sock(sock)
            sock.settimeout(8)
            # Trên stream này, thứ tự là HELLO hai chiều, FILE_META, byte tệp và FILE_ACK.
            send_frame(sock, self.app.hello("file"))
            reply = recv_frame(sock)
            # Kiểm tra phản hồi trước khi gửi metadata để xác nhận đã vào đúng phiên xử lý tệp.
            self.app.validate_hello(reply, expected_id=peer.peer_id, kind="file")
            # Mã transfer_id giúp ghép ACK với đúng lượt gửi. Metadata mô tả tên và số byte sắp truyền.
            transfer_id = uuid.uuid4().hex
            send_frame(sock, {"type": "FILE_META", "name": path.name,
                              "size": size, "transfer_id": transfer_id})
            # Allow long transfers with a blocking socket; closing it cancels the transfer.
            # Chuyển sang blocking cho giai đoạn gửi dữ liệu dài.
            sock.settimeout(None)
            progress = [-10, time.monotonic()]
            sent = 0
            # Sau metadata, gửi byte của tệp trực tiếp theo từng khối cho tới EOF của tệp nguồn.
            with path.open("rb") as stream:
                while True:
                    # Ví dụ tệp 130 KiB được đọc thành các khối 64 KiB, 64 KiB và 2 KiB.
                    data = stream.read(CHUNK_SIZE)
                    if not data:
                        break
                    # Từ đây không thêm header JSON trước mỗi khối. Bên nhận đã biết tổng số byte từ FILE_META.
                    sock.sendall(data)
                    sent += len(data)
                    self._progress(peer.peer_id, "Sending", path.name, sent, size, progress)
            # So sánh với kích thước ban đầu để phát hiện tệp tăng hoặc giảm số byte trong lúc gửi.
            # Kiểm tra số byte chỉ phát hiện chênh lệch kích thước, không so nội dung tệp.
            if sent != size:
                raise OSError("Tệp đã thay đổi trong khi gửi.")
            # A receiving peer must acknowledge saving the complete file.
            # Sau phần dữ liệu, quay lại đọc một khung JSON. FILE_ACK cho biết ứng dụng nhận đã lưu tệp.
            sock.settimeout(15)
            ack = recv_frame(sock)
            # Đạt 100% phía gửi vẫn có thể gặp lỗi lúc chờ ACK. Bên nhận còn phải hoàn tất lưu tệp.
            # Điều kiện thành công yêu cầu đúng loại ACK, đúng transfer_id và trường ok có giá trị đúng.
            if ack.get("type") != "FILE_ACK" or ack.get("transfer_id") != transfer_id or not ack.get("ok"):
                raise OSError(f"Bên nhận chưa xác nhận đã lưu tệp: {ack.get('error', 'lỗi chưa xác định')}")
            self.app.notice(f"[*] Đã gửi tệp: {path.name}")
            self.app.emit("transfer_completed", peer_id=peer.peer_id, direction="Sending",
                          name=path.name, size=size)
        # Chuyển lỗi sang thông báo và sự kiện cho UI, rồi luôn dọn tài nguyên của lượt gửi.
        except (OSError, EOFError, ValueError, ProtocolError) as exc:
            self.app.notice(f"[!] Không thể gửi {path.name}: {exc}")
            self.app.emit("transfer_failed", peer_id=peer.peer_id, direction="Sending",
                          name=path.name, error=str(exc))
        finally:
            # Dù lỗi xảy ra ở kết nối, gửi dữ liệu hay chờ ACK, worker đều gỡ socket nếu đã tạo.
            if sock is not None:
                self._remove_sock(sock)
            with self.lock:
                self.threads.discard(threading.current_thread())

    # Bên nhận chạy trên worker mà TCP listener đã tạo cho kết nối này.
    def receive_file(self, sock, hello):
        self._add_sock(sock)
        partial = None
        transfer_id = None
        try:
            # Khung đầu sau HELLO phải là FILE_META để bên nhận biết tên và chính xác bao nhiêu byte cần đọc.
            sock.settimeout(10)
            meta = recv_frame(sock)
            if meta.get("type") != "FILE_META":
                raise ProtocolError("Thiếu bản tin FILE_META.")
            # size xác định nơi kết thúc byte tệp. transfer_id được gửi lại trong ACK.
            name, size = meta.get("name"), meta.get("size")
            transfer_id = meta.get("transfer_id")
            # Loại ký tự phân tách đường dẫn và các ký tự tên tệp bị cấm theo giao thức.
            if (not isinstance(name, str) or not name or name in (".", "..")
                    or len(name) > 200 or any(ord(char) < 32 for char in name)
                    # Tên phải là tên tệp đơn giản. Dấu / hoặc dấu ngược có thể dẫn tới một đường dẫn.
                    or any(char in name for char in '/\\<>:"|?*')):
                raise ProtocolError("Tên tệp không an toàn.")
            if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= MAX_FILE_SIZE:
                raise ProtocolError("Kích thước tệp không hợp lệ.")
            if not isinstance(transfer_id, str) or len(transfer_id) > 80:
                raise ProtocolError("Mã phiên truyền tệp không hợp lệ.")
            # Tạo tệp tạm riêng cho lượt nhận. Tên cuối chỉ xuất hiện khi đã nhận đủ byte.
            self.downloads.mkdir(parents=True, exist_ok=True)
            # Dùng UUID cho tệp tạm để các lượt nhận cùng tên vẫn ghi vào chỗ riêng.
            partial = self.downloads / ("." + uuid.uuid4().hex + ".part")
            self.app.notice(f"[*] Đang nhận tệp {name} ({size} byte)")
            self.app.emit("transfer_started", peer_id=hello["id"], direction="Receiving",
                          name=name, size=size)
            progress = [-10, time.monotonic()]
            received = 0
            # Mỗi lượt đọc giới hạn theo số byte còn lại. Với tệp 0 byte, vòng đọc bỏ qua.
            sock.settimeout(30)
            with partial.open("xb") as stream:
                # Cùng ví dụ 130 KiB, khi đã nhận 128 KiB thì chỉ yêu cầu đúng 2 KiB còn thiếu.
                while received < size:
                    data = recv_exact(sock, min(CHUNK_SIZE, size - received))
                    # Ghi ngay phần vừa nhận, nên không cần gom cả tệp trong bộ nhớ.
                    stream.write(data)
                    received += len(data)
                    self._progress(hello["id"], "Receiving", name, received, size, progress)
            # Giữ lock khi tìm tên còn trống và đổi tên để các worker trong cùng tiến trình không chọn cùng một tên.
            with self.lock:
                final = self.downloads / name
                suffix = 1
                # Nếu tên đã tồn tại, thử thêm (1), (2), ... trước phần mở rộng.
                while final.exists():
                    final = self.downloads / f"{pathlib.Path(name).stem} ({suffix}){pathlib.Path(name).suffix}"
                    suffix += 1
                # partial và final ở cùng thư mục. Đổi tên sau khi đã đóng phần ghi tệp tạm.
                partial.replace(final)
            # Đánh dấu đã chuyển tệp tạm thành tệp chính thức, rồi mới gửi xác nhận thành công.
            partial = None
            # ACK này là khung của ứng dụng. ACK của TCP chỉ thuộc cơ chế giao byte của hệ điều hành.
            send_frame(sock, {"type": "FILE_ACK", "transfer_id": transfer_id, "ok": True})
            self.app.notice(f"[*] Đã nhận tệp: {final}")
            self.app.emit("transfer_completed", peer_id=hello["id"], direction="Receiving",
                          name=name, size=size, path=str(final))
        # Nếu có lỗi và đã biết ID lượt truyền, cố gửi ACK thất bại cho bên gửi.
        except (OSError, EOFError, ValueError, ProtocolError) as exc:
            # Nếu chưa đổi tên thành công, partial vẫn trỏ tới tệp tạm để finally có thể dọn.
            self.app.notice(f"[!] Nhận tệp thất bại: {exc}")
            self.app.emit("transfer_failed", peer_id=hello["id"], direction="Receiving",
                          name=locals().get("name", "file"), error=str(exc))
            if transfer_id:
                try:
                    send_frame(sock, {"type": "FILE_ACK", "transfer_id": transfer_id,
                                      "ok": False, "error": str(exc)[:120]})
                except OSError:
                    pass
        # Xóa phần tệp tạm còn sót và đóng socket dù nhận xong hay gặp lỗi.
        finally:
            if partial is not None:
                try:
                    # missing_ok=True bỏ qua trường hợp tệp tạm không còn tồn tại vào lúc dọn.
                    partial.unlink(missing_ok=True)
                except OSError:
                    pass
            self._remove_sock(sock)

    # Chụp danh sách dưới lock rồi shutdown những socket đã đăng ký để giải phóng I/O đang chờ.
    def stop(self):
        # Lấy bản sao để có thể đóng socket và join phía ngoài lock.
        with self.lock:
            sockets = list(self.sockets)
            threads = list(self.threads)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._remove_sock(sock)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=1)
