"""Start LAN Chat in GUI mode by default, or CLI mode with --nogui."""
# Đọc theo một lượt chạy thử. Giả sử A chạy GUI và B chạy CLI trên cùng LAN.
# Bắt đầu từ main() → run_gui() hoặc Console.run() → LanChatApp.start().
# Sau khi app mở, theo tiếp một tác vụ qua discovery.py, connections.py hoặc transfer.py.
import argparse
import sys

# CLI và GUI dùng cùng kiểu cấu hình và quy tắc kiểm tra tên, cổng.
from lanchat.console import Console, prompt_startup_config
from lanchat.startup import StartupConfig, parse_name, parse_port


class GuiUnavailable(Exception):
    """The graphical environment could not be initialized."""


# Hai lớp này Việt hóa dòng hướng dẫn và thông báo lỗi của argparse.
class VietnameseHelpFormatter(argparse.HelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, prefix or "Cách dùng: ")


class VietnameseArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: lỗi tham số: {message}\n")


def run_gui(config):
    # Import Tkinter khi cần mở GUI để chế độ --nogui vẫn chạy trên máy thiếu Tkinter.
    try:
        import tkinter as tk
    except ImportError as exc:
        raise GuiUnavailable(str(exc)) from exc
    try:
        # Tk() có thể thất bại nếu máy thiếu môi trường đồ họa.
        root = tk.Tk()
    except tk.TclError as exc:
        raise GuiUnavailable(str(exc)) from exc

    controller = None
    try:
        from lanchat.gui.controller import ChatController
        from lanchat.gui.window import LanChatWindow
# Biến controller ban đầu là None vì người dùng có thể hủy trước khi backend được tạo.

        # Có cấu hình từ tham số thì mở thẳng cửa sổ chat sau khi backend khởi động.
        form = None
        if config is None:
            from lanchat.gui.startup import StartupForm

            form = StartupForm(root)

        # Mỗi lượt chờ form trả cấu hình, rồi thử mở backend.
        while True:
            if form is not None:
                # Form gọi root.quit() để thoát lần mainloop này và giữ lại cửa sổ gốc.
                root.mainloop()
                # Lần mainloop đầu xử lý các thao tác trên form. StartupForm._submit() ghi kết quả vào form.config.
                config = form.config
                # Bấm Hủy hoặc đóng form để lại config bằng None.
                if config is None:
                    return

            # ChatController tạo LanChatApp với hàng đợi dành cho GUI; việc mở socket xảy ra ở start().
            controller = ChatController(config.name, config.port, config.bcast, config.downloads)
            try:
                controller.start()
            except OSError as exc:
                # Nếu chạy bằng tham số, chuyển lỗi lên main(). Nếu dùng form, báo lỗi để nhập lại.
                if form is None:
                    raise
                controller.stop()
                controller = None
                # Giữ nguyên form và giá trị người dùng đã nhập để họ có thể đổi cổng rồi thử lại.
                form.show_error("Không thể khởi động. Hãy kiểm tra cổng TCP và thử lại. "
                                f"({exc})")
            else:
                break

        # Dùng lại root để thay form khởi động bằng cửa sổ chat chính.
        if form is not None:
            form.destroy()
        LanChatWindow(root, controller)
        # Từ đây, gửi tin, chọn peer và cập nhật giao diện đều do callback Tk xử lý.
        root.mainloop()
    # Dọn backend và root cả khi người dùng đóng cửa sổ lẫn khi khởi động lỗi.
    finally:
        try:
            if controller is not None:
                controller.stop()
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass


def main(argv=None):
    # SUPPRESS giúp phân biệt tùy chọn người dùng thực sự truyền với giá trị mặc định.
    parser = VietnameseArgumentParser(
        description="LAN Chat — Nhắn tin và chia sẻ tệp trong mạng nội bộ",
        epilog="Chạy mà không truyền tùy chọn cấu hình để nhập thiết lập khi khởi động.",
        argument_default=argparse.SUPPRESS,
        formatter_class=VietnameseHelpFormatter,
        add_help=False,
    )
    flags = parser.add_argument_group("Tùy chọn")
    flags.add_argument("-h", "--help", action="help", help="Hiển thị hướng dẫn này.")
    flags.add_argument("--name", metavar="TÊN", help="Tên hiển thị. Bắt buộc khi truyền tùy chọn cấu hình.")
    flags.add_argument("--port", metavar="CỔNG",
                       help=f"Cổng TCP lắng nghe. Mặc định {StartupConfig.port} để hệ điều hành tự cấp cổng.")
    flags.add_argument("--bcast", metavar="IP", help=f"Địa chỉ quảng bá UDP (mặc định {StartupConfig.bcast}).")
    flags.add_argument("--downloads", metavar="THƯ_MỤC",
                       help=f"Thư mục lưu tệp nhận (mặc định {StartupConfig.downloads}).")
    flags.add_argument("--nogui", action="store_true", help="Sử dụng giao diện dòng lệnh.")
    # vars() biến kết quả argparse thành dict. Sau khi pop nogui, dict chỉ còn các trường cấu hình.
    options = vars(parser.parse_args(argv))
    # --nogui chỉ chọn giao diện. Tách cờ này trước khi kiểm tra có cấu hình hay chưa.
    nogui = options.pop("nogui", False)

    config = None
    # Nếu người dùng truyền cổng, broadcast hoặc thư mục, họ phải truyền kèm tên.
    if options:
        # python main.py --name A dùng tên A và lấy mặc định cho cổng, broadcast và thư mục.
        # python main.py --nogui vẫn để config=None nên sẽ hỏi các trường trong terminal.
        if "name" not in options:
            parser.error("Cần --name khi truyền tùy chọn cấu hình.")
        try:
            options["name"] = parse_name(options["name"])
            if "port" in options:
                options["port"] = parse_port(options["port"])
        except ValueError as exc:
            parser.error(str(exc))
        config = StartupConfig(**options)

    try:
        # Thử GUI trước theo mặc định. Fallback sang CLI khi không mở được Tk và có terminal để nhập.
        if not nogui:
            try:
                run_gui(config)
                return
            except GuiUnavailable as exc:
                # isatty() kiểm tra stdin có gắn với terminal để người dùng tương tác hay không.
                if not sys.stdin.isatty():
                    parser.exit(1, f"[!] Không thể mở GUI ({exc}) và không có terminal tương tác để chạy CLI.\n")
                print(f"[!] Không thể mở GUI ({exc}). Đang chuyển sang chế độ dòng lệnh.", file=sys.stderr)

        # Nếu chưa có cấu hình từ tham số, hỏi các giá trị trực tiếp trong terminal.
        if config is None:
            if not sys.stdin.isatty():
                parser.exit(1, "[!] Để chạy, hãy dùng terminal tương tác hoặc truyền --name.\n")
            try:
                config = prompt_startup_config()
            except (EOFError, KeyboardInterrupt):
                print("\nĐã hủy khởi động.", file=sys.stderr)
                return
        # CLI dùng cùng bộ giá trị cấu hình với GUI; khác nhau ở đối tượng tiếp nhận thao tác.
        Console(config.name, config.port, config.bcast, config.downloads).run()
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"[!] Không thể khởi động: {exc}\n")


if __name__ == "__main__":
    main()
