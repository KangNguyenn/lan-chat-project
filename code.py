"""Backwards-compatible entry point for the original code.py command."""
from main import main


# Lệnh cũ python code.py đi vào cùng hàm khởi động với python main.py.
if __name__ == "__main__":
    main()
