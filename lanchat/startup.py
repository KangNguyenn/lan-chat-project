"""Configuration shared by the command line and both startup interfaces."""
from dataclasses import dataclass
from pathlib import Path


# Tính đường dẫn mặc định theo vị trí mã nguồn để ít phụ thuộc thư mục chạy lệnh.
PROJECT_DOWNLOADS = str(Path(__file__).resolve().parent.parent / "downloads")


# Gói các thiết lập khởi động vào một đối tượng bất biến dùng chung.
@dataclass(frozen=True)
class StartupConfig:
    name: str
    # Port 0 là giá trị yêu cầu bind tự cấp cổng. Khi quảng bá, dùng cổng thật lấy từ socket.
    port: int = 0
    bcast: str = "255.255.255.255"
    # Trường downloads là nơi ghi tệp nhận. Người dùng có thể cung cấp đường dẫn riêng khi mở app.
    downloads: str = PROJECT_DOWNLOADS


# Bỏ khoảng trắng ở hai đầu rồi kiểm tra tên theo số ký tự.
def parse_name(value):
    name = value.strip()
    # len(name) đếm ký tự Python. Kích thước dữ liệu khi gửi UTF-8 được kiểm tra ở lớp giao thức.
    if not 1 <= len(name) <= 60:
        raise ValueError("Tên hiển thị phải có từ 1 đến 60 ký tự.")
    return name


# Chuyển cổng thành số nguyên. Giá trị 0 yêu cầu hệ điều hành tự chọn cổng.
def parse_port(value):
    try:
        port = int(value)
    except ValueError:
        raise ValueError("Cổng TCP phải là số nguyên từ 0 đến 65535.") from None
    if not 0 <= port <= 65535:
        raise ValueError("Cổng TCP phải nằm trong khoảng từ 0 đến 65535.")
    return port
