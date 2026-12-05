"""A small, explicitly bounded length-prefixed JSON protocol for TCP."""
import json
import struct

# Giới hạn kích thước phần JSON. Header độ dài 4 byte nằm ngoài giới hạn này.
MAX_FRAME = 256 * 1024
# Trên socket chat, cả HELLO, MSG và BYE đều dùng dạng [4 byte độ dài][JSON UTF-8].
# Trên socket tệp, HELLO, FILE_META và FILE_ACK dùng cùng khung. Byte tệp đi trực tiếp giữa metadata và ACK.


class ProtocolError(Exception):
    pass


# TCP đưa cho ứng dụng một luồng byte. Một lần recv() có thể trả ít hơn số byte được yêu cầu.
def recv_exact(sock, count):
    # count là số byte mà bên gọi cần lấy cho bước hiện tại, chẳng hạn 4 byte của header.
    if count < 0:
        raise ProtocolError("Độ dài dữ liệu không được âm.")
    data = bytearray()
    # Đọc đúng phần còn thiếu để byte của khung tiếp theo vẫn nằm trong buffer socket.
    while len(data) < count:
        # Ví dụ cần 4 byte mà recv() mới trả 2, vòng sau chỉ yêu cầu nốt 2 byte.
        part = sock.recv(min(65536, count - len(data)))
        # recv() trả bytes rỗng khi phía kia đóng và không còn dữ liệu để đọc.
        if not part:
            raise EOFError("Kết nối đã đóng trước khi nhận đủ dữ liệu.")
        # bytearray cho phép nối dần những phần vừa nhận. bytes(data) trả kết quả đã gom xong.
        data.extend(part)
    return bytes(data)


# Mỗi khung gồm 4 byte độ dài big-endian, sau đó là đúng số byte JSON UTF-8 tương ứng.
def send_frame(sock, value, lock=None):
    if not isinstance(value, dict) or not isinstance(value.get("type"), str):
        raise ProtocolError("Khung dữ liệu phải là một đối tượng có trường type.")
    # Tính độ dài sau khi mã hóa vì số byte UTF-8 có thể lớn hơn số ký tự.
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not 0 < len(raw) <= MAX_FRAME:
        raise ProtocolError("Khung dữ liệu vượt quá kích thước tối đa.")
    # !I là số nguyên không dấu 4 byte theo thứ tự byte mạng.
    # Ví dụ thân JSON dài 20 byte thì header là 00 00 00 14 khi biểu diễn theo hệ hex.
    packet = struct.pack("!I", len(raw)) + raw
    # sendall() lo gửi toàn bộ khung hoặc báo lỗi. Socket chat truyền lock để tuần tự hóa các lượt gửi.
    if lock is None:
        # sendall() có thể gửi qua nhiều đoạn TCP. Bên nhận vẫn dựa vào header để cắt đúng khung.
        sock.sendall(packet)
    else:
        # Hai thread gửi cùng socket chat phải lần lượt giữ lock đến khi gửi xong cả khung.
        with lock:
            sock.sendall(packet)


# Đọc header trước và kiểm tra độ dài, rồi mới thu đủ phần thân.
def recv_frame(sock):
    try:
        header = recv_exact(sock, 4)
    except EOFError:
        raise
    # !I đọc lại chính định dạng big-endian mà phía gửi vừa dùng.
    length = struct.unpack("!I", header)[0]
    # Từ chối độ dài vô lý trước khi cấp phát và chờ thân khung.
    if not 0 < length <= MAX_FRAME:
        raise ProtocolError("Độ dài khung dữ liệu không hợp lệ.")
    # Giải mã UTF-8, đọc JSON và yêu cầu dữ liệu có trường type dạng chữ.
    try:
        value = json.loads(recv_exact(sock, length).decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise ProtocolError("Khung dữ liệu chứa JSON không hợp lệ.") from exc
    # type chỉ là nhãn chung ở tầng framing. Hàm xử lý chat hoặc tệp kiểm tra nhãn nào được phép.
    if not isinstance(value, dict) or not isinstance(value.get("type"), str):
        raise ProtocolError("Đối tượng trong khung dữ liệu không hợp lệ.")
    return value
