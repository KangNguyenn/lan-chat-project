"""Compact Tkinter chat interface; all network I/O is delegated to ChatController."""
import queue
import threading
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk

from ..peers import PRESENCE_LABELS


ACTION_ERRORS = {
    "connect": "Không thể kết nối với người dùng này.",
    "send message": "Không thể gửi tin nhắn.",
    "send file": "Không thể gửi tệp đã chọn.",
}


# Cửa sổ xử lý thao tác và cập nhật widget. Controller phụ trách gọi các thao tác mạng.
class LanChatWindow:
    def __init__(self, root, controller):
        self.root = root
        # self.app cho phép đọc trạng thái và snapshot hiển thị. Lệnh gửi hoặc connect đi qua controller.
        self.controller = controller
        self.app = controller.app
        # selected_id là hàng đang xem. known_peers giữ cả các hàng đã ngoại tuyến.
        self.selected_id = None
        # known_peers có dạng UUID → (tên, IP, cổng, trạng thái). Nó giữ dữ liệu đã từng hiện trên GUI.
        self.known_peers = {}
        # Mỗi peer có một ô trạng thái truyền tệp để hiển thị khi chọn hàng đó.
        self.transfers = {}
        self.closed = False
        self.stop_thread = None

        # Gắn callback đóng cửa sổ để dừng backend trước khi hủy root.
        root.title(f"LAN Chat — {self.app.name}")
        root.geometry("880x570")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.rowconfigure(0, weight=1)
        root.columnconfigure(0, weight=1)

        # Bố cục ngoài dành hàng giữa co giãn cho danh sách peer và khung chat.
        outer = ttk.Frame(root, padding=(12, 8))
        outer.grid(row=0, column=0, sticky="nsew")
        outer.rowconfigure(1, weight=1)
        outer.columnconfigure(0, weight=1)
        # Phần đầu hiện tên của mình và nút chuyển online/away.
        heading = ttk.Frame(outer)
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(heading, text="LAN Chat", font=("TkDefaultFont", 16, "bold")).pack(side="left")
        self.presence_button = ttk.Button(heading, width=12,
                                          text=PRESENCE_LABELS[self.app.get_status()],
                                          command=self._toggle_presence)
        self.presence_button.pack(side="right")
        ttk.Label(heading, text=self.app.name).pack(side="right", padx=(8, 8))

        # Chia cửa sổ thành hai khung có thể kéo vạch phân cách.
        split = ttk.Panedwindow(outer, orient="horizontal")
        split.grid(row=1, column=0, sticky="nsew")
        sidebar = ttk.Frame(split, padding=(0, 2, 6, 0))
        chat = ttk.Frame(split, padding=(9, 2, 0, 0))
        split.add(sidebar, weight=1)
        split.add(chat, weight=3)
        sidebar.rowconfigure(1, weight=1)
        sidebar.columnconfigure(0, weight=1)
        chat.rowconfigure(2, weight=1)
        chat.columnconfigure(0, weight=1)

        # Treeview dùng UUID làm ID hàng để tách những peer có cùng tên.
        ttk.Label(sidebar, text="Người dùng", font=("TkDefaultFont", 11, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 4))
        peer_style = ttk.Style(root)
        peer_row_font = font.nametofont("TkDefaultFont", root=root)
        peer_style.configure("Peers.Treeview", rowheight=peer_row_font.metrics("linespace") + 6)
        self.peer_list = ttk.Treeview(sidebar, columns=("status", "unread"),
                                     show="tree headings", selectmode="browse", height=4,
                                     style="Peers.Treeview")
        self.peer_list.heading("#0", text="Tên")
        self.peer_list.heading("status", text="Trạng thái")
        self.peer_list.heading("unread", text="Tin mới")
        self.peer_list.column("#0", minwidth=90, width=125)
        # Tính độ rộng cột từ font thực tế để tên trạng thái vừa cả khi cỡ chữ khác nhau.
        header_font = font.nametofont("TkHeadingFont", root=root)
        status_width = max(map(header_font.measure, ("Trạng thái", *PRESENCE_LABELS.values()))) + 16
        unread_width = header_font.measure("Tin mới") + 16
        self.peer_list.column("status", minwidth=status_width, width=status_width, stretch=False)
        self.peer_list.column("unread", minwidth=unread_width, width=unread_width,
                              stretch=False, anchor="center")
        # Peer offline dùng chữ xám, vẫn có thể chọn để đọc lịch sử.
        self.peer_list.tag_configure("offline", foreground="#888888")
        self.peer_list.grid(row=1, column=0, sticky="nsew")
        peer_scroll = ttk.Scrollbar(sidebar, orient="vertical", command=self.peer_list.yview)
        peer_scroll.grid(row=1, column=1, sticky="ns")
        self.peer_list.configure(yscrollcommand=peer_scroll.set)
        # Khi chọn hàng, Tk gọi _select_peer() để mở lịch sử và yêu cầu kết nối nền.
        self.peer_list.bind("<<TreeviewSelect>>", self._select_peer)

        # Tiêu đề và địa chỉ tự cập nhật nhờ StringVar gắn với nhãn.
        self.peer_title = tk.StringVar(value="Chọn người dùng để bắt đầu trò chuyện")
        self.peer_address = tk.StringVar(value="")
        ttk.Label(chat, textvariable=self.peer_title,
                  font=("TkDefaultFont", 12, "bold")).grid(row=0, column=0, sticky="ew")
        ttk.Label(chat, textvariable=self.peer_address).grid(
            row=1, column=0, sticky="ew", pady=(0, 4))

        # Ô lịch sử có cuộn và tag riêng để tin gửi đi và tin đến hiển thị khác nhau.
        transcript = ttk.Frame(chat)
        transcript.grid(row=2, column=0, sticky="nsew")
        transcript.rowconfigure(0, weight=1)
        transcript.columnconfigure(0, weight=1)
        self.messages = tk.Text(transcript, wrap="word", state="disabled", relief="flat",
                                width=1, height=3, padx=12, pady=6,
                                borderwidth=1, highlightthickness=1)
        self.messages.tag_configure("outgoing", justify="right", foreground="#1766bb",
                                     spacing1=8, spacing3=5)
        self.messages.tag_configure("incoming", justify="left", spacing1=8, spacing3=5)
        self.messages.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(transcript, orient="vertical", command=self.messages.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.messages.configure(yscrollcommand=scroll.set)

        # Thanh tiến độ hiện trạng thái truyền tệp lưu cho peer đang chọn.
        transfer = ttk.Frame(chat)
        transfer.grid(row=3, column=0, sticky="ew", pady=(4, 2))
        transfer.columnconfigure(0, weight=1)
        self.transfer_text = tk.StringVar(value="")
        ttk.Label(transfer, textvariable=self.transfer_text).grid(row=0, column=0, sticky="ew")
        self.transfer_bar = ttk.Progressbar(transfer, maximum=100, length=120)
        self.transfer_bar.grid(row=0, column=1)

        # Khóa nút và ô nhập lúc chưa có peer. Enter và nút Gửi gọi cùng hàm.
        controls = ttk.Frame(chat)
        controls.grid(row=4, column=0, sticky="ew", pady=(2, 0))
        controls.columnconfigure(1, weight=1)
        self.attach_button = ttk.Button(controls, text="Đính kèm", command=self._attach,
                                        state="disabled")
        self.attach_button.grid(row=0, column=0)
        self.message_input = ttk.Entry(controls, width=1, state="disabled")
        self.message_input.grid(row=0, column=1, sticky="ew", padx=8)
        # _send() trả "break" để Tk dừng xử lý tiếp sự kiện Enter này.
        self.message_input.bind("<Return>", self._send)
        self.send_button = ttk.Button(controls, text="Gửi", command=self._send,
                                      state="disabled")
        self.send_button.grid(row=0, column=2)

        self.status_text = tk.StringVar(value=f"Đang tìm người dùng trong mạng nội bộ… (TCP {self.app.port})")
        ttk.Label(outer, textvariable=self.status_text).grid(
            row=2, column=0, sticky="ew", pady=(4, 0))
        # Lấy kích thước widget sau khi Tk tính bố cục rồi đặt kích thước tối thiểu.
        root.update_idletasks()
        root.minsize(620, root.winfo_reqheight())
        self._tick()

    # Chỉ đổi trạng thái tại máy này. Discovery sẽ báo giá trị mới ở lần phát UDP tiếp theo.
    def _toggle_presence(self):
        status = "away" if self.app.get_status() == "online" else "online"
        self.app.set_status(status)
        self.presence_button.configure(text=PRESENCE_LABELS[status])
        self.status_text.set(f"Trạng thái của bạn: {PRESENCE_LABELS[status]}")

    # Lấy bản sao các peer còn hiện diện rồi bổ sung vào danh sách những peer từng gặp.
    def _sync_peers(self):
        peers = self.app.peers.list()
        # Tập ID có trong online là ảnh chụp các peer hiện diện ở lần đồng bộ này, gồm cả away.
        online = {p.peer_id: p for p in peers}
        for peer in peers:
            self.known_peers[peer.peer_id] = (peer.name, peer.ip, peer.port, peer.status)
        unread = self.app.chats.unread_counts()
        # Nếu peer đã biến mất khỏi PeerStore, giữ dữ liệu cũ để hiển thị hàng offline.
        for peer_id, (name, ip, port, status) in list(self.known_peers.items()):
            if peer_id not in online:
                status = "offline"
                self.known_peers[peer_id] = (name, ip, port, status)
            # unread.get(peer_id, 0) trả số tin mới. Số 0 được đổi thành chuỗi rỗng để cột gọn.
            values = (PRESENCE_LABELS[status], unread.get(peer_id, 0) or "")
            tags = ("offline",) if status == "offline" else ()
            # Sửa hàng đã có theo UUID hoặc tạo hàng mới cho phiên vừa phát hiện.
            if self.peer_list.exists(peer_id):
                self.peer_list.item(peer_id, text=name, values=values, tags=tags)
            else:
                self.peer_list.insert("", "end", iid=peer_id, text=name,
                                      values=values, tags=tags)
        self._update_header()

    # Đọc trạng thái của peer đang chọn để cập nhật tiêu đề và bật/tắt thao tác gửi.
    def _update_header(self):
        if self.selected_id is None:
            return
        peer = self.known_peers.get(self.selected_id)
        if not peer:
            return
        name, ip, port, status = peer
        # Chọn hàng offline vẫn cập nhật tên và lịch sử, nhưng không bật ô nhập, nút gửi hay đính kèm.
        self.peer_title.set(name)
        self.peer_address.set(f"{ip}:{port}  •  {PRESENCE_LABELS[status]}")
        online = status != "offline"
        self.message_input.configure(state="normal" if online else "disabled")
        self.send_button.configure(state="normal" if online else "disabled")
        self.attach_button.configure(state="normal" if online else "disabled")

    # Chọn hàng theo UUID, gọi controller và dựng lại lịch sử cùng tiến độ của hàng đó.
    def _select_peer(self, _event=None):
        selection = self.peer_list.selection()
        if not selection:
            return
        self.selected_id = selection[0]
        # select() cập nhật ChatStore ngay. Nếu mở TCP nền gặp lỗi, action_error sẽ hiện sau.
        self.controller.select(self.selected_id)
        self._update_header()
        self._show_messages(scroll=True)
        self._show_transfer()
        if self.known_peers[self.selected_id][3] != "offline":
            self.message_input.focus_set()

    # Vẽ lại khung tin nhắn từ bản sao lịch sử. Chỉ tự cuộn nếu cần hoặc đang xem gần cuối.
    def _show_messages(self, scroll=False):
        if self.selected_id is None:
            return
        near_bottom = self.messages.yview()[1] > 0.96
        # snapshot() trả danh sách riêng, để Tk vẽ mà không giữ lock của lịch sử trong lúc thao tác widget.
        history = self.app.chats.snapshot(self.selected_id)
        # Mở khóa ô lịch sử trong lúc cập nhật rồi khóa lại để người dùng không sửa nội dung.
        self.messages.configure(state="normal")
        self.messages.delete("1.0", "end")
        for name, message, direction in history:
            # outgoing dùng nhãn Bạn. incoming dùng tên người gửi lấy từ lịch sử.
            label = "Bạn" if direction == "outgoing" else name
            self.messages.insert("end", f"{label}: {message}\n", direction)
        self.messages.configure(state="disabled")
        if scroll or near_bottom:
            self.messages.see("end")

    # Nếu peer chưa có trạng thái truyền tệp, xóa nhãn và đưa tiến độ về 0.
    def _show_transfer(self):
        state = self.transfers.get(self.selected_id)
        if state is None:
            self.transfer_text.set("")
            self.transfer_bar.configure(value=0)
            return
        self.transfer_text.set(state["text"])
        self.transfer_bar.configure(value=state["percent"])

    # Chỉ gửi nếu peer còn trong danh sách và nội dung có chữ.
    def _send(self, _event=None):
        if self.selected_id is None or self.app.peers.get(self.selected_id) is None:
            return "break"
        content = self.message_input.get()
        if not content.strip():
            return "break"
        # Xóa ô nhập khi bấm gửi. Nếu thao tác lỗi, sự kiện action_error có thể phục hồi nội dung.
        self.message_input.delete(0, "end")
        # Worker nhận cả ID và tin nhắn ở thời điểm bấm gửi, nên đổi sang hàng khác không đổi đích của tin đó.
        self.controller.send_message(self.selected_id, content)
        return "break"

    # Hộp thoại trả đường dẫn cho controller để khởi động truyền tệp ở nền.
    def _attach(self):
        if self.selected_id is None or self.app.peers.get(self.selected_id) is None:
            return
        path = filedialog.askopenfilename(parent=self.root, title="Chọn tệp cần gửi")
        if path:
            self.controller.send_file(self.selected_id, path)

    # Tất cả thay đổi widget từ sự kiện backend đi qua hàm này trên luồng Tk.
    def _handle_event(self, event):
        kind = event["type"]
        if kind == "peer_status":
            self.status_text.set(f"{event['name']}: {PRESENCE_LABELS[event['status']]}")
        elif kind == "discovery_error":
            self.status_text.set("Không thể gửi gói quảng bá UDP. Hãy kiểm tra địa chỉ quảng bá.")
        elif kind == "incoming_error":
            self.status_text.set(f"Không thể thiết lập kết nối TCP từ {event['ip']}.")
        # Chỉ dựng lại nội dung nếu tin liên quan đến peer đang xem.
        elif kind in ("message_received", "message_sent"):
            # Tin của chat khác có thể đổi dòng trạng thái và số chưa đọc mà không vẽ lại khung chat hiện tại.
            if kind == "message_received" and event["unread"]:
                self.status_text.set(f"{event['name']} có {event['unread']} tin nhắn chưa đọc.")
            # Nếu tin đến đúng cửa sổ đang xem, cập nhật trạng thái đã đọc của cuộc chat đó.
            if kind == "message_received" and event["peer_id"] == self.selected_id:
                self.app.chats.select(self.selected_id)
            if event["peer_id"] == self.selected_id:
                self._show_messages()
        # Gom trạng thái bắt đầu, tiến độ, hoàn thành và lỗi vào cùng bản ghi hiển thị theo peer.
        elif kind in ("transfer_started", "transfer_progress", "transfer_completed", "transfer_failed"):
            peer_id = event["peer_id"]
            previous = self.transfers.get(peer_id, {"percent": 0})
            name = event["name"]
            direction = "Gửi" if event["direction"] == "Sending" else "Nhận"
            if kind == "transfer_started":
                # Tiến độ bắt đầu đưa về 0. Mỗi sự kiện sau sẽ thay trạng thái tương ứng của peer.
                percentage = 0
                text = f"{direction} {name}: 0%"
                active = True
            elif kind == "transfer_progress":
                percentage = event["percent"]
                text = f"{direction} {name}: {percentage}%"
                active = True
            # Hoàn thành đặt tiến độ 100%. Lỗi giữ mức đã chạy tới trước khi báo thất bại.
            elif kind == "transfer_completed":
                percentage = 100
                text = f"{direction} {name}: hoàn tất"
                self.status_text.set(text)
                active = False
            else:
                percentage = previous["percent"]
                text = f"{direction} {name}: thất bại"
                self.status_text.set(text)
                active = False
            # Cache tiến độ của peer, kể cả khi người dùng tạm chuyển sang hàng khác.
            self.transfers[peer_id] = {"percent": percentage, "text": text,
                                        "active": active}
            # Nếu peer không được chọn, chỉ giữ dữ liệu. Lần người dùng chọn hàng đó sẽ gọi _show_transfer().
            if peer_id == self.selected_id:
                self._show_transfer()
        # Chỉ trả lại tin lỗi nếu người dùng vẫn ở đúng chat và chưa gõ nội dung khác.
        elif kind == "action_error":
            self.status_text.set(ACTION_ERRORS[event["action"]])
            if event.get("action") == "send message":
                if (event.get("peer_id") == self.selected_id
                        # Không ghi đè nội dung người dùng đã gõ trong lúc worker báo kết quả.
                        and not self.message_input.get()):
                    self.message_input.insert(0, event.get("message", ""))
        elif kind == "connection_closed":
            self.status_text.set("Đã đóng kết nối trò chuyện.")

    # Mỗi lượt lấy tối đa 200 sự kiện mà không chờ, để Tk còn xử lý thao tác người dùng.
    def _tick(self):
        if self.closed:
            return
        try:
            for _ in range(200):
                try:
                    # get_nowait() lấy mục có sẵn hoặc ném queue.Empty ngay, nên lượt Tk này không đứng chờ.
                    event = self.controller.events.get_nowait()
                except queue.Empty:
                    break
                self._handle_event(event)
        # Đồng bộ sidebar rồi đặt lịch gọi lại sau 150 ms. Tk điều khiển nhịp lặp này.
        finally:
            # _sync_peers() còn phản ánh các snapshot thay đổi, kể cả lượt không có sự kiện trong hàng đợi.
            self._sync_peers()
            self.root.after(150, self._tick)

    # Hỏi xác nhận nếu giao diện đang hiển thị lượt truyền tệp còn hoạt động.
    def close(self):
        if self.closed:
            return
        if any(info["active"] for info in self.transfers.values()):
            if not messagebox.askyesno("Thoát LAN Chat",
                                       "Đang truyền tệp. Bạn có muốn hủy và thoát không?",
                                       parent=self.root):
                return
        # Sau khi chấp nhận thoát, khóa điều khiển và dừng backend trên thread nền.
        self.closed = True
        self.presence_button.state(["disabled"])
        self.message_input.configure(state="disabled")
        self.send_button.configure(state="disabled")
        self.attach_button.configure(state="disabled")
        self.status_text.set("Đang đóng các kết nối…")
        # stop_thread làm việc đóng socket và chờ thread. Thao tác widget vẫn ở luồng Tk.
        self.stop_thread = threading.Thread(target=self.controller.stop, daemon=True)
        self.stop_thread.start()
        self._wait_for_shutdown()

    # Hẹn kiểm tra lại thay vì join trên luồng GUI. Backend dừng xong mới hủy root.
    def _wait_for_shutdown(self):
        if self.stop_thread.is_alive():
            self.root.after(100, self._wait_for_shutdown)
        else:
            self.root.destroy()
