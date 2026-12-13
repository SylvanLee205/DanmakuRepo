import logging, socket, sys, threading, time
from logging.handlers import TimedRotatingFileHandler
from flask import Flask

# 完全复刻 main.py：handler 只挂在 'DMR' 这个具名 logger 上，root 是空的
dmr = logging.getLogger('DMR'); dmr.setLevel(logging.DEBUG)
ch = logging.StreamHandler(sys.stdout); ch.setLevel(logging.INFO); dmr.addHandler(ch)
fh = TimedRotatingFileHandler('.temp/t3.log', when='D', backupCount=1, encoding='utf-8')
fh.setLevel(logging.DEBUG); dmr.addHandler(fh)

# 完全复刻 webapi.create_app 的静音
logging.getLogger('werkzeug').setLevel(logging.ERROR)

app = Flask(__name__)
@app.route('/')
def idx(): return 'ok'

from werkzeug.serving import make_server
srv = make_server('127.0.0.1', 15097, app, threaded=True)
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.6)

tls_hello = bytes.fromhex('16030100a6010000a2030300')   # = https://IP:5000 的握手包
s = socket.create_connection(('127.0.0.1', 15097)); s.sendall(tls_hello)
time.sleep(0.4); s.close()

time.sleep(0.5); srv.shutdown(); fh.flush()
txt = open('.temp/t3.log', encoding='utf-8').read()
print('\n===== DMR 日志文件内容 =====')
print(repr(txt))
print('文件里有没有 400:', 'code 400' in txt)
