"""邮件发送包（原 email/ 目录）

目录曾与 Python 标准库 email 同名（PEP 420 下靠「标准库正则包优先」侥幸
不炸，但随时可能被一个 __init__.py 或打包方式变化引爆），已改名拆雷：
本包内的 send_assistant.py 现可被正常 import，其内部的
from email.mime.text import ... 也稳定解析到标准库。
"""
