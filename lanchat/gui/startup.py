"""Tkinter startup settings shown before opening the chat window."""
import tkinter as tk
from tkinter import filedialog, ttk

from ..startup import StartupConfig, parse_name, parse_port


# Form thu cấu hình trước khi mở listener và cửa sổ chat.
class StartupForm(ttk.Frame):
    def __init__(self, root):
        super().__init__(root, padding=24)
        self.root = root
        # config là kết quả gửi về run_gui(). Các StringVar trung gian liên kết với ô nhập.
        self.config = None
        # Đổi giá trị StringVar sẽ đổi nội dung Entry gắn với nó. Đọc bằng .get().
        self.name = tk.StringVar(master=root)
        self.port = tk.StringVar(master=root, value=str(StartupConfig.port))
        self.bcast = tk.StringVar(master=root, value=StartupConfig.bcast)
        self.downloads = tk.StringVar(master=root, value=StartupConfig.downloads)
        self.error = tk.StringVar(master=root)

        # Đóng form hoặc nhấn Escape đều gọi quy trình hủy như nhau.
        root.title("LAN Chat")
        root.minsize(480, 1)
        root.protocol("WM_DELETE_WINDOW", self.cancel)
        root.bind("<Escape>", self.cancel)
        self.pack(fill="both", expand=True)
        self.columnconfigure(0, weight=1)

        # Tên và cổng TCP là các trường cơ bản. Giá trị 0 để hệ điều hành cấp cổng.
        ttk.Label(self, text="Khởi động LAN Chat", font=("TkDefaultFont", 18, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 16))
        self.name_entry = self._add_entry(self, 1, "Tên hiển thị", self.name)
        self.port_entry = self._add_entry(self, 3, "Cổng TCP lắng nghe", self.port)
        ttk.Label(self, text="Nhập 0 để tự động chọn cổng.").grid(
            row=5, column=0, sticky="w")

        # Hai thiết lập nâng cao được dựng sẵn và ẩn khi form mới mở.
        self.advanced_button = ttk.Button(self, text="▸ Cài đặt nâng cao", command=self._toggle_advanced)
        self.advanced_button.grid(row=6, column=0, sticky="w", pady=(16, 8))
        self.advanced = ttk.Frame(self, padding=(12, 4))
        self.advanced.columnconfigure(0, weight=1)
        self.advanced.grid(row=7, column=0, sticky="ew")
        # bcast là địa chỉ đích của gói UDP. downloads là thư mục lưu tệp sau khi nhận đủ.
        self._add_entry(self.advanced, 0, "Địa chỉ quảng bá UDP", self.bcast)
        self._add_entry(self.advanced, 2, "Thư mục lưu tệp nhận", self.downloads)
        ttk.Button(self.advanced, text="Chọn…", command=self._browse).grid(
            row=3, column=1, sticky="ew", padx=(8, 0), pady=(3, 8))
        self.advanced.grid_remove()

        # Một vùng hiển thị lỗi dùng cho cả lỗi nhập tại form và lỗi mở mạng từ run_gui().
        ttk.Label(self, textvariable=self.error, foreground="#b3261e", wraplength=420).grid(
            row=8, column=0, sticky="w")
        actions = ttk.Frame(self)
        actions.grid(row=9, column=0, sticky="e", pady=(12, 0))
        ttk.Button(actions, text="Hủy", command=self.cancel).pack(side="left")
        ttk.Button(actions, text="Bắt đầu", command=self._submit).pack(side="left", padx=(8, 0))
        self.name_entry.focus_set()

    # Tạo cặp nhãn và ô nhập. Nhấn Enter gọi cùng hàm xử lý với nút Bắt đầu.
    def _add_entry(self, parent, row, label, variable):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        entry = ttk.Entry(parent, textvariable=variable)
        # ttk.Entry giữ nội dung qua variable truyền vào. Hàm trả Entry để caller có thể focus.
        entry.grid(row=row + 1, column=0, sticky="ew", pady=(3, 8))
        entry.bind("<Return>", self._submit)
        return entry

    # grid_remove() giữ thông tin bố cục để có thể hiện lại phần nâng cao.
    def _toggle_advanced(self):
        if self.advanced.winfo_manager():
            self.advanced.grid_remove()
            self.advanced_button.configure(text="▸ Cài đặt nâng cao")
        else:
            self.advanced.grid()
            self.advanced_button.configure(text="▾ Cài đặt nâng cao")

    # Hộp thoại chọn thư mục chỉ cập nhật giá trị khi người dùng thực sự chọn.
    def _browse(self):
        directory = filedialog.askdirectory(parent=self.root, title="Chọn thư mục lưu tệp nhận")
        if directory:
            self.downloads.set(directory)

    def show_error(self, message):
        self.error.set(message)

    # Kiểm tra tên và cổng riêng để đưa con trỏ về đúng trường bị lỗi.
    def _submit(self, event=None):
        try:
            # parse_name() dùng lại quy tắc của CLI, gồm trim và giới hạn 1–60 ký tự.
            name = parse_name(self.name.get())
        except ValueError as exc:
            self.show_error(str(exc))
            self.name_entry.focus_set()
            return
        try:
            # Nếu xóa trống ô cổng thì dùng cổng mặc định 0, sau đó đưa qua cùng parser.
            port = parse_port(self.port.get() or StartupConfig.port)
        except ValueError as exc:
            self.show_error(str(exc))
            self.port_entry.focus_set()
            return

        # Đóng gói kết quả, rồi thoát vòng Tk của form để run_gui() thử khởi động mạng.
        self.config = StartupConfig(
            name, port,
            self.bcast.get() or StartupConfig.bcast,
            self.downloads.get() or StartupConfig.downloads,
        )
        # quit() làm mainloop trả quyền điều khiển cho run_gui(). root vẫn được dùng cho cửa sổ chính.
        self.root.quit()

    # None báo hủy cho bên gọi. root sẽ được dọn trong run_gui().
    def cancel(self, event=None):
        self.config = None
        self.root.quit()

    # Gỡ phím tắt của form trước khi chuyển root sang cửa sổ chat.
    def destroy(self):
        self.root.unbind("<Escape>")
        super().destroy()
